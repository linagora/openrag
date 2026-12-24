"""Service container — wires registries and exposes component factories.

The container is the composition root for the refactored stack. It does
three things:

1. Populates the inference registries (Phase 6) so factory helpers can spin
   up embedders, LLMs, rerankers and VLMs by name.
2. Builds the storage adapters (Phase 7E) when a :class:`Settings` instance
   is supplied — a :class:`~core.ports.catalog_store.CatalogStore`, a
   :class:`~core.vector_stores.VectorStore` and the
   :class:`~core.ports.object_store.ObjectStore` of uploaded files.
3. Owns the async :meth:`initialize` / :meth:`shutdown` lifecycle that opens
   and closes the asyncpg pool.

The ``settings`` argument is optional so the legacy test paths that only
care about registry side effects (``ServiceContainer()`` with no config)
keep working. Code that wants storage adapters must pass a
:class:`Settings` and ``await container.initialize()`` before issuing
queries.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Awaitable, Callable
from functools import cached_property
from typing import TYPE_CHECKING, Any

from core.config.model_endpoints import DEFAULT_MODEL_IMPLEMENTATIONS
from core.embeddings import embedder_registry
from core.llm import llm_registry
from core.observability.inference_metrics import DEFAULT_PROVIDER, set_provider_name
from core.rerankers import reranker_registry
from core.utils.exceptions import ConfigError, IndexingBackendNotChosenError
from core.utils.logging import get_logger
from core.vlm import vlm_registry
from di.embedders import register_embedders
from di.factories import make_component_factory
from di.llms import register_llms
from di.object_stores import create_upload_store
from di.repositories import create_catalog_store
from di.rerankers import register_rerankers
from di.vector_stores import create_vector_store
from di.vlms import register_vlms

if TYPE_CHECKING:
    from core.config.root import Settings
    from core.ports.audit_log_repo import AuditLogRepository
    from core.ports.catalog_store import CatalogStore
    from core.ports.chunk_repo import ChunkRepository
    from core.ports.conversation_repo import ConversationRepository
    from core.ports.document_repo import DocumentRepository
    from core.ports.entity_repo import EntityRepository
    from core.ports.idempotency_repo import IdempotencyRepository
    from core.ports.job_repo import JobRepository
    from core.ports.model_endpoint_repo import ModelEndpointRepository
    from core.ports.object_store import ObjectStore
    from core.ports.oidc_session_repo import OIDCSessionRepository
    from core.ports.partition_membership_repo import PartitionMembershipRepository
    from core.ports.partition_repo import PartitionRepository
    from core.ports.preset_repo import PresetRepository
    from core.ports.prompt_repo import PromptRepository
    from core.ports.topic_tag_repo import TopicTagRepository
    from core.ports.user_repo import UserRepository
    from core.ports.workspace_repo import WorkspaceRepository
    from core.vector_stores import VectorStore
    from services.orchestrators.auth_service import AuthService
    from services.orchestrators.chat_service import ChatService
    from services.orchestrators.conversion_service import ConversionService
    from services.orchestrators.embedder_swap_service import EmbedderSwapService
    from services.orchestrators.indexing_service import IndexingService
    from services.orchestrators.job_service import JobService
    from services.orchestrators.mcp_service import MCPService
    from services.orchestrators.model_endpoint_service import ModelEndpointService
    from services.orchestrators.partition_service import PartitionService
    from services.orchestrators.preset_service import PresetService
    from services.orchestrators.prompt_service import PromptService
    from services.orchestrators.retrieval_service import RetrievalService
    from services.orchestrators.retrieval_snapshot_service import RetrievalSnapshotService
    from services.orchestrators.user_service import UserService
    from services.orchestrators.workspace_service import WorkspaceService
    from services.storage.originals import OriginalsCleaner


logger = get_logger()

#: How long a Ray task untouched may stay unfinished before the queue sweeper fails it.
_ABANDONED_RAY_GRACE_SECONDS = 300.0

_NO_SETTINGS_MESSAGE = (
    "ServiceContainer was constructed without a Settings instance — "
    "pass Settings to ServiceContainer(...) to wire storage adapters."
)


class ServiceContainer:
    """Populates registries and provides typed factory access."""

    @cached_property
    def readiness_service(self):
        from di.readiness import create_readiness_service

        return create_readiness_service(self)

    def __init__(self, settings: Settings | None = None, *, vector_store: VectorStore | None = None) -> None:
        register_embedders()
        register_llms()
        register_rerankers()
        register_vlms()

        # Validate + freeze the OIDC env config now so misconfiguration
        # (AUTH_MODE=oidc with missing OIDC_*, invalid claim_source,
        # malformed claim_mapping) fails at construction rather than
        # silently at the first login. See OIDCConfig.from_env for the
        # full rule set.
        from core.config.auth import OIDCConfig

        self._oidc_config = OIDCConfig.from_env()

        self._settings = settings
        self._superseded_upload_cleanup: asyncio.Task[None] | None = None
        self._queue_sweeper: Any = None
        self._queue_sweeper_task: asyncio.Task[None] | None = None
        self._initialized = False
        self._inference_clients: list[Any] = []
        self._client_caches: list[dict[str, Any]] = []
        self._embedder_cache: dict[str, Any] = {}
        self._reranker_cache: dict[str, Any] = {}
        self._llm_cache: dict[str, Any] = {}
        self._vlm_cache: dict[str, Any] = {}
        self.embedder_factory = self._missing_named_factory("embedder")
        self.reranker_factory = self._missing_named_factory("reranker")
        self.llm_factory = self._missing_named_factory("llm")
        self.vlm_factory = self._missing_named_factory("vlm")
        self._catalog_store: CatalogStore | None = create_catalog_store(settings) if settings is not None else None
        self._vector_store = vector_store
        if self._vector_store is None and settings is not None:
            self._vector_store = create_vector_store(settings)
        self._upload_store: ObjectStore | None = create_upload_store(settings) if settings is not None else None
        self._auth_service: AuthService | None = None
        self._user_service: UserService | None = None
        self._partition_service: PartitionService | None = None
        self._embedder_swap_service: EmbedderSwapService | None = None
        self._model_endpoint_service: ModelEndpointService | None = None
        self._preset_service: PresetService | None = None
        self._prompt_service: PromptService | None = None
        self._workspace_service: WorkspaceService | None = None
        self._originals_cleaner: OriginalsCleaner | None = None
        self._retrieval_service: RetrievalService | None = None
        self._retrieval_snapshot_service: RetrievalSnapshotService | None = None
        self._chat_service: ChatService | None = None
        self._indexing_service: IndexingService | None = None
        self._job_service: JobService | None = None
        self._conversion_service: ConversionService | None = None
        self._mcp_service: MCPService | None = None
        if settings is not None:
            self._wire_named_component_factories(settings)

    def _require_settings(self) -> Settings:
        """Settings guard for the settings-dependent service properties.

        Without this, ``ServiceContainer()`` (no-settings legacy path)
        fails with a bare ``AttributeError`` on ``self._settings.x`` —
        inconsistent with the ``catalog_store`` / ``vector_store``
        contract, which raises ``RuntimeError(_NO_SETTINGS_MESSAGE)``.
        """
        if self._settings is None:
            raise RuntimeError(_NO_SETTINGS_MESSAGE)
        return self._settings

    def _uses_ray(self) -> bool:
        """Whether indexing runs on Ray (``INDEXING_BACKEND=ray``) rather than the Postgres queue.

        With ``queue`` nothing built here for indexing looks up a Ray actor:
        the dispatcher enqueues in ``jobs``, and the task reads, the pending
        counts and the "indexing in progress" checks read that table.
        """
        from core.config.indexing_backend import uses_ray

        return uses_ray(self._require_settings())

    def _ray_task_state_factory(self) -> Callable[[], Any] | None:
        """The Ray task-state actor's lookup, or ``None`` with the queue backend."""
        if not self._uses_ray():
            return None
        from services.workers.bootstrap import get_task_state_manager

        return get_task_state_manager

    def _queue_job_counter(self) -> Callable[[str], Awaitable[int]] | None:
        """A partition's unfinished queue jobs, with the queue backend: what Ray's active tasks count otherwise."""
        return None if self._uses_ray() else self.job_repo.count_unfinished_partition_jobs

    def _missing_named_factory(self, _kind: str):
        def factory(_name: str = "default"):
            raise RuntimeError(_NO_SETTINGS_MESSAGE)

        return factory

    def _wire_named_component_factories(self, settings: Settings) -> None:
        """Wire Phase 14 named inference factories from ``settings.models``."""
        models = settings.models
        embed_defaults = settings.embedder

        def _embedder_extra_kwargs(cfg: Any) -> dict[str, Any]:
            """Backfill max_model_len/embed_concurrency from static settings when the
            endpoint's ``extra`` omits them (an explicit ``extra`` value wins).

            Also carries ``batch_size`` — only the embedder consumes it, so it is
            injected here rather than for every kind (see factories.py / #712).
            Backfilled only when ``extra`` omits it, so an explicit ``extra``
            value still wins (extra_kwargs_fn is merged last, so an
            unconditional value would override the extra the base kwargs already
            applied)."""
            defaults: dict[str, Any] = {}
            if "batch_size" not in cfg.extra:
                defaults["batch_size"] = cfg.batch_size
            if "max_model_len" not in cfg.extra:
                defaults["max_model_len"] = embed_defaults.max_model_len
            if "embed_concurrency" not in cfg.extra:
                defaults["embed_concurrency"] = embed_defaults.embed_concurrency
            return defaults

        self.embedder_factory, self._embedder_cache = make_component_factory(
            registry=embedder_registry,
            config_section=models.embedder,
            default_impl=DEFAULT_MODEL_IMPLEMENTATIONS["embedder"],
            client_caches=self._client_caches,
            extra_kwargs_fn=_embedder_extra_kwargs,
        )
        self.reranker_factory, self._reranker_cache = make_component_factory(
            registry=reranker_registry,
            config_section=models.reranker,
            default_impl=DEFAULT_MODEL_IMPLEMENTATIONS["reranker"],
            client_caches=self._client_caches,
        )
        self.llm_factory, self._llm_cache = make_component_factory(
            registry=llm_registry,
            config_section=models.llm,
            default_impl=DEFAULT_MODEL_IMPLEMENTATIONS["llm"],
            client_caches=self._client_caches,
        )
        self.vlm_factory, self._vlm_cache = make_component_factory(
            registry=vlm_registry,
            config_section=models.vlm,
            default_impl=DEFAULT_MODEL_IMPLEMENTATIONS["vlm"],
            client_caches=self._client_caches,
        )

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def initialize(self, *, seed_users: bool = False) -> None:
        """Open the storage adapters (asyncpg pool + Alembic migrations).

        ``seed_users`` provisions ``auth.seed_users``. Only the API process
        passes it: Chainlit and the MCP server build their own container in a
        separate process, and the accounts must have one writer. With
        ``FILE_FENCES=postgres`` it also starts the sweep that deletes the
        uploads of superseded queue jobs, so that sweep runs in each API
        process; ``shutdown()`` cancels it.
        """
        if self._catalog_store is not None:
            await self._initialize_step("initializing catalog store", self._catalog_store.initialize)
            await self._initialize_step("checking the indexing backend", self._refuse_an_unasked_switch)
            await self._initialize_step(
                "ensuring admin user",
                lambda: self.user_repo.ensure_admin_user(os.getenv("AUTH_TOKEN")),
            )
            await self._initialize_step("seeding model endpoints", self.model_endpoint_service.seed_defaults)
            await self._initialize_step("loading model endpoints", self.model_endpoint_service.load_all)
            await self._initialize_step("seeding pipeline presets", self.preset_service.seed_defaults)
            await self._initialize_step("loading pipeline presets", self.preset_service.load_all)
            # Prompts resolve request-time from the DB (no in-memory cache to
            # load), so seeding the library from the bundled templates is the
            # only startup step.
            await self._initialize_step("seeding prompts", self.prompt_service.seed_defaults)
            await self._initialize_step("ensuring default partition", self.partition_service.seed_default_partition)
            # After the partitions exist (memberships reference them) and after
            # the admin owns users.id = 1. Run on an empty list too: a removed
            # entry is revoked, the last one included.
            if seed_users and self._settings is not None:
                await self._initialize_step("ensuring seed users", self._ensure_seed_users)
            await self._initialize_step("loading partition configs", self.partition_service.load_partitions)
            # Swaps interrupted by the last shutdown continue where they
            # stopped, and ones another process lets go of later are claimed
            # then. Only schedules the jobs; startup does not wait on them.
            await self._initialize_step("resuming embedder swaps", self.embedder_swap_service.watch)
            # Deletes uploads, so on only with FILE_FENCES=postgres, like every
            # other deletion of originals (D11).
            if (
                seed_users
                and self._settings is not None
                and self._settings.loader.file_fences == "postgres"
                and self._upload_store is not None
                and self._superseded_upload_cleanup is None
            ):
                from services.workers.superseded_upload_cleanup import watch_superseded_uploads

                self._superseded_upload_cleanup = asyncio.create_task(
                    watch_superseded_uploads(self.job_repo, self._upload_store),
                    name="superseded-upload-cleanup",
                )
            if seed_users and self._queue_sweeper_task is None:
                self._start_queue_sweeper()
            if seed_users:
                await self._report_unserved_queue_jobs()
        self._initialized = True

    async def _refuse_an_unasked_switch(self) -> None:
        """Stop a Ray deployment that would move to the queue only because the default changed (#1590).

        Its unfinished Ray tasks would be failed, and its audio and its Marker or
        Docling PDFs would wait for something it doesn't run. A missing
        ``INDEXING_SECRETS_KEY`` doesn't catch it: ``gen_env.py`` adds one to an
        existing ``.env``. Before anything else starts, the queue's sweeper above all.
        """
        from core.config.indexing_backend import queue_by_default

        if self._settings is None or not queue_by_default(self._settings):
            return
        if await self.job_repo.has_ray_jobs():
            raise IndexingBackendNotChosenError()

    async def _report_unserved_queue_jobs(self) -> None:
        """Log queued jobs a Ray backend will never run (a rollback from the queue).

        IDX_03, "Switching a deployment between backends": the API logs an error
        with their count, and ``POST /queue/fail-unserved`` fails them. Never
        blocks or fails startup.
        """
        try:
            from core.config.indexing_backend import uses_ray

            if self._settings is None or not uses_ray(self._settings):
                return
            queued = await self.job_repo.count_unserved_queue_jobs()
        except Exception:
            logger.exception("Could not count the queued jobs a Ray backend will not run")
            return
        if queued:
            logger.error(
                "INDEXING_BACKEND=ray, but queue jobs are still waiting and nothing will run them. "
                "Fail them with POST /queue/fail-unserved, or set INDEXING_BACKEND=queue.",
                queued_jobs=queued,
            )

    async def initialize_indexing_worker(self) -> None:
        """Open what a queue worker process needs, and start the queue's sweeper in it.

        Not :meth:`initialize`: the API seeds the accounts, endpoints, presets,
        prompts and the default partition, and resumes embedder swaps; a
        worker only reads them. It opens the catalog store, loads the model
        endpoints into the settings the indexing factories read, and runs the
        sweeper (in every worker and API process, one round at a time across
        the cluster). The store runs the migrations unless its settings say
        not to: the worker's entrypoint leaves them to the API
        (``di.indexing_worker.worker_settings``).
        """
        await self._initialize_step("initializing catalog store", self.catalog_store.initialize)
        await self._initialize_step("checking the indexing backend", self._refuse_an_unasked_switch)
        await self._initialize_step("loading model endpoints", self.model_endpoint_service.load_all)
        if self._queue_sweeper_task is None:
            self._start_queue_sweeper()
        self._initialized = True

    def _start_queue_sweeper(self) -> None:
        """Run the queue's sweeper in this process, an API's or a queue worker's.

        One round at a time across the cluster. With ``INDEXING_BACKEND=ray``
        it touches queue rows only (``lane IS NOT NULL``), so a Ray-only
        deployment sees a few cheap index probes per round. With ``queue`` it
        also fails the Ray rows a switch left unfinished. Never blocks or
        fails startup.
        """
        try:
            # The vector store removes the chunks of jobs that ended with no
            # later run; without one the records wait for a process that has.
            from core.config.indexing_backend import uses_ray
            from services.workers.queue_sweeper import QueueSweeper

            self._queue_sweeper = QueueSweeper(
                self.job_repo,
                vector_store=self._vector_store,
                # With the queue no Ray tracker runs, so the sweeper settles the
                # Ray tasks a switch left behind (IDX_03, "Switching ...").
                abandoned_ray_grace_seconds=(
                    None if self._settings is None or uses_ray(self._settings) else _ABANDONED_RAY_GRACE_SECONDS
                ),
            )
            self._queue_sweeper_task = asyncio.create_task(self._queue_sweeper.run_forever(), name="queue-sweeper")
        except Exception:
            logger.exception("Queue sweeper not started; expired queue leases wait for another process")
            self._queue_sweeper = None
            self._queue_sweeper_task = None

    async def _ensure_seed_users(self) -> None:
        """Provision ``auth.seed_users``; a failure is logged, never raised.

        Seeding must not keep the API at 503: the accounts it would have
        updated keep their previous state until the next boot. Only the
        exception type is logged, since a driver message or a traceback with
        locals can carry a token or its hash.
        """
        try:
            await self.user_repo.ensure_seed_users(self._settings.auth.seed_users)
        except Exception as exc:
            logger.bind(error_type=type(exc).__name__).error(
                "Seed users not provisioned: the step failed, the API starts without applying auth.seed_users"
            )

    async def _initialize_step(self, label: str, operation: Callable[[], Awaitable[Any]]) -> None:
        """Run one startup step with consistent failure logging."""
        logger.info(f"ServiceContainer.initialize: {label}")
        try:
            await operation()
        except IndexingBackendNotChosenError:
            # Not a failure: a refusal whose message says what to set. Whoever
            # stops the process logs it, and a traceback here would bury it.
            raise
        except Exception:
            logger.exception("ServiceContainer initialization step failed", step=label)
            raise

    async def shutdown(self) -> None:
        """Close inference clients and storage adapters cleanly.

        Best-effort: a failure closing one client must not skip the
        remaining clients, the database pool, or the state reset.
        """
        task, self._superseded_upload_cleanup = self._superseded_upload_cleanup, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        sweeper_task, self._queue_sweeper_task = self._queue_sweeper_task, None
        if sweeper_task is not None:
            sweeper_task.cancel()
            await asyncio.gather(sweeper_task, return_exceptions=True)
        sweeper, self._queue_sweeper = self._queue_sweeper, None
        # The sweeper's callbacks, and those of POST /queue/fail-unserved.
        drains = [source.drain() for source in (sweeper, self._job_service) if source is not None]
        if drains:
            # Before the pool closes: a callback in flight clears its token.
            try:
                await asyncio.wait_for(asyncio.gather(*drains), timeout=10)
            except Exception:  # the hourly token sweep clears what is left
                logger.warning("Queue callbacks still in flight at shutdown were dropped")
        try:
            if self._embedder_swap_service is not None:
                # Before the clients and the pool close under the jobs. Their
                # swaps stay running and resume at the next start.
                await self._embedder_swap_service.shutdown()
            seen_client_ids: set[int] = set()
            for client in self._inference_clients:
                await self._close_inference_client(client, seen_client_ids)
            for cache in self._client_caches:
                for client in list(cache.values()):
                    await self._close_inference_client(client, seen_client_ids)
                cache.clear()
            if self._catalog_store is not None:
                await self._catalog_store.shutdown()
        finally:
            self._inference_clients.clear()
            self._initialized = False

    async def _close_inference_client(self, client: Any, seen_client_ids: set[int]) -> None:
        """Close one tracked inference client once, best-effort."""
        client_id = id(client)
        if client_id in seen_client_ids:
            return
        seen_client_ids.add(client_id)
        aclose = getattr(client, "aclose", None)
        if aclose is None:
            return
        try:
            await aclose()
        except Exception:
            logger.exception("Failed to close inference client")

    @property
    def is_initialized(self) -> bool:
        """True once :meth:`initialize` has completed its async I/O."""
        return self._initialized

    @property
    def config(self) -> Settings:
        """The root settings this container was wired from."""
        return self._require_settings()

    # ------------------------------------------------------------------
    # Storage adapters
    # ------------------------------------------------------------------

    @property
    def catalog_store(self) -> CatalogStore:
        if self._catalog_store is None:
            raise RuntimeError(_NO_SETTINGS_MESSAGE)
        return self._catalog_store

    @property
    def vector_store(self) -> VectorStore:
        """The Phase 7B :class:`MilvusVectorStore` built from settings.

        Cached at construction so repeated property reads return the same
        instance — every fresh build would open a new pymilvus gRPC
        channel.
        """
        if self._vector_store is None:
            raise RuntimeError(_NO_SETTINGS_MESSAGE)
        return self._vector_store

    @property
    def upload_store(self) -> ObjectStore:
        """The :class:`ObjectStore` that holds uploaded files, built from settings."""
        if self._upload_store is None:
            raise RuntimeError(_NO_SETTINGS_MESSAGE)
        return self._upload_store

    # ------------------------------------------------------------------
    # Per-repo accessors (Phase 8 orchestrators take one repo, not the
    # whole store). All fifteen repos are exposed for symmetry and
    # grep-findability: shortcuts for the five real repos plus the ten
    # post-refactoring stubs.
    # ------------------------------------------------------------------

    @property
    def document_repo(self) -> DocumentRepository:
        return self.catalog_store.document_repo

    @property
    def user_repo(self) -> UserRepository:
        return self.catalog_store.user_repo

    @property
    def partition_repo(self) -> PartitionRepository:
        return self.catalog_store.partition_repo

    @property
    def membership_repo(self) -> PartitionMembershipRepository:
        return self.catalog_store.membership_repo

    @property
    def oidc_session_repo(self) -> OIDCSessionRepository:
        return self.catalog_store.oidc_session_repo

    @property
    def workspace_repo(self) -> WorkspaceRepository:
        return self.catalog_store.workspace_repo

    @property
    def job_repo(self) -> JobRepository:
        return self.catalog_store.job_repo

    @property
    def chunk_repo(self) -> ChunkRepository:
        return self.catalog_store.chunk_repo

    @property
    def prompt_repo(self) -> PromptRepository:
        return self.catalog_store.prompt_repo

    @property
    def conversation_repo(self) -> ConversationRepository:
        return self.catalog_store.conversation_repo

    @property
    def audit_log_repo(self) -> AuditLogRepository:
        return self.catalog_store.audit_log_repo

    @property
    def idempotency_repo(self) -> IdempotencyRepository:
        return self.catalog_store.idempotency_repo

    @property
    def entity_repo(self) -> EntityRepository:
        return self.catalog_store.entity_repo

    @property
    def topic_tag_repo(self) -> TopicTagRepository:
        return self.catalog_store.topic_tag_repo

    @property
    def model_endpoint_repo(self) -> ModelEndpointRepository:
        return self.catalog_store.model_endpoint_repo

    @property
    def preset_repo(self) -> PresetRepository:
        return self.catalog_store.preset_repo

    # ------------------------------------------------------------------
    # Orchestrators (Phase 8)
    # ------------------------------------------------------------------

    @property
    def auth_service(self) -> AuthService:
        """AuthService — lazily built, cached for the container's lifetime.

        The OIDC client is only constructed in ``AUTH_MODE=oidc`` (it reads
        required env vars and would raise otherwise); in token mode it is
        ``None`` and the OIDC flow methods refuse cleanly.
        """
        if self._auth_service is None:
            from services.orchestrators.auth_service import AuthService

            cfg = self._oidc_config
            client = None
            if cfg.enabled:
                from services.auth import get_oidc_client

                client = get_oidc_client()
            self._auth_service = AuthService(
                user_repo=self.user_repo,
                oidc_session_repo=self.oidc_session_repo,
                membership_repo=self.membership_repo,
                oidc_client=client,
                config=cfg,
            )
        return self._auth_service

    @property
    def user_service(self) -> UserService:
        """UserService — lazily built, cached for the container's lifetime."""
        if self._user_service is None:
            from services.orchestrators.user_service import UserService

            settings = self._require_settings()
            self._user_service = UserService(
                user_repo=self.user_repo,
                auth_service=self.auth_service,
                default_file_quota=settings.rdb.default_file_quota,
                partition_service=self.partition_service,
                membership_repo=self.membership_repo,
                job_service=self.job_service,
                seed_user_ids=frozenset(seed.external_user_id for seed in settings.auth.seed_users),
            )
        return self._user_service

    @property
    def partition_service(self) -> PartitionService:
        """PartitionService — lazily built, cached for the container's lifetime."""
        if self._partition_service is None:
            from services.orchestrators.partition_service import PartitionService

            settings = self._require_settings()
            self._partition_service = PartitionService(
                partition_repo=self.partition_repo,
                membership_repo=self.membership_repo,
                document_repo=self.document_repo,
                vector_store=self.vector_store,
                user_repo=self.user_repo,
                collection=settings.vectordb.collection_name,
                config=settings,
                task_state_manager_factory=self._ray_task_state_factory(),
                count_unfinished_jobs=self._queue_job_counter(),
                prompt_repo=self.prompt_repo,
                topic_tag_repo=self.topic_tag_repo,
                originals_cleaner=self.originals_cleaner,
            )
        return self._partition_service

    @property
    def embedder_swap_service(self) -> EmbedderSwapService:
        """EmbedderSwapService — lazily built, cached for the container's lifetime."""
        if self._embedder_swap_service is None:
            from services.orchestrators.embedder_swap_service import EmbedderSwapService

            settings = self._require_settings()
            self._embedder_swap_service = EmbedderSwapService(
                partition_repo=self.partition_repo,
                document_repo=self.document_repo,
                vector_store=self.vector_store,
                partition_service=self.partition_service,
                config=settings,
                embedder_factory=lambda name: self.embedder_factory(name),
                collection=settings.vectordb.collection_name,
                model_endpoint_repo=self.model_endpoint_repo,
                refresh_endpoints=lambda: self.model_endpoint_service.load_all(),
                task_state_manager_factory=self._ray_task_state_factory(),
                count_unfinished_jobs=self._queue_job_counter(),
            )
        return self._embedder_swap_service

    @property
    def model_endpoint_service(self) -> ModelEndpointService:
        """ModelEndpointService — DB-backed named model endpoint registry."""
        if self._model_endpoint_service is None:
            from services.orchestrators.model_endpoint_service import ModelEndpointService

            self._model_endpoint_service = ModelEndpointService(
                model_endpoint_repo=self.model_endpoint_repo,
                config=self._require_settings(),
                partition_service=self.partition_service,
                preset_service=self.preset_service,
                prompt_service=self.prompt_service,
                client_caches={
                    "embedder": self._embedder_cache,
                    "reranker": self._reranker_cache,
                    "llm": self._llm_cache,
                    "vlm": self._vlm_cache,
                },
                vector_store=self.vector_store,
            )
        return self._model_endpoint_service

    @property
    def preset_service(self) -> PresetService:
        """PresetService — DB-backed pipeline preset registry."""
        if self._preset_service is None:
            from services.orchestrators.preset_service import PresetService

            self._preset_service = PresetService(
                preset_repo=self.preset_repo,
                config=self._require_settings(),
                partition_service=self.partition_service,
                load_new_endpoints=lambda: self.model_endpoint_service.load_new(),
            )
        return self._preset_service

    @property
    def prompt_service(self) -> PromptService:
        """PromptService — DB-backed prompt library and per-partition overrides."""
        if self._prompt_service is None:
            from services.orchestrators.prompt_service import PromptService

            self._prompt_service = PromptService(
                prompt_repo=self.prompt_repo,
                config=self._require_settings(),
                preset_service=self.preset_service,
                partition_service=self.partition_service,
            )
        return self._prompt_service

    @property
    def originals_cleaner(self) -> OriginalsCleaner | None:
        """Deletes uploaded originals from the upload store once no row references them.

        ``None`` unless ``FILE_FENCES=postgres`` (``originals_cleaner_for``).
        """
        settings = self._require_settings()
        if self._originals_cleaner is None:
            from services.storage.originals import originals_cleaner_for

            self._originals_cleaner = originals_cleaner_for(settings, self.document_repo, self.upload_store)
        return self._originals_cleaner

    @property
    def workspace_service(self) -> WorkspaceService:
        """WorkspaceService — lazily built, cached for the container's lifetime."""
        if self._workspace_service is None:
            from services.orchestrators.workspace_service import WorkspaceService

            settings = self._require_settings()
            self._workspace_service = WorkspaceService(
                workspace_repo=self.workspace_repo,
                document_repo=self.document_repo,
                vector_store=self.vector_store,
                collection=settings.vectordb.collection_name,
                file_fence_repo=(
                    self.catalog_store.file_fence_repo if settings.loader.file_fences == "postgres" else None
                ),
                originals_cleaner=self.originals_cleaner,
            )
        return self._workspace_service

    @property
    def retrieval_service(self) -> RetrievalService:
        """RetrievalService — lazily built, cached for the container's lifetime."""
        if self._retrieval_service is None:
            from di.retrieval import create_retrieval_service
            from services.storage.catalog_searcher import CatalogSearcher
            from services.storage.vector_store_searcher import VectorStoreSearcher

            settings = self._require_settings()
            embed_cfg = settings.embedder
            embedder = set_provider_name(
                self.create_embedder(
                    "vllm",
                    endpoint=embed_cfg.base_url,
                    model_name=embed_cfg.model_name,
                    api_key=embed_cfg.api_key,
                    max_model_len=embed_cfg.max_model_len,
                    timeout=embed_cfg.timeout,
                    batch_size=embed_cfg.batch_size,
                    embed_concurrency=embed_cfg.embed_concurrency,
                ),
                DEFAULT_PROVIDER,
            )

            def _vector_field_for(embedder_name: str) -> str | None:
                endpoint_cfg = settings.models.embedder.get(embedder_name)
                return endpoint_cfg.vector_field if endpoint_cfg is not None else None

            searcher = VectorStoreSearcher(
                vector_store=self.vector_store,
                embedder=embedder,
                document_repo=self.document_repo,
                collection=settings.vectordb.collection_name,
                vector_field=lambda: _vector_field_for("default"),
            )
            searcher = CatalogSearcher(searcher, self.document_repo)

            def searcher_factory(embedder_name: str):
                return CatalogSearcher(
                    VectorStoreSearcher(
                        vector_store=self.vector_store,
                        embedder=self.embedder_factory(embedder_name),
                        document_repo=self.document_repo,
                        collection=settings.vectordb.collection_name,
                        vector_field=_vector_field_for(embedder_name),
                    ),
                    self.document_repo,
                )

            reranker = None
            rcfg = settings.reranker
            if rcfg.enabled:
                reranker = set_provider_name(
                    self.create_reranker(
                        rcfg.provider,
                        endpoint=rcfg.base_url,
                        model_name=rcfg.model_name,
                        api_key=rcfg.api_key,
                        timeout=rcfg.timeout,
                    ),
                    DEFAULT_PROVIDER,
                )
            self._retrieval_service = create_retrieval_service(
                searcher=searcher,
                reranker=reranker,
                config=settings,
                searcher_factory=searcher_factory,
                reranker_factory=self.reranker_factory,
                llm_factory=self.llm_factory,
                prompt_service=self.prompt_service,
                preset_service=self.preset_service,
            )
        return self._retrieval_service

    @property
    def retrieval_snapshot_service(self) -> RetrievalSnapshotService:
        """Public retrieval/index snapshots for reproducible benchmark runs."""
        if self._retrieval_snapshot_service is None:
            from services.orchestrators.retrieval_snapshot_service import RetrievalSnapshotService

            self._retrieval_snapshot_service = RetrievalSnapshotService(
                partition_service=self.partition_service,
                document_repo=self.document_repo,
                retrieval_service=self.retrieval_service,
            )
        return self._retrieval_snapshot_service

    @property
    def chat_service(self) -> ChatService:
        """ChatService — lazily built, cached for the container's lifetime.

        Built by ``di.chat.create_chat_service``, with the steps it runs.
        Shares the same core LLM construction as ``retrieval_service``
        (built from ``settings.llm``); the named ``llm_factory`` lets the
        service honor a partition's ``chat_llm`` model endpoint for
        query generation and answer generation. The web-search service
        comes from the
        ``WebSearchFactory`` (provider is ``None`` when
        ``WEBSEARCH_API_TOKEN`` is unset — web search silently disabled).
        """
        if self._chat_service is None:
            from di.chat import create_chat_service
            from services.websearch import WebSearchFactory

            settings = self._require_settings()
            llm_cfg = settings.llm.model_dump()
            llm = set_provider_name(
                self.create_llm(
                    "vllm",
                    endpoint=llm_cfg["base_url"],
                    model_name=llm_cfg["model"],
                    api_key=llm_cfg.get("api_key", ""),
                    **{k: v for k, v in llm_cfg.items() if k not in ("base_url", "model", "api_key")},
                ),
                DEFAULT_PROVIDER,
            )
            self._chat_service = create_chat_service(
                config=settings,
                llm=llm,
                retrieval_service=self.retrieval_service,
                web_search_service=WebSearchFactory.create_service(settings),
                workspace_service=self.workspace_service,
                prompt_service=self.prompt_service,
                llm_factory=self.llm_factory,
            )
        return self._chat_service

    @property
    def indexing_service(self) -> IndexingService:
        """IndexingService — lazily built, cached for the container's lifetime.

        With ``INDEXING_BACKEND=ray`` it dispatches through the Ray
        ``IndexerPool`` and its actors; with ``queue``, through
        ``QueueDispatcher``, which enqueues in ``jobs`` for a queue worker.
        """
        if self._indexing_service is None:
            from services.orchestrators.indexing_service import IndexingService

            settings = self._require_settings()
            self._indexing_service = IndexingService(
                document_repo=self.document_repo,
                workspace_repo=self.workspace_repo,
                dispatcher=self._indexing_dispatcher(settings),
                config=settings,
                partition_service=self.partition_service,
                preset_service=self.preset_service,
                embedder_factory=lambda name: self.embedder_factory(name),
                upload_store=self.upload_store,
            )
        return self._indexing_service

    def _indexing_dispatcher(self, settings: Settings) -> Any:
        """The dispatcher for ``INDEXING_BACKEND``: the Ray actors' or the Postgres queue's."""
        file_fence_repo = self.catalog_store.file_fence_repo if settings.loader.file_fences == "postgres" else None
        common = {
            "vector_store": self.vector_store,
            "document_repo": self.document_repo,
            "workspace_repo": self.workspace_repo,
            "collection": settings.vectordb.collection_name,
            "file_fence_repo": file_fence_repo,
            "originals_cleaner": self.originals_cleaner,
            "upload_store": self.upload_store,
            "partition_repo": self.partition_repo,
        }
        if self._uses_ray():
            from services.workers.dispatcher import from_ray_namespace

            return from_ray_namespace(job_repo=self.job_repo, **common)
        if file_fence_repo is None:
            # check_indexing_backend refuses this at startup; a container
            # built without that check must not dispatch unfenced either.
            raise ConfigError(
                f"FILE_FENCES={settings.loader.file_fences} with INDEXING_BACKEND=queue: a queue job holds "
                "its file's fence in Postgres. Set FILE_FENCES=postgres, or set INDEXING_BACKEND=ray.",
                code="INDEXING_BACKEND_CONFLICT",
            )
        from services.workers.queue_dispatcher import QueueDispatcher

        return QueueDispatcher(job_repo=self.job_repo, settings=settings, **common)

    @property
    def job_service(self) -> JobService:
        """JobService — lazily built, cached for the container's lifetime.

        With ``INDEXING_BACKEND=ray`` it wraps the ``TaskStateManager`` Ray
        actor directly (8H excepts JobService), resolved lazily so the actor
        only needs to exist at first request. With ``queue`` it reads ``jobs``
        and ``job_stage_state`` only.
        """
        if self._job_service is None:
            from services.orchestrators.job_service import JobService

            if not self._uses_ray():
                self._job_service = JobService(task_state_manager=None, job_repo=self.job_repo)
                return self._job_service

            from services.workers.bootstrap import get_stage_progress_manager, get_task_state_manager

            self._job_service = JobService(
                task_state_manager=get_task_state_manager(),
                job_repo=self.job_repo,
                stage_progress_manager=get_stage_progress_manager(),
            )
        return self._job_service

    @property
    def conversion_service(self) -> ConversionService:
        """ConversionService — lazily built, cached for the container's lifetime.

        The serializer is the in-process ``ParserFileSerializer`` — it runs the
        parser dispatcher directly (GPU backends still dispatch to their pool
        actors, or are refused without Ray) and implements the ``FileSerializer`` port, so the orchestrator
        stays decoupled from the parser/Ray infrastructure.
        """
        if self._conversion_service is None:
            from services.orchestrators.conversion_service import ConversionService
            from services.workers.parsers.file_serializer import build_file_serializer

            settings = self._require_settings()

            async def resolve_transcription_prompt() -> str | None:
                return await self.prompt_service.resolve_prompt("asr_transcription")

            async def resolve_transcription_endpoint():
                # Unlike indexer actors, this parser lives in each API replica.
                # Reload before every direct extract request so an Admin UI save
                # made through another replica is visible on the next audio
                # extraction as well.
                try:
                    await self.model_endpoint_service.load_all()
                except Exception as exc:  # noqa: BLE001 - retain the last good endpoint during a DB outage
                    logger.bind(error=str(exc)).warning("STT endpoint refresh failed; using last loaded endpoint")
                return settings.models.stt.get("default")

            self._conversion_service = ConversionService(
                serializer=build_file_serializer(
                    transcription_prompt_resolver=resolve_transcription_prompt,
                    transcription_endpoint_resolver=resolve_transcription_endpoint,
                ),
                vector_store=self.vector_store,
                collection=settings.vectordb.collection_name,
                document_repo=self.document_repo,
            )
        return self._conversion_service

    @property
    def mcp_service(self) -> MCPService:
        """MCPService — lazily built, cached for the container's lifetime.

        Composes the retrieval/partition/indexing/job/conversion
        orchestrators plus the vector-store port into the application layer
        the standalone MCP server (``api/mcp``) drives. Search defaults and
        bounds come from the ``mcp`` settings section.
        """
        if self._mcp_service is None:
            from services.orchestrators.mcp_service import MCPService

            settings = self._require_settings()
            mcp_cfg = settings.mcp
            self._mcp_service = MCPService(
                retrieval_service=self.retrieval_service,
                partition_service=self.partition_service,
                indexing_service=self.indexing_service,
                job_service=self.job_service,
                conversion_service=self.conversion_service,
                vector_store=self.vector_store,
                collection=settings.vectordb.collection_name,
                upload_store=self.upload_store,
                save_uploaded_files=settings.loader.save_uploaded_files,
                default_top_k=mcp_cfg.default_top_k,
                max_top_k=mcp_cfg.max_top_k,
                similarity_threshold=mcp_cfg.similarity_threshold,
                download_timeout=mcp_cfg.download_timeout,
                max_download_bytes=mcp_cfg.max_download_bytes,
            )
        return self._mcp_service

    # ------------------------------------------------------------------
    # Registry-based inference factories (Phase 6)
    # ------------------------------------------------------------------

    def create_embedder(self, name: str = "vllm", **kwargs):
        """Build an embedder client, tracking it for shutdown cleanup."""
        return self._track(embedder_registry.create(name, **kwargs))

    def create_llm(self, name: str = "vllm", **kwargs):
        """Build an LLM client, tracking it for shutdown cleanup."""
        return self._track(llm_registry.create(name, **kwargs))

    def create_reranker(self, name: str = "infinity", **kwargs):
        """Build a reranker client, tracking it for shutdown cleanup."""
        return self._track(reranker_registry.create(name, **kwargs))

    def create_vlm(self, name: str = "vllm", **kwargs):
        """Build a VLM client, tracking it for shutdown cleanup."""
        return self._track(vlm_registry.create(name, **kwargs))

    def _track(self, client: Any) -> Any:
        """Register a built inference client so :meth:`shutdown` can close it."""
        self._inference_clients.append(client)
        return client
