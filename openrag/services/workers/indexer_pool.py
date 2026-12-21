from __future__ import annotations

import asyncio
import threading
import time
import traceback
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from types import SimpleNamespace
from typing import Any, Literal

import ray
from core.config.model_endpoints import CONTROL_EXTRA_KEYS, DEFAULT_ENDPOINT_ALIAS, embedder_fingerprint
from core.config.root import Settings
from core.models.catalog import (
    CONTENT_CLAIM_TOKEN_METADATA_KEY,
    FILE_FENCE_RENEW_INTERVAL_SECONDS,
    FILE_FENCE_TTL_SECONDS,
    FileFenceKind,
)
from core.observability.file_fence_metrics import record_file_fence_renewal_failure, start_file_fence_series
from core.observability.inference_metrics import DEFAULT_PROVIDER, set_provider_name
from core.ports.object_store import ObjectStore
from core.ports.task_state import TaskStatePort
from core.utils.error_summary import failure_reason_from_exception
from core.utils.exceptions import ConfigError, NotFoundError
from core.utils.failure_kind import classify_failure
from core.utils.object_keys import LEGACY, UPLOADS, parse_key
from services.storage.originals import originals_cleaner_for
from services.workers.failure_reporting import log_interrupted_failure, log_task_failure, submit_task_failure
from services.workers.indexer_actor import IndexerWorker, _display_filename, delete_uploaded_file
from services.workers.indexing_callback import send_indexing_callback
from services.workers.ray_task_state import RayTaskState
from services.workers.ray_utils import retry_idempotent_ray_actor_method
from services.workers.stage_progress_manager import TASK_STAGE_PROGRESS_MANAGER_NAME
from services.workers.worker_lease import (
    end_worker_lease,
    keep_worker_lease,
    wait_for_worker_lease_start,
    worker_lease_loss,
    worker_registration,
)

# The indexer reloads the DB-backed model-endpoint registry at most once per
# this window (and on a miss), bounding both staleness and DB load regardless
# of indexing throughput.
_MODEL_REGISTRY_TTL_SECONDS = 60.0
_CONTENT_CLAIM_RENEW_INTERVAL_SECONDS = 60 * 60
_WORKER_REF_REGISTRATION_TIMEOUT_SECONDS = 60.0
_WORKER_REF_REGISTRATION_POLL_SECONDS = 0.05
_REJECTED_SUBMISSION_ERROR = "Indexer worker submission was rejected before the worker started."
_MISSING_WORKER_REF_ERROR = "Indexer worker did not receive a registered task reference before starting."
# Named detached actors survive API rolling deployments. Keep the dispatcher
# and workers on the same protocol generation whenever their remote contract or
# cross-process indexing semantics change, so new replicas cannot attach to a
# partially compatible actor fleet left by the previous release.
# v4: process_file gained callback_url/callback_token; a v3 worker rejects them.
# v5 (develop): worker-ref-registration wait + TSM set_state fencing semantics.
# v6 (this branch): merge of v4 + v5.
# v6 (develop, independently): STT-preset-aware registry hydration + the
# _active_indexation_config contextvar — a different contract that happened
# to reuse the same version string on its own branch.
# v7: merge of both v6 lineages — neither alone is compatible with this one.
# v8 (develop): max_restarts on the dispatcher and the workers. Ray applies
# actor options only when it creates the actor, and get_if_exists=True reuses a
# detached actor left by the previous release — so without a new name the
# restart policy would silently not apply to exactly the long-running
# deployments that need it (#846).
# v8 (this branch, independently): TaskStateManager now bounds its in-memory
# retention and replaces any actor without that support during bootstrap. That
# replacement kills the old actor id, which strands the dispatcher's and
# workers' cached handles to it, so the indexer generation has to roll too — a
# different contract that happened to reuse the same version string.
# v9: merge of both v8 lineages — neither alone is compatible with this one.
# v10: successful completion and bounded degradation now use one atomic task-
# state method; prior workers can silently settle degraded jobs as clean.
# v11: atomic completion reports cancellation, missing state, and conflicts
# separately; v10 workers interpret all three as the same indexing failure.
# v12: workers write each embedder's own vector field; v11 workers still write
# the shared `vector` field, which the schema-v3 migration drops.
# v13: TaskStateManager fences admission against a task already indexing the
# same file and is replaced during bootstrap when it lacks that method; the
# replacement changes the actor id the previous generation's handles point at.
# v14: workers emit stage history and stamp its tracking version; old detached
# workers are reused by name and would keep settling jobs without that history.
# v15: worker lease renewals carry compact stage snapshots; old actors cannot
# supply fresh live progress to the TaskStateManager.
# v16: new workers also publish snapshots to a separate short-lived store when
# an older detached TaskStateManager is safely reused during rollout.
# v17: workers index .xlsx/.xlsm through the streaming workbook parser. New API
# replicas accept those uploads, while a v16 worker reused by name does not know
# the extension: detect_content_type falls back to TEXT and decode_bytes decodes
# the ZIP without raising, so the binary would be indexed as text.
# v19 combines two independent v18 contracts: preserving unsettled terminal
# outcomes and using has_object_ref for worker-ref ownership. Neither v18 actor
# generation can safely be reused with the combined worker and task-state API.
# v20: submit and process_file take fence_holder_id (#1430); a v19 worker
# rejects it, and a v19 pool would never renew the fence.
# v21 combines v20 with the #664 contract: workers consume the upload's
# file-quota reservation at the catalog insert. A v20 worker reused by name
# counts the file without consuming the slot, so the upload is counted twice
# until its task settles and the user's next upload can be refused; a worker
# from a v20 build of #664 alone would not take fence_holder_id.
# v22: the API accepts .xls uploads, which an old worker would parse as text.
# v23: error callbacks carry error_code and retryable (#1536); a detached v22
# worker reused by name on an external Ray cluster would keep sending neither.
# v24: the pipeline sets Document.extract_images before the parse (#1533); a
# detached v23 worker reused by name on an external Ray cluster would not.
# v25: workers read, delete and write uploads through the object store. A v24
# worker reused by name deletes an upload not kept after indexing by its path,
# leaving the store's hidden .meta file beside it, which the orphan scan never
# lists.
# v26: workers build the upload store from UPLOAD_STORE, S3 included, and hand
# the parser pools the upload's key. A v25 worker reused by name builds the
# filesystem store whatever the setting, and can't read an upload kept in a
# bucket.
# v27: process_file takes callback_metadata, what the callback echoes when a
# replace indexes the previous version's metadata too (#1425). A v26 worker
# reused by name rejects it.
_INDEXER_ACTOR_PROTOCOL_VERSION = "v27"
_INDEXER_POOL_DISPATCHER_ACTOR_NAME = f"IndexerPoolDispatcher-{_INDEXER_ACTOR_PROTOCOL_VERSION}"

# Detached actors default to max_restarts=0, so one that dies — an OOM on a
# large document, a node fault — stays dead and its pool slot is lost until the
# next deploy. Marker and Docling already set 5 on both their pool and their
# workers; the indexer tier had nothing (#846).
_ACTOR_MAX_RESTARTS = 5


def _explicit_indexation_selection(config: dict[str, Any] | None, key: str) -> str | None:
    """Return a nonblank named resource selected by an indexation preset."""
    value = config.get(key) if config is not None else None
    return value.strip() if isinstance(value, str) and value.strip() else None


def _is_usable_stt_endpoint(endpoint: Any) -> bool:
    """Whether a resolved STT endpoint carries what a transcription request needs.

    ``OpenAIAudioClient`` treats an endpoint missing either field as *unset* and
    silently degrades to the ``TRANSCRIBER_*`` fallback, dropping the endpoint's
    ``extra`` request options along with its model. For an explicit preset
    selection that means the file succeeds while a different provider produces
    the transcript — the exact silent substitution a named selection exists to
    prevent, and worse than a stale name because nothing fails to surface it.
    Rows written by ``seed_defaults`` bypass the API's ``validate_stt_fields``
    guard, so an empty ``TRANSCRIBER_MODEL`` can persist such a row.
    """
    return bool(
        (getattr(endpoint, "endpoint", "") or "").strip() and (getattr(endpoint, "model_name", "") or "").strip()
    )


def _indexer_worker_actor_name(index: int) -> str:
    return f"IndexerWorker-{_INDEXER_ACTOR_PROTOCOL_VERSION}-{index}"


def _catalog_rdb_config(settings: Settings) -> Any:
    from services.storage.postgres_store import catalog_rdb_config

    return catalog_rdb_config(settings)


class IndexingRuntime:
    """What indexing a file needs besides its task state, without Ray.

    The Ray path's worker actor (:class:`IndexerWorkerActor`) and the queue
    worker both run files through it: the pipeline and the repositories, the
    model-endpoint registry kept fresh from the database, the partition's
    prompts, the workspace attachment and the upload's settlement. The task's
    state is the caller's: it builds the :class:`IndexerWorker` with its own
    :class:`~core.ports.task_state.TaskStatePort` (:meth:`build_worker`).

    With no argument it builds everything from ``load_config()``, as the Ray
    actor does in its own process. A process that has the API's service
    container passes the container's settings, stores and services instead
    (``di.indexing_runtime.create_indexing_runtime``), so the registry, the
    prompts and the database pool are the container's. An injected catalog
    store is opened again by :meth:`_ensure_catalog`, which is a no-op once
    it is open.

    ``pdf_engines`` is where PDFs convert: on the Ray pools (``"ray"``, the
    actor's default) or in this process (``"local"``, a runtime without Ray).
    """

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        pdf_engines: Literal["ray", "local"] = "ray",
        catalog_store: Any = None,
        vector_store: Any = None,
        upload_store: ObjectStore | None = None,
        model_endpoint_service: Any = None,
        prompt_service: Any = None,
    ) -> None:
        import services.inference.ollama_client  # noqa: F401
        import services.inference.vllm_client  # noqa: F401
        from core.config import load_config
        from core.embeddings import embedder_registry
        from core.utils.logging import get_logger
        from services.storage.milvus_store import MilvusVectorStore
        from services.storage.postgres_store import PostgresStore
        from services.storage.upload_store import upload_store_for
        from services.workers.parsers.parser_dispatcher import (
            build_caption_vlm,
            build_parser_dispatcher,
            configure_pymupdf_pool,
            load_caption_prompt,
        )
        from services.workers.pipeline_builder import build_indexing_pipeline

        cfg = settings if settings is not None else load_config()
        # The same store the API wrote the upload to, built from the same settings.
        self._upload_store = upload_store if upload_store is not None else upload_store_for(cfg)
        # Indexing is where PDFs are parsed in bulk, so the PyMuPDF pool lives
        # here; the API replicas keep the dedicated thread (#997).
        configure_pymupdf_pool(cfg)
        parser = build_parser_dispatcher(
            cfg,
            transcription_prompt_resolver=self._resolve_transcription_prompt,
            transcription_endpoint_resolver=self._resolve_transcription_endpoint,
            pdf_engines=pdf_engines,
        )
        # Kept for start, close and capacity: the engines a lane parses with.
        self._parser = parser
        parser_factory = _build_parser_factory(parser)
        vlm = build_caption_vlm(cfg)
        # Loaded unconditionally: a preset can caption through a *named* VLM
        # endpoint (resolved per-row via vlm_factory, see
        # IndexingPipeline._select_vlm) even when no global default is
        # configured, so gating this on `vlm is not None` would silently skip
        # the prompt for that deployment shape. load_caption_prompt already
        # degrades to None on any load failure, so there's no safety
        # trade-off in always calling it.
        caption_prompt = load_caption_prompt(cfg)
        chunker = _build_chunker(cfg, _build_embedder_window_resolver(cfg)())
        embedder_factory = _build_embedder_factory(cfg)
        vlm_factory = _build_vlm_factory(cfg)
        contextualizer_factory = _build_contextualizer_factory(cfg)
        topic_tagger_factory = _build_topic_tagger_factory(cfg)

        embed_cfg = cfg.embedder
        embedder = set_provider_name(
            embedder_registry.create(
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
        self._vector_store = vector_store if vector_store is not None else MilvusVectorStore(cfg.vectordb)
        pipeline = build_indexing_pipeline(
            parser=parser,
            chunker=chunker,
            embedder=embedder,
            vector_store=self._vector_store,
            vlm=vlm,
            caption_prompt=caption_prompt,
            timeouts=_build_pipeline_timeouts(cfg),
            chunker_factory=_build_chunker_from_config,
            default_chunking=getattr(cfg, "chunker", None),
            embedder_window_resolver=_build_embedder_window_resolver(cfg),
            vector_field_resolver=_build_vector_field_resolver(cfg),
            parser_factory=parser_factory,
            embedder_factory=embedder_factory,
            vlm_factory=vlm_factory,
            contextualizer_factory=contextualizer_factory,
            topic_tagger_factory=topic_tagger_factory,
            defer_replace_cleanup=True,
            # No point letting more of one document's images queue on the VLM
            # gate than the gate will ever admit at once.
            caption_concurrency=cfg.semaphore.vlm_semaphore,
            save_markdown=cfg.loader.save_markdown,
            upload_store=self._upload_store,
        )
        self._catalog_store = (
            catalog_store
            if catalog_store is not None
            else PostgresStore(_catalog_rdb_config(cfg), run_migrations=False)
        )
        self._originals_cleaner = originals_cleaner_for(cfg, self._catalog_store.document_repo, self._upload_store)
        self._catalog_initialized = False
        self._catalog_init_lock = asyncio.Lock()
        # Model-endpoint registry hydration. Unlike the API process, the indexer
        # never runs ModelEndpointService at startup, so cfg.models starts empty
        # and named endpoints (registered via the admin UI) can't resolve here.
        # We hydrate cfg.models from the DB lazily on first use — see
        # _ensure_registry_fresh. The factories above hold a live reference to
        # cfg.models.* so in-place hydration becomes visible to them.
        # Instance-level logger: kept off the module so Ray's by-value pickling
        # of the actor class, this base included, never drags in loguru's
        # enqueue SimpleQueue (a module-global logger referenced by a method
        # makes the class unpicklable). Created in the process, never pickled.
        self._logger = get_logger()
        self._cfg = cfg
        # One actor can process several files concurrently, so the preset
        # snapshot must stay task-local. Construct the ContextVar inside the
        # worker process: a module-level instance makes Ray's actor class
        # unpicklable and prevents the pool from starting.
        self._active_indexation_config: ContextVar[dict[str, Any] | None] = ContextVar(
            "active_indexation_config",
            default=None,
        )
        # Whether "default" resolves via global env/config fallbacks. This keeps
        # reload-on-miss from looping forever when no is_default row exists for a
        # type but the legacy config block can still serve the default endpoint.
        self._has_default_fallbacks = _default_fallbacks(cfg)
        self._has_default_fallback = self._has_default_fallbacks["llm"]
        # Built on first use from the catalog store unless the caller passed its own.
        self._model_endpoint_service: Any = model_endpoint_service
        self._prompt_service: Any = prompt_service
        self._registry_loaded_at: float | None = None
        self._last_miss_reload_at: float | None = None
        self._last_miss_reload_key: tuple[tuple[str, tuple[str, ...]], ...] | None = None
        self._registry_lock = asyncio.Lock()
        self._registry_reload_task: asyncio.Task[None] | None = None
        self._pipeline = pipeline
        # Read only for an upload stored before its key said whether it is
        # kept (``legacy/``): see ``settle_upload``.
        self._save_uploaded_files = cfg.loader.save_uploaded_files
        if cfg.loader.file_fences == "postgres":
            # This worker's refused commits and renewals are counted from 0.
            start_file_fence_series()

    async def start(self, lanes: Iterable[str]) -> None:
        """Start what *lanes* parse with, before their first job.

        A GPU lane's engine loads its parser's models here; the other lanes
        start nothing, and no engine for another lane is built afterwards. On
        the Ray pools (``pdf_engines="ray"``) nothing starts.
        """
        from services.workers.parsers.routing import backend_for_lane

        backends = [backend for backend in map(backend_for_lane, lanes) if backend is not None]
        # Only these: a file whose parser runs on another lane fails here.
        self._parser.allow_local_engines(backends)
        await self._parser.start_engines(backends)

    async def close(self, grace: float) -> None:
        """Close the engines this runtime started or built: running chunks get *grace* seconds, then the children are killed."""
        await self._parser.close_engines(grace)

    def lane_for(self, filename: str, mimetype: str | None, indexation_config: dict[str, Any] | None) -> str:
        """The lane *filename* parses on under this process's settings, as the enqueue chose it under the API's."""
        from core.config.indexation_pipeline import IndexationPipelineConfig
        from services.workers.parsers.routing import lane_for

        config = IndexationPipelineConfig.model_validate(indexation_config) if indexation_config is not None else None
        return lane_for(filename, mimetype, config, self._cfg)

    def capacity(self, lane: str) -> int | None:
        """How many of *lane*'s jobs this process can parse at once: a GPU lane's engine slots, ``None`` for the others."""
        from services.workers.parsers.routing import backend_for_lane

        backend = backend_for_lane(lane)
        if backend is None:
            return None
        return self._parser.engine_slots(backend)

    async def check_dependencies(self, *, embedder_name: str | None) -> None:
        """Check that the vector store answers and the file's embedder embeds, before parsing it.

        A file that would wait on a service that is down fails as a
        ``dependency`` failure here, without a parse per retry. A vector store
        error that isn't already one of OpenRag's is raised as
        :class:`~core.utils.exceptions.VDBConnectionError`.
        """
        from core.utils.exceptions import OpenRAGError, VDBConnectionError

        check_health = getattr(self._vector_store, "check_health", None)
        if check_health is not None:
            try:
                await check_health()
            except OpenRAGError:
                raise
            except Exception as exc:
                raise VDBConnectionError(f"The vector store did not answer: {exc}") from exc
        check_embedder = getattr(self._pipeline, "check_embedder", None)
        if check_embedder is not None:
            await check_embedder(embedder_name)

    def build_worker(self, task_state: TaskStatePort, *, max_active_tasks: int) -> IndexerWorker:
        """The worker that runs this runtime's files, reporting through ``task_state``."""
        return IndexerWorker(
            pipeline=self._pipeline,
            task_state=task_state,
            document_repo=self._catalog_store.document_repo,
            topic_tag_repo=self._catalog_store.topic_tag_repo,
            job_repo=self._catalog_store.job_repo,
            file_fence_repo=self._catalog_store.file_fence_repo,
            vector_store=self._vector_store,
            collection=self._cfg.vectordb.collection_name,
            stage_writer_max_active_tasks=max_active_tasks,
            originals_cleaner=self._originals_cleaner,
            upload_store=self._upload_store,
        )

    async def _ensure_catalog(self) -> None:
        if self._catalog_initialized:
            return
        async with self._catalog_init_lock:
            if self._catalog_initialized:
                return
            await self._catalog_store.initialize()
            self._catalog_initialized = True

    def _get_prompt_service(self) -> Any:
        if self._prompt_service is None:
            from services.orchestrators.prompt_service import PromptService

            self._prompt_service = PromptService(
                prompt_repo=self._catalog_store.prompt_repo,
                config=self._cfg,
            )
        return self._prompt_service

    async def _resolve_transcription_prompt(self) -> str | None:
        """Resolve the active preset's ASR prompt, else the type's global default.

        The preset name is captured when the file is dispatched, matching the
        endpoint and the other indexation-stage settings. Prompt content itself
        stays live: ``resolve_prompt`` re-reads it, so an Admin UI edit applies to
        the next transcription without recreating the long-lived parser client.
        A selected prompt that no longer exists fails the file rather than
        silently changing its transcription instructions.
        """
        selected_name = _explicit_indexation_selection(
            self._active_indexation_config.get(),
            "asr_transcription_prompt_name",
        )
        try:
            if selected_name is not None:
                return await self._get_prompt_service().resolve_prompt(
                    "asr_transcription",
                    names=[selected_name],
                    strict_names=True,
                )
            return await self._get_prompt_service().resolve_prompt(
                "asr_transcription",
            )
        except NotFoundError:
            raise
        except Exception as exc:  # noqa: BLE001 - a prompt lookup must not fail a file
            self._logger.warning(f"ASR transcription prompt resolution failed: {exc}")
            return None

    def _resolve_transcription_endpoint(self) -> Any | None:
        """Return the active preset's OpenAI-compatible STT endpoint.

        The parser holds this resolver rather than a static client config. The
        indexer refreshes ``cfg.models`` from the endpoint registry on its
        existing bounded refresh cycle, so a saved Admin UI endpoint takes
        effect without recreating the long-lived Ray actor. An unset selection
        uses the global default; a selected endpoint that is stale *or*
        incomplete fails the file rather than silently switching providers.
        """
        models = getattr(self._cfg, "models", None)
        stt = getattr(models, "stt", None)
        selected_name = _explicit_indexation_selection(self._active_indexation_config.get(), "stt")
        if stt is None:
            if selected_name:
                raise KeyError(f"Unknown STT endpoint '{selected_name}': the endpoint registry is unavailable.")
            return None
        endpoint = stt.get(selected_name or "default")
        if selected_name:
            if endpoint is None:
                raise KeyError(f"Unknown STT endpoint '{selected_name}'. Available: {list(stt)}")
            if not _is_usable_stt_endpoint(endpoint):
                raise KeyError(
                    f"STT endpoint '{selected_name}' selected by the active indexation preset is incomplete: "
                    "both an endpoint URL and a model name are required."
                )
        # An unset selection keeps the historical contract: the global default may
        # be absent or incomplete, and the parser falls back to TRANSCRIBER_*.
        return endpoint

    async def _ensure_registry_fresh(self, required_model_names: dict[str, list[str]] | list[str]) -> None:
        """Hydrate ``cfg.models`` from the DB so named endpoints resolve here.

        The hit path is lock-free and does no I/O. A reload happens only on first
        use (``initial``), once the registry goes stale (``ttl``), or when a
        requested name is missing (``miss``, rate-limited to once per window so a
        deleted/typo'd name can't storm the DB). Reloads are single-flight via
        ``_registry_lock``.

        Latency: ``ttl`` refreshes run **in the background** — the current
        registry is still valid, so no file waits on the DB. Only ``initial`` and
        ``miss`` block, because the triggering file needs an endpoint that isn't
        loaded yet; both are rare and rate-limited.
        """
        decision = self._reload_decision(required_model_names)
        if decision is None:
            return
        if decision == "ttl":
            if self._registry_reload_task is None or self._registry_reload_task.done():
                self._registry_reload_task = asyncio.create_task(self._reload_registry(required_model_names))
            return
        await self._reload_registry(required_model_names)

    async def _reload_registry(self, required_model_names: dict[str, list[str]] | list[str]) -> None:
        """Single-flight reload of the model-endpoint registry from the DB."""
        async with self._registry_lock:
            decision = self._reload_decision(required_model_names)
            if decision is None:  # another reload refreshed it while we waited
                return
            now = await self._load_registry(decision)
            if decision == "miss":
                self._last_miss_reload_at = now
                self._last_miss_reload_key = _required_model_names_key(required_model_names)

    async def _load_registry(self, reason: str) -> float:
        """Reload ``cfg.models`` from the DB. The caller holds ``_registry_lock``."""
        try:
            if self._model_endpoint_service is None:
                from services.orchestrators.model_endpoint_service import ModelEndpointService

                self._model_endpoint_service = ModelEndpointService(
                    model_endpoint_repo=self._catalog_store.model_endpoint_repo,
                    config=self._cfg,
                )
            await self._model_endpoint_service.load_all()
        except Exception as exc:  # noqa: BLE001 - a reload must never fail (or crash) a file
            self._logger.warning(f"Model endpoint registry reload failed ({reason}): {exc}")
        # Stamp the clock even on failure so a persistent error degrades to
        # one retry per window rather than one attempt per file.
        now = time.monotonic()
        self._registry_loaded_at = now
        return now

    async def _reload_if_embedder_edited(self, embedder_name: str | None) -> None:
        """Reload the registry now if this file's embedder was edited since it loaded (#958).

        The catalog write refuses a file whose partition's embedder no longer
        matches the config it embedded with. Left to the TTL, every file started
        in the minute after an edit would embed with the old config and be
        refused at the end; one read of the endpoint's row here lets them embed
        with the new one instead. Never raises: the catalog write is the check
        that holds, this only keeps it from having to fail files.
        """
        name = embedder_name or DEFAULT_ENDPOINT_ALIAS
        try:
            stored = await self._stored_embedder_fingerprint(name)
        except Exception as exc:  # noqa: BLE001 - see above
            self._logger.warning(f"Could not check embedder '{name}' for edits: {exc}")
            return
        if stored is None or stored == self._loaded_embedder_fingerprint(name):
            return
        async with self._registry_lock:
            # Files started together all see the edit; the first one reloads.
            if stored != self._loaded_embedder_fingerprint(name):
                await self._load_registry("edited")

    async def _stored_embedder_fingerprint(self, name: str) -> dict[str, str | None] | None:
        repo = self._catalog_store.model_endpoint_repo
        if name == DEFAULT_ENDPOINT_ALIAS:
            row = next((r for r in await repo.list_all("embedder") if r.is_default), None)
        else:
            row = await repo.get(name, "embedder")
        return embedder_fingerprint(row.endpoint, row.model_name, row.extra) if row is not None else None

    def _loaded_embedder_fingerprint(self, name: str) -> dict[str, str | None] | None:
        models = getattr(self._cfg, "models", None)
        model_cfg = models.embedder.get(name) if models is not None else None
        if model_cfg is None and name == DEFAULT_ENDPOINT_ALIAS:
            model_cfg = _global_embedder_endpoint_config(self._cfg)
        if model_cfg is None:
            return None
        return embedder_fingerprint(model_cfg.endpoint, model_cfg.model_name, model_cfg.extra)

    def _reload_decision(self, required_model_names: dict[str, list[str]] | list[str]) -> str | None:
        models = getattr(self._cfg, "models", None)
        required = _normalise_required_model_names(required_model_names)
        missing = False
        for model_type, names in required.items():
            registry = getattr(models, model_type, {}) if models is not None else {}
            has_fallback = _has_default_fallback(self, model_type)
            if any(name not in registry and not (name == "default" and has_fallback) for name in names):
                missing = True
                break
        return _registry_reload_decision(
            loaded_at=self._registry_loaded_at,
            last_miss_at=self._last_miss_reload_at,
            last_miss_key=getattr(self, "_last_miss_reload_key", None),
            missing_key=_required_model_names_key(required_model_names),
            now=time.monotonic(),
            ttl=_MODEL_REGISTRY_TTL_SECONDS,
            missing=missing,
        )

    # Enrichment stage → (enable flag, prompt_type, preset name-field, row key).
    # The name-field is the indexation-preset config key naming a library prompt
    # for that stage. Only enabled stages are resolved, so a file that neither
    # contextualizes nor tags nor captions pays no prompt-resolution cost.
    _INGEST_PROMPTS = (
        ("enable_contextualization", "chunk_contextualizer", "contextualization_prompt_name", "contextualizer_prompt"),
        ("enable_topic_tagging", "topic_tagger", "topic_tagging_prompt_name", "topic_tagger_prompt"),
        ("enable_image_captioning", "image_captioning", "image_captioning_prompt_name", "caption_prompt"),
    )

    async def _resolve_ingest_prompts(self, partition: str, indexation_config: dict[str, Any]) -> dict[str, str]:
        """Resolve the enabled enrichment prompts for this file's indexation preset.

        Returns ``{row_key: prompt_text}`` for each enabled stage. Each is
        resolved by the preset's ``*_prompt_name`` (a named library prompt) →
        global default → disk seed, so it always yields a string; any failure is
        swallowed and the stage falls back to its own disk-loaded prompt rather
        than failing the file.
        """
        # Fall back to the model's own default for an absent key, not to False:
        # enable_image_captioning defaults to True, so a sparse config (one that
        # simply omits the flag) still captions during ingest. A bare .get() read
        # that as disabled, skipped resolution, and left captioning silently on
        # the disk seed — ignoring both the preset's *_prompt_name and the type's
        # library default, with nothing surfacing the divergence.
        enabled = [
            (pt, name_field, key)
            for flag, pt, name_field, key in self._INGEST_PROMPTS
            if indexation_config.get(flag, _ingest_flag_default(flag))
        ]
        if not enabled:
            return {}
        prompt_service = self._get_prompt_service()
        resolved: dict[str, str] = {}
        for prompt_type, name_field, row_key in enabled:
            try:
                resolved[row_key] = await prompt_service.resolve_prompt(
                    prompt_type, names=[indexation_config.get(name_field)]
                )
            except Exception as exc:  # noqa: BLE001 - resolution must never fail a file
                self._logger.warning(f"Prompt resolution failed for '{prompt_type}' (partition={partition}): {exc}")
        return resolved

    async def prepare(
        self,
        *,
        path: str,
        metadata: dict[str, Any],
        partition: str,
        indexation_config: dict[str, Any] | None,
        embedder_name: str | None,
    ) -> dict[str, str]:
        """Get ready to run a file: the catalog, its model endpoints, its prompts. Returns the prompts.

        The registry is reloaded when an endpoint the file needs is missing, or
        stale, and right away when its embedder was edited. The enrichment-stage
        prompts are resolved once for the file (partition override, then global
        default, then disk seed), so per-chunk work reuses one resolved string
        instead of hitting the database per chunk.
        """
        from services.workers.parsers.parser_dispatcher import routes_to_openai_audio_loader

        await self._ensure_catalog()
        await self._ensure_registry_fresh(
            _required_model_endpoint_names(
                indexation_config,
                embedder_name,
                include_selected_stt=routes_to_openai_audio_loader(
                    self._cfg,
                    _display_filename(path, metadata),
                    metadata.get("mimetype"),
                ),
            )
        )
        await self._reload_if_embedder_edited(embedder_name)
        return await self._resolve_ingest_prompts(partition, indexation_config or {})

    async def holds_file_fence(self, *, partition: str, file_id: str, holder_id: str | None) -> bool:
        """Whether this task still holds the file's fence; always True without fences."""
        if not holder_id or not file_id or self._catalog_store.file_fence_repo is None:
            return True
        fence = await self._catalog_store.file_fence_repo.get(partition=partition, file_id=file_id)
        return fence is not None and fence.holder_id == holder_id

    async def attach_to_workspaces(
        self,
        *,
        task_id: str,
        partition: str,
        file_id: str,
        workspace_ids: list[str],
        fence_holder_id: str | None,
        queue_attempt: tuple[int, str] | None = None,
    ) -> None:
        """Attach an indexed file to its workspaces, its last write; or keep it on its own if one fails.

        ``queue_attempt`` is ``(attempt, lease_owner)`` for a queue job: each
        insert checks the attempt still holds the job (its id is
        ``task_id``), and an attempt that doesn't writes nothing more, not
        even the file's independent ownership: ``FileFenceLostError`` is raised.
        """
        from core.utils.exceptions import FileFenceLostError

        token = (task_id, *queue_attempt) if queue_attempt is not None else None
        # Every write of the attachment carries it: the inserts, then the file's ownership either way.
        guarded = {"queue_attempt": token} if token is not None else {}
        results = await asyncio.gather(
            *(
                self._catalog_store.workspace_repo.add_files_to_workspace(partition, workspace_id, [file_id], **guarded)
                for workspace_id in workspace_ids
            ),
            return_exceptions=True,
        )
        cancelled = next((result for result in results if isinstance(result, asyncio.CancelledError)), None)
        if cancelled is not None:
            raise cancelled
        stale = next((result for result in results if isinstance(result, FileFenceLostError)), None)
        if stale is not None:
            raise stale
        failures = [
            (workspace_id, result)
            for workspace_id, result in zip(workspace_ids, results, strict=True)
            if isinstance(result, Exception) or result
        ]
        if not failures:
            await self._catalog_store.document_repo.finalize_file_workspace_ownership(
                file_id, partition, workspace_ids, **guarded
            )
            return
        protected = await self._catalog_store.document_repo.mark_file_independently_indexed(
            file_id, partition, **guarded
        )
        if not protected and not await self.holds_file_fence(
            partition=partition, file_id=file_id, holder_id=fence_holder_id
        ):
            # A delete took the file over once it was indexed:
            # there is nothing left to attach or protect.
            self._logger.bind(file_id=file_id, partition=partition, task_id=task_id).info(
                "File deleted during its workspace attachment."
            )
            return
        if not protected:
            raise RuntimeError(f"Cannot protect indexed file '{file_id}': cleanup already started or file missing")
        for workspace_id, error in failures:
            # Bound, not passed to warning(): keyword arguments make loguru
            # str.format the message, which holds the exception text.
            reason = {"error_reason": failure_reason_from_exception(error)} if isinstance(error, Exception) else {}
            self._logger.bind(
                file_id=file_id,
                partition=partition,
                task_id=task_id,
                workspace_id=workspace_id,
                **reason,
            ).warning(
                f"Failed to attach indexed file to workspace '{workspace_id}'; file retained independently: {error}"
            )

    @contextmanager
    def indexation_config_active(self, indexation_config: dict[str, Any] | None) -> Iterator[None]:
        """Make ``indexation_config`` the running file's, for the resolvers that read it (STT, ASR prompt)."""
        token = self._active_indexation_config.set(indexation_config)
        try:
            yield
        finally:
            self._active_indexation_config.reset(token)

    async def settle_upload(self, object_key: str | None, path: str, *, succeeded: bool) -> None:
        """Delete a settled task's upload if its key says it isn't kept, or if its job failed.

        The key, not this worker's ``SAVE_UPLOADED_FILES``: a worker reused by
        name keeps the value it was created with, and a ``helm upgrade``
        changing the setting doesn't restart it. An ``uploads/`` key goes
        whatever the outcome. An ``originals/`` one stays, unless the job
        failed and no row references it: the job may have written its row
        before it failed. A ``legacy/`` upload, stored before a key said
        which, follows the setting.
        """
        store = self._upload_store
        if store is None:
            return
        key = store.key_of({"object_key": object_key, "source": path})
        if key is None:
            self._logger.warning(
                f"The upload store doesn't keep {path}, so the task's upload was not deleted. "
                "Does this worker's DATA_DIR resolve to the API's?"
            )
            return
        prefix = parse_key(key).prefix
        if prefix == UPLOADS or (prefix == LEGACY and not self._save_uploaded_files):
            await delete_uploaded_file(store, key, self._logger)
        elif not succeeded and self._originals_cleaner is not None:
            await self._originals_cleaner.delete_unreferenced([key])


@ray.remote
class IndexerWorkerActor(IndexingRuntime):
    """Thin Ray actor wrapping ``IndexerWorker`` — one instance per pool slot.

    A worker runs up to ``ray.indexer.max_tasks_per_worker`` files concurrently
    (its Ray ``max_concurrency``). ``IndexerPool`` holds ``ray.indexer.pool_size``
    of these and load-balances across them.
    """

    def __init__(self, namespace: str = "openrag") -> None:
        self._namespace = namespace
        super().__init__()
        task_state_manager = ray.get_actor("TaskStateManager", namespace=self._namespace)
        self._task_state_manager = task_state_manager
        self._stage_progress_manager = self._get_stage_progress_manager()
        # Held here too: a pre-flight failure below runs before the worker's own
        # except block, so it must report its own terminal state and callback.
        self._tsm = task_state_manager
        self._worker = self.build_worker(
            RayTaskState(task_state_manager, job_repo=self._catalog_store.job_repo),
            max_active_tasks=self._cfg.ray.indexer.max_tasks_per_worker,
        )

    async def process_file(
        self,
        *,
        task_id: str,
        path: str,
        metadata: dict[str, Any],
        partition: str,
        user: dict[str, Any] | None = None,
        workspace_ids: list[str] | None = None,
        replace: bool = False,
        indexation_config: dict[str, Any] | None = None,
        embedder_name: str | None = None,
        callback_url: str | None = None,
        callback_token: str | None = None,
        require_existing_partition: bool = False,
        fence_holder_id: str | None = None,
        object_key: str | None = None,
        callback_metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        content_claim_token = metadata.get(CONTENT_CLAIM_TOKEN_METADATA_KEY)
        worker_metadata = {key: value for key, value in metadata.items() if key != CONTENT_CLAIM_TOKEN_METADATA_KEY}
        # What the callback echoes: the request's own metadata, when a replace
        # added the previous version's keys to the metadata indexed.
        if callback_metadata is None:
            callback_metadata = worker_metadata
        stage_progress_manager = self._get_stage_progress_manager()
        # Started before anything else, so the first renewal also tells the
        # task state this task left the actor's queue. Until the finally below,
        # a renewal answered False cancels this task.
        working = True
        succeeded = False
        fence_file_id = str(metadata.get("file_id") or "")
        # The workspace attachment below is the file's last write.
        attachment_follows = bool(workspace_ids) and not replace and bool(fence_file_id)
        fence_renewal: asyncio.Task | None = None
        lease_started = asyncio.Event()
        worker_lease = asyncio.create_task(
            keep_worker_lease(
                self._task_state_manager,
                task_id,
                worker_task=asyncio.current_task(),
                logger=self._logger,
                started=lease_started,
                is_working=lambda: working,
                snapshot_provider=lambda: self._worker.get_stage_progress_snapshot(task_id),
                stage_progress_sink=getattr(
                    getattr(stage_progress_manager, "set_snapshot", None),
                    "remote",
                    None,
                ),
            )
        )

        def stop_lease_interrupting() -> None:
            # A failure being reported must not be stopped by the lease: the
            # handler below would report the lost lease as a second failure, log
            # and notify again, and overwrite the recorded reason.
            nonlocal working
            working = False

        try:
            try:
                # A pickup the task state refuses (a task cancelled or abandoned
                # while queued) is cancelled here, before any work; one it never
                # answers fails the task.
                await wait_for_worker_lease_start(lease_started, worker_lease)
                await self._await_worker_ref_registration(task_id)
                await self._ensure_catalog()
                if fence_holder_id:
                    # The pool renews the fence too, but only while the pool
                    # actor lives; this renewal lives as long as the work.
                    fence_renewal = asyncio.create_task(
                        self._worker.keep_file_fence_alive(
                            partition=partition, file_id=fence_file_id, holder_id=fence_holder_id
                        )
                    )
                resolved_prompts = await self.prepare(
                    path=path,
                    metadata=metadata,
                    partition=partition,
                    indexation_config=indexation_config,
                    embedder_name=embedder_name,
                )
            except Exception as exc:
                # Not BaseException: a cancellation here must not notify or be
                # reported as failed (same rule as set_failed_if_not_cancelled).
                stop_lease_interrupting()
                await self._worker.release_file_fence(
                    partition=partition, file_id=str(metadata.get("file_id") or ""), holder_id=fence_holder_id
                )
                await self._report_task_failure(
                    task_id,
                    exc,
                    traceback.format_exc(),
                    partition=partition,
                    callback_metadata=callback_metadata,
                    callback_url=callback_url,
                    callback_token=callback_token,
                )
                raise
            file_id = metadata.get("file_id", "")

            async def attach_to_workspaces() -> None:
                await self.attach_to_workspaces(
                    task_id=task_id,
                    partition=partition,
                    file_id=file_id,
                    workspace_ids=workspace_ids,
                    fence_holder_id=fence_holder_id,
                )

            # With a Postgres fence the attachment runs inside the worker's run,
            # before the fence is released and the task reported COMPLETED: a
            # client that reacts to the outcome must find the file fully written
            # and free. Without one, the run is reported first, as before.
            attach_inside_run = attachment_follows and bool(fence_holder_id)
            token = self._active_indexation_config.set(indexation_config)
            try:
                result = await self._worker.process_file(
                    task_id=task_id,
                    path=path,
                    object_key=object_key,
                    metadata=worker_metadata,
                    partition=partition,
                    user=user,
                    workspace_ids=workspace_ids,
                    replace=replace,
                    indexation_config=indexation_config,
                    embedder_name=embedder_name,
                    callback_url=callback_url,
                    callback_token=callback_token,
                    callback_metadata=callback_metadata,
                    require_existing_partition=require_existing_partition,
                    resolved_prompts=resolved_prompts,
                    on_failure_report=stop_lease_interrupting,
                    fence_holder_id=fence_holder_id,
                    before_success=attach_to_workspaces if attach_inside_run else None,
                )
            finally:
                self._active_indexation_config.reset(token)
                if attach_inside_run:
                    # The worker releases after the attachment, but not when a
                    # cancellation stops it there. Releasing twice is harmless.
                    await self._worker.release_file_fence(
                        partition=partition, file_id=fence_file_id, holder_id=fence_holder_id
                    )
            if attachment_follows and not attach_inside_run:
                try:
                    await attach_to_workspaces()
                except Exception as exc:
                    # The file is already indexed and reported COMPLETED by the worker.
                    self._logger.bind(file_id=file_id, partition=partition, task_id=task_id).opt(exception=exc).error(
                        "Workspace attachment failed after indexing.", error_reason=failure_reason_from_exception(exc)
                    )
                    raise
            succeeded = True
            return result
        except asyncio.CancelledError:
            # The lease stopped this worker because the task state stopped
            # answering: no one cancelled the task, so it failed.
            lost = worker_lease_loss(worker_lease)
            if lost is None:
                raise
            asyncio.current_task().uncancel()
            await self._worker.release_file_fence(
                partition=partition, file_id=str(metadata.get("file_id") or ""), holder_id=fence_holder_id
            )
            await self._report_task_failure(
                task_id,
                lost,
                "".join(traceback.format_exception(lost)),
                partition=partition,
                callback_metadata=callback_metadata,
                callback_url=callback_url,
                callback_token=callback_token,
            )
            raise lost from None
        finally:
            # Set before the first await: a cancellation the lease issued
            # earlier was delivered to the work above, and none can land in
            # the claim release or the lease teardown below.
            working = False
            if fence_renewal is not None:
                fence_renewal.cancel()
            content_sha256 = metadata.get("content_sha256")
            file_id = metadata.get("file_id")
            if content_sha256 and file_id and content_claim_token:
                try:
                    await self._ensure_catalog()
                    await self._catalog_store.document_repo.release_content_sha256_claim(
                        file_id=file_id,
                        partition=partition,
                        content_sha256=content_sha256,
                        claim_token=content_claim_token,
                    )
                except Exception as exc:  # noqa: BLE001 - stale claims expire automatically
                    self._logger.warning(f"Failed to release content deduplication claim for {file_id}: {exc}")
            # Settle the upload once indexing has, success or failure. Done
            # here rather than in the worker so it also covers pre-processing
            # failures (catalog/registry init, or the SERIALIZING state update)
            # that never enter the worker's try block.
            try:
                await self.settle_upload(object_key, path, succeeded=succeeded)
            finally:
                worker_lease.cancel()
                await asyncio.gather(
                    worker_lease, *([fence_renewal] if fence_renewal is not None else []), return_exceptions=True
                )
                await end_worker_lease(self._task_state_manager, task_id, logger=self._logger)
                await self._remove_stage_progress_snapshot(task_id)

    async def _remove_stage_progress_snapshot(self, task_id: str) -> None:
        manager = getattr(self, "_stage_progress_manager", None)
        remote = getattr(getattr(manager, "remove_snapshot", None), "remote", None)
        if remote is None:
            return
        try:
            await asyncio.wait_for(asyncio.gather(remote(task_id)), timeout=2.0)
        except Exception as exc:  # noqa: BLE001 - expired snapshots are still bounded
            self._logger.warning(
                f"Failed to remove live stage progress for task {task_id}: {type(exc).__name__}: {exc}"
            )

    def _get_stage_progress_manager(self) -> Any | None:
        """Connect to the optional progress sidecar when it is available."""
        manager = getattr(self, "_stage_progress_manager", None)
        if manager is not None:
            return manager
        try:
            manager = ray.get_actor(TASK_STAGE_PROGRESS_MANAGER_NAME, namespace=self._namespace)
        except ValueError:
            return None
        except Exception as exc:  # noqa: BLE001 - live progress is an optional sidecar
            logger = getattr(self, "_logger", None)
            if logger is None:
                from core.utils.logging import get_logger

                logger = get_logger()
            logger.warning(f"Failed to connect to optional stage progress sidecar: {type(exc).__name__}: {exc}")
            return None
        self._stage_progress_manager = manager
        return manager

    async def close_stage_writer(self) -> None:
        """Drain this worker's bounded stage-history queue before retirement."""
        await self._worker.close_stage_writer()

    async def _report_task_failure(
        self,
        task_id: str,
        exc: Exception,
        tb: str,
        *,
        partition: str,
        callback_metadata: dict[str, Any],
        callback_url: str | None,
        callback_token: str | None,
    ) -> None:
        error_reason = failure_reason_from_exception(exc)
        log = self._logger.bind(file_id=callback_metadata.get("file_id", ""), partition=partition, task_id=task_id)
        try:
            was_failed = await retry_idempotent_ray_actor_method(
                lambda: submit_task_failure(
                    self._tsm,
                    task_id,
                    tb,
                    error_reason,
                ),
                task_description=f"set_failed_if_not_cancelled({task_id})",
            )
        except asyncio.CancelledError:
            log_interrupted_failure(log, exc, error_reason)
            raise
        except Exception:
            was_failed = True
        if was_failed:
            log_task_failure(log, exc, error_reason)
            await send_indexing_callback(
                callback_url,
                partition,
                callback_metadata.get("file_id", ""),
                "error",
                callback_metadata,
                callback_token=callback_token,
                failure=classify_failure(exc),
            )

    async def _await_worker_ref_registration(self, task_id: str) -> None:
        """Do not start indexing until cancellation can target this worker."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _WORKER_REF_REGISTRATION_TIMEOUT_SECONDS
        # has_object_ref keeps this worker from borrowing its own task's ref
        # (see TaskStateManager.has_object_ref); a TSM from an older release
        # lacks it, and a real handle raises AttributeError for it then.
        has_ref = getattr(getattr(self._task_state_manager, "has_object_ref", None), "remote", None)
        method = "has_object_ref" if has_ref is not None else "get_object_ref"
        poll = has_ref or self._task_state_manager.get_object_ref.remote
        while loop.time() < deadline:
            remaining = max(0.01, deadline - loop.time())
            object_ref = await retry_idempotent_ray_actor_method(
                lambda: poll(task_id),
                recovery_timeout=remaining,
                task_description=f"{method}({task_id}) before indexing",
            )
            ref = object_ref.get("ref") if isinstance(object_ref, dict) else object_ref
            if ref is not None and ref is not False:
                return
            await asyncio.sleep(min(_WORKER_REF_REGISTRATION_POLL_SECONDS, remaining))

        await retry_idempotent_ray_actor_method(
            lambda: submit_task_failure(
                self._task_state_manager,
                task_id,
                _MISSING_WORKER_REF_ERROR,
                _MISSING_WORKER_REF_ERROR,
            ),
            task_description=f"set_failed_if_not_cancelled({task_id}) after missing worker ref",
        )
        raise RuntimeError(_MISSING_WORKER_REF_ERROR)


@ray.remote
class IndexerPool:
    """Single detached dispatcher actor over a fleet of ``IndexerWorkerActor``.

    Exactly **one** instance per protocol generation exists cluster-wide — it is
    created named, detached and with ``get_if_exists=True`` (see
    :func:`build_indexer_pool`). Every API process and every Ray Serve replica
    on the current generation therefore shares the *same* dispatcher, so the
    least-loaded view is global. A per-replica client object would keep its own
    ``_inflight`` counters, and since Ray Serve runs each replica as a separate
    actor/process, those views would diverge and unbalance dispatch across the
    shared workers under bursts.

    It holds ``ray.indexer.pool_size`` worker actors and dispatches each file to
    the least-loaded one (fewest in-flight files). ``submit`` returns the
    worker's Ray ``ObjectRef`` wrapped in a one-element list, so the caller keeps
    per-task cancellation (``ray.cancel``) and task-state tracking. The wrapper
    matters: a *bare* returned ``ObjectRef`` may be auto-dereferenced by Ray
    (blocking ``ray.get`` until the file finishes indexing), whereas a ref nested
    inside a container is returned unresolved — see Ray's nested-task semantics.

    This is an async Ray actor, so ``submit`` and the release callbacks run on a
    single event loop; ``_inflight`` is mutated from that one thread only and
    needs no lock.
    """

    def __init__(self, pool_size: int, max_tasks_per_worker: int, namespace: str = "openrag") -> None:
        if pool_size < 1:
            raise ValueError("IndexerPool requires pool_size >= 1")
        # The workers are themselves named + detached + get_if_exists, so they
        # are shared singletons too; only this dispatcher creates them.
        self._workers = [
            IndexerWorkerActor.options(  # type: ignore[attr-defined]
                name=_indexer_worker_actor_name(i),
                namespace=namespace,
                get_if_exists=True,
                lifetime="detached",
                max_concurrency=max_tasks_per_worker,
                max_restarts=_ACTOR_MAX_RESTARTS,
            ).remote(namespace)
            for i in range(pool_size)
        ]
        self._worker_names = [_indexer_worker_actor_name(i) for i in range(pool_size)]
        self._inflight = [0] * len(self._workers)
        self._accepting_tasks = True
        self._release_tasks: set[asyncio.Task[Any]] = set()
        self._claim_store: Any = None
        self._claim_store_lock = asyncio.Lock()
        # task id -> (partition, file_id, holder id) of each file fence held
        # by a task submitted here and not settled yet.
        self._held_fences: dict[str, tuple[str, str, str]] = {}
        self._fence_renewal: asyncio.Task[Any] | None = None
        self._namespace = namespace
        self._task_state_manager: Any = None

    async def size(self) -> int:
        return len(self._workers)

    async def protocol_version(self) -> str:
        """Return the remote contract generation implemented by this actor."""
        return _INDEXER_ACTOR_PROTOCOL_VERSION

    async def begin_drain(self) -> dict[str, Any]:
        """Reject new submissions while allowing accepted work to settle."""
        self._accepting_tasks = False
        return await self.status()

    async def abort_drain(self) -> dict[str, Any]:
        """Resume accepting submissions after an abandoned drain.

        When a retirement gives up (e.g. it times out waiting for accepted work
        to settle), the actors are kept alive but ``begin_drain`` has already
        stopped this pool from accepting work. Restore acceptance so the
        retained generation keeps serving instead of rejecting every submission.
        """
        self._accepting_tasks = True
        return await self.status()

    async def status(self) -> dict[str, Any]:
        """Expose the state a deployment controller needs before actor cleanup."""
        return {
            "protocol_version": _INDEXER_ACTOR_PROTOCOL_VERSION,
            "accepting_tasks": self._accepting_tasks,
            "inflight_jobs": sum(self._inflight),
            "worker_names": list(self._worker_names),
        }

    async def submit(self, **kwargs: Any) -> list[Any]:
        """Dispatch ``process_file`` to the least-loaded worker.

        Returns ``[worker_ref]`` (the worker's Ray ``ObjectRef`` in a
        one-element list — see the class docstring); in-flight bookkeeping is
        released when the task settles (success, failure, or cancellation).
        """
        task_id = str(kwargs.get("task_id") or "")
        if not task_id:
            raise ValueError("IndexerPool submission requires a task_id")
        metadata = kwargs.get("metadata") or {}
        content_sha256 = metadata.get("content_sha256")
        file_id = metadata.get("file_id")
        claim_token = metadata.get(CONTENT_CLAIM_TOKEN_METADATA_KEY)
        claim = None
        if content_sha256 and file_id and claim_token:
            claim = {
                "file_id": str(file_id),
                "partition": str(kwargs.get("partition") or ""),
                "content_sha256": str(content_sha256),
                "claim_token": str(claim_token),
            }
        fence_holder_id = kwargs.get("fence_holder_id")
        fence = None
        if fence_holder_id and file_id:
            fence = (str(kwargs.get("partition") or ""), str(file_id), str(fence_holder_id))
        if not self._accepting_tasks:
            await self._guard_prelaunch_rejection(task_id, claim, fence)
            raise RuntimeError("IndexerPool is draining and cannot accept new tasks")
        idx = min(range(len(self._workers)), key=self._inflight.__getitem__)
        # Reserve the slot before the await below, so a concurrent submit picks
        # another worker and a drain counts this task as in flight.
        self._inflight[idx] += 1
        try:
            # Before the submission, so a restart in between settles the task
            # rather than counting as its incarnation (see ``worker_registration``).
            # It is a synchronous GCS read: off the loop, so it can't stall
            # other submissions and release callbacks.
            registration = await asyncio.to_thread(worker_registration, self._workers[idx])
            ref = self._workers[idx].process_file.remote(**kwargs)
        except BaseException:
            # Submission failed before a ref exists (e.g. the GCS read failed,
            # unserializable args or a dead actor); roll back so load balancing
            # stays accurate.
            self._inflight[idx] -= 1
            await self._guard_prelaunch_rejection(task_id, claim, fence)
            raise
        if fence is not None:
            self._held_fences[task_id] = fence
            self._start_fence_renewal()
        task = asyncio.get_running_loop().create_task(self._release(idx, ref, claim=claim, task_id=task_id))
        # Keep a strong ref so the tracker isn't GC'd mid-flight (asyncio docs).
        self._release_tasks.add(task)
        task.add_done_callback(self._release_tasks.discard)
        try:
            registered = await self._register_worker_ref(task_id, {"ref": ref, **registration})
        except BaseException:
            await self._guard_rejected_worker(task_id, ref)
            raise
        if not registered:
            await self._guard_rejected_worker(task_id, ref)
            raise RuntimeError(f"Task {kwargs.get('task_id')} was cancelled before worker ref registration")
        return [ref]

    async def _guard_rejected_worker(self, task_id: str, ref: Any) -> None:
        settlement = asyncio.create_task(self._cancel_worker_and_wait(task_id, ref))
        self._release_tasks.add(settlement)
        settlement.add_done_callback(self._release_tasks.discard)
        await asyncio.shield(settlement)

    async def _guard_prelaunch_rejection(
        self,
        task_id: str,
        claim: dict[str, str] | None,
        fence: tuple[str, str, str] | None = None,
    ) -> None:
        cleanup = asyncio.create_task(self._finish_prelaunch_rejection(task_id, claim, fence))
        self._release_tasks.add(cleanup)
        cleanup.add_done_callback(self._release_tasks.discard)
        await asyncio.shield(cleanup)

    async def _finish_prelaunch_rejection(
        self,
        task_id: str,
        claim: dict[str, str] | None,
        fence: tuple[str, str, str] | None = None,
    ) -> None:
        try:
            await self._finish_rejected_submission(task_id)
        finally:
            await self._release_file_fence(fence)
            await self._release_content_claim(claim)

    async def _cancel_worker_and_wait(self, task_id: str, ref: Any) -> None:
        """Keep the submission fenced until a rejected worker has settled."""
        try:
            ray.cancel(ref, recursive=True)
        except Exception:
            # Cancellation is best-effort, but settlement is mandatory before
            # the caller can safely release the content claim.
            pass
        await asyncio.gather(ref, return_exceptions=True)
        await self._finish_rejected_submission(task_id)

    async def _finish_rejected_submission(self, task_id: str) -> None:
        task_state_manager = self._task_state_actor()
        method_names = getattr(task_state_manager, "_ray_actor_method_names", None)
        known_methods = set(method_names) if isinstance(method_names, (frozenset, list, set, tuple)) else None
        if known_methods is None or "finish_rejected_submission" in known_methods:
            method = getattr(task_state_manager, "finish_rejected_submission", None)
            remote = getattr(method, "remote", None)
            if remote is not None:
                await retry_idempotent_ray_actor_method(
                    lambda: remote(task_id),
                    task_description=f"finish_rejected_submission({task_id}) from indexer pool",
                )
                return

        # A TaskStateManager retained during a rolling deployment may predate
        # the submission finalizer. It still exposes the atomic failure guard,
        # which prevents rejected work from remaining QUEUED and consuming the
        # uploader's pending-task quota indefinitely.
        if known_methods is not None and "set_failed_if_not_cancelled" not in known_methods:
            return
        set_failed = getattr(task_state_manager, "set_failed_if_not_cancelled", None)
        remote = getattr(set_failed, "remote", None)
        if remote is not None:
            await retry_idempotent_ray_actor_method(
                lambda: submit_task_failure(
                    task_state_manager,
                    task_id,
                    _REJECTED_SUBMISSION_ERROR,
                    _REJECTED_SUBMISSION_ERROR,
                ),
                task_description=f"set_failed_if_not_cancelled({task_id}) from indexer pool",
            )

    async def _register_worker_ref(self, task_id: str, registration: dict[str, Any]) -> bool:
        task_state_manager = self._task_state_actor()
        registered = await retry_idempotent_ray_actor_method(
            lambda: task_state_manager.set_object_ref.remote(task_id, registration),
            task_description=f"set_object_ref({task_id}) from indexer pool",
        )
        return registered is not False

    def _task_state_actor(self) -> Any:
        if self._task_state_manager is None:
            self._task_state_manager = ray.get_actor("TaskStateManager", namespace=self._namespace)
        return self._task_state_manager

    async def _release(
        self,
        idx: int,
        ref: Any,
        *,
        claim: dict[str, str] | None = None,
        task_id: str | None = None,
    ) -> None:
        renewal_task = None
        if claim is not None:
            renewal_task = asyncio.create_task(self._keep_content_claim_alive(**claim))
        try:
            # return_exceptions=True so a failed/cancelled task still decrements.
            await asyncio.gather(ref, return_exceptions=True)
        finally:
            if renewal_task is not None:
                renewal_task.cancel()
                await asyncio.gather(renewal_task, return_exceptions=True)
            await self._release_file_fence(self._held_fences.pop(task_id, None) if task_id else None)
            if claim is not None:
                await self._release_content_claim(claim)
            self._inflight[idx] -= 1

    async def _release_content_claim(self, claim: dict[str, str] | None) -> None:
        if claim is None:
            return
        try:
            repo = await self._claim_document_repo()
            await repo.release_content_sha256_claim(**claim)
        except Exception as exc:  # noqa: BLE001 - stale claims expire automatically
            from core.utils.logging import get_logger

            get_logger().bind(file_id=claim["file_id"], partition=claim["partition"]).warning(
                "Failed to release settled content deduplication claim.",
                error=str(exc),
            )

    async def _release_file_fence(self, fence: tuple[str, str, str] | None) -> None:
        if fence is None:
            return
        partition, file_id, holder_id = fence
        try:
            store = await self._catalog_claim_store()
            await store.file_fence_repo.release(partition=partition, file_id=file_id, holder_id=holder_id)
        except Exception as exc:  # noqa: BLE001 - the lease expires on its own
            from core.utils.logging import get_logger

            get_logger().bind(file_id=file_id, partition=partition).warning(
                "Failed to release the settled task's file fence; it expires on its own.",
                error=str(exc),
            )

    def _start_fence_renewal(self) -> None:
        if self._fence_renewal is None or self._fence_renewal.done():
            # A round before any renewal can fail: the series is scraped at 0 first.
            start_file_fence_series()
            self._fence_renewal = asyncio.create_task(self._keep_file_fences_alive())

    async def _keep_file_fences_alive(self) -> None:
        """Renew every fence of an unsettled task, in one statement per round.

        Stops once no task holds a fence; the next fenced submission starts it
        again. A fence a delete took over is simply no longer renewed.
        """
        while self._held_fences:
            await asyncio.sleep(FILE_FENCE_RENEW_INTERVAL_SECONDS)
            fences = list(self._held_fences.values())
            if not fences:
                return
            try:
                store = await self._catalog_claim_store()
                await store.file_fence_repo.renew_all(fences, ttl_seconds=FILE_FENCE_TTL_SECONDS)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - renewal retries until the tasks settle
                record_file_fence_renewal_failure(holder_kind=FileFenceKind.INDEX.value)
                from core.utils.logging import get_logger

                get_logger().warning("Failed to renew file fences; retrying.", fences=len(fences), error=str(exc))

    async def _claim_document_repo(self) -> Any:
        return (await self._catalog_claim_store()).document_repo

    async def _catalog_claim_store(self) -> Any:
        if self._claim_store is None:
            async with self._claim_store_lock:
                if self._claim_store is None:
                    from core.config import load_config
                    from services.storage.postgres_store import PostgresStore

                    cfg = load_config()
                    store = PostgresStore(_catalog_rdb_config(cfg), run_migrations=False)
                    await store.initialize()
                    self._claim_store = store
        return self._claim_store

    async def _keep_content_claim_alive(
        self,
        *,
        file_id: str,
        partition: str,
        content_sha256: str,
        claim_token: str,
    ) -> None:
        while True:
            await asyncio.sleep(_CONTENT_CLAIM_RENEW_INTERVAL_SECONDS)
            try:
                repo = await self._claim_document_repo()
                renewed = await repo.renew_content_sha256_claim(
                    file_id=file_id,
                    partition=partition,
                    content_sha256=content_sha256,
                    claim_token=claim_token,
                )
                if not renewed:
                    return
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - lease renewal retries until the task settles
                from core.utils.logging import get_logger

                get_logger().bind(file_id=file_id, partition=partition).warning(
                    "Failed to renew content deduplication claim; retrying.",
                    error=str(exc),
                )


def build_indexer_pool(namespace: str = "openrag") -> Any:
    from core.config import load_config

    cfg = load_config()
    pool_size = cfg.ray.indexer.pool_size
    max_tasks_per_worker = cfg.ray.indexer.max_tasks_per_worker
    # One detached dispatcher actor shared by all API / Serve replicas via
    # get_if_exists. Its own max_concurrency only bounds concurrent submit()
    # calls (each returns promptly without awaiting the worker), so size it to
    # the whole fleet's capacity. The constructor args are honoured only on the
    # first creation; later get_if_exists calls reuse the existing dispatcher
    # and ignore them — which is correct, since every replica loads the same cfg.
    # The protocol-generation suffix prevents a rolling deployment from
    # reusing an older detached dispatcher or its workers. This matters even
    # when the public submit() signature is unchanged: claim ownership and
    # catalog routing are implemented inside those long-lived actor processes.
    return IndexerPool.options(  # type: ignore[attr-defined]
        name=_INDEXER_POOL_DISPATCHER_ACTOR_NAME,
        namespace=namespace,
        get_if_exists=True,
        lifetime="detached",
        max_concurrency=max(1, pool_size * max_tasks_per_worker),
        max_restarts=_ACTOR_MAX_RESTARTS,
    ).remote(
        pool_size=pool_size,
        max_tasks_per_worker=max_tasks_per_worker,
        namespace=namespace,
    )


def _required_llm_names(indexation_config: dict[str, Any] | None) -> list[str]:
    """LLM endpoint names this file will request, for the reload-on-miss check.

    Mirrors the pipeline's selection logic: contextualization and topic tagging
    each resolve their configured endpoint name (falling back to ``default``).
    """
    if indexation_config is None:
        return []
    names: list[str] = []
    if indexation_config.get("enable_contextualization"):
        names.append(indexation_config.get("contextualization_llm") or "default")
    if indexation_config.get("enable_topic_tagging", False):
        names.append(indexation_config.get("topic_tagging_llm") or "default")
    return names


def _required_model_endpoint_names(
    indexation_config: dict[str, Any] | None,
    embedder_name: str | None,
    *,
    include_selected_stt: bool = True,
) -> dict[str, list[str]]:
    selected_stt = _explicit_indexation_selection(indexation_config, "stt") if include_selected_stt else None
    required_stt = (
        ["default"] if selected_stt is None or selected_stt == "default" else sorted(["default", selected_stt])
    )
    names: dict[str, list[str]] = {
        "embedder": [],
        "llm": _required_llm_names(indexation_config),
        "vlm": [],
        # Audio parsing resolves the preset's selected STT endpoint at request
        # time and fails the file if that selection is gone. Both names are
        # required so a worker with only file parsing still hydrates the
        # endpoint registry before resolving the selection.
        "stt": required_stt,
    }
    if embedder_name:
        names["embedder"].append(embedder_name)
    if indexation_config is not None and indexation_config.get("vlm"):
        names["vlm"].append(str(indexation_config["vlm"]))
    return names


def _normalise_required_model_names(required: dict[str, list[str]] | list[str]) -> dict[str, list[str]]:
    if isinstance(required, list):
        return {"llm": required}
    return required


def _required_model_names_key(required: dict[str, list[str]] | list[str]) -> tuple[tuple[str, tuple[str, ...]], ...]:
    normalised = _normalise_required_model_names(required)
    return tuple((model_type, tuple(sorted(set(names)))) for model_type, names in sorted(normalised.items()) if names)


def _default_fallbacks(cfg: Any) -> dict[str, bool]:
    """Per model type, whether the global config can serve the ``default`` endpoint."""
    transcriber_cfg = getattr(getattr(cfg, "loader", None), "transcriber", None)
    return {
        # Never the embedder: the global config has no vector field to index
        # into, so a missing default embedder reloads the registry instead.
        "embedder": False,
        "llm": _global_llm_endpoint_config(cfg) is not None,
        "vlm": _global_vlm_endpoint_config(cfg) is not None,
        "stt": bool(getattr(transcriber_cfg, "base_url", "") and getattr(transcriber_cfg, "model_name", "")),
    }


def _has_default_fallback(pool: Any, model_type: str) -> bool:
    fallbacks = getattr(pool, "_has_default_fallbacks", None)
    if fallbacks is not None:
        return bool(fallbacks.get(model_type, False))
    if model_type == "llm":
        return bool(getattr(pool, "_has_default_fallback", False))
    return False


def _registry_reload_decision(
    *,
    loaded_at: float | None,
    last_miss_at: float | None,
    last_miss_key: tuple[tuple[str, tuple[str, ...]], ...] | None = None,
    missing_key: tuple[tuple[str, tuple[str, ...]], ...] | None = None,
    now: float,
    ttl: float,
    missing: bool,
) -> str | None:
    """Decide whether (and why) to reload the model-endpoint registry.

    Returns ``"initial"`` / ``"ttl"`` / ``"miss"``, or ``None`` for the hit path
    (no reload). The ``miss`` branch is rate-limited to once per ``ttl`` so an
    unresolvable name cannot trigger a reload on every file.

    ``miss`` is checked before ``ttl``: a missing required endpoint must trigger
    a *blocking* reload so the current file can resolve it, even when the
    registry is also stale (otherwise the stale-registry ``ttl`` path would
    schedule a background refresh and the file would skip the LLM stage).
    """
    if loaded_at is None:
        return "initial"
    if missing and (last_miss_at is None or last_miss_key != missing_key or now - last_miss_at >= ttl):
        return "miss"
    if now - loaded_at >= ttl:
        return "ttl"
    return None


def _build_chunker(cfg: Any, embedder_window: int | None = None) -> Any:
    from core.chunking.factory import create_chunker

    chunker = create_chunker(cfg, embedder_window)
    if not callable(getattr(chunker, "chunk", None)):
        raise TypeError("Configured chunker does not expose a chunk(document, partition) method")
    return chunker


def _build_chunker_from_config(chunker_config: Any, embedder_window: int | None = None) -> Any:
    return _build_chunker(SimpleNamespace(chunker=chunker_config), embedder_window)


def _build_embedder_window_resolver(cfg: Settings) -> Any:
    """Context window of the embedder a partition indexes with, in tokens.

    The chunker derives its hard safety bound from this (see
    ``core.chunking.factory.resolve_hard_max_tokens``): content past the window
    is silently truncated before it is ever embedded, and a partition may point
    at an embedder whose window differs from the deployment default. Resolution
    mirrors ``_build_embedder_factory``: the endpoint's ``extra`` wins, then the
    global ``embedder.max_model_len``.
    """
    models = getattr(cfg, "models", None)
    named_embedders = models.embedder if models is not None else {}
    fallback_cfg = _global_embedder_endpoint_config(cfg)
    global_default = getattr(getattr(cfg, "embedder", None), "max_model_len", None)

    def resolve(name: str = "default") -> int | None:
        model_cfg = named_embedders.get(name)
        if model_cfg is None and name == "default":
            model_cfg = fallback_cfg
        if model_cfg is not None:
            window = model_cfg.extra.get("max_model_len")
            if window:
                return int(window)
        return int(global_default) if global_default else None

    return resolve


def _build_vector_field_resolver(cfg: Settings) -> Any:
    """The dense field an embedder endpoint writes its vectors into.

    Only a registered endpoint has one, so unlike the other resolvers there is
    no fallback to the global embedder config: an embedder missing from the
    registry raises :class:`ConfigError`. ``None`` for a registered endpoint
    without a field, which the store refuses to write.
    """
    models = getattr(cfg, "models", None)
    named_embedders = models.embedder if models is not None else {}

    def resolve(name: str = DEFAULT_ENDPOINT_ALIAS) -> str | None:
        model_cfg = named_embedders.get(name)
        if model_cfg is not None:
            return model_cfg.vector_field
        if name == DEFAULT_ENDPOINT_ALIAS:
            raise ConfigError(
                "No embedder endpoint is marked as the default, so a partition on the default "
                "embedder has no vector field to index into. Mark one embedder endpoint as the default."
            )
        raise ConfigError(f"Embedder '{name}' is not registered, so it has no vector field to index into.")

    return resolve


def _build_parser_factory(parser: Any) -> Any:
    """Factory honoring a preset's ``parsing_strategy`` for PDFs.

    Without this, the pipeline falls back to the single global-config dispatcher
    and every PDF uses the global default loader — silently ignoring a preset's
    pymupdf/docling choice. Each per-strategy wrapper reuses ``parser``'s shared
    backend cache, so selecting a strategy never builds a duplicate
    marker/docling Ray pool.
    """
    cache: dict[str, Any] = {}

    def factory(strategy: str = "marker") -> Any:
        wrapper = cache.get(strategy)
        if wrapper is None:
            wrapper = parser.for_pdf_strategy(strategy)
            cache[strategy] = wrapper
        return wrapper

    return factory


def _build_pipeline_timeouts(cfg: Settings) -> Any:
    """Per-stage timeouts for the indexing pipeline.

    Bounds the parse stage at ``loader.parse_timeout`` so a wedged parse (notably
    pymupdf, which has no internal timeout) fails that file instead of stalling
    indexing. Other stages stay unbounded here (their backends self-limit). See #571.
    """
    from services.workers.pipeline_builder import PipelineTimeouts

    return PipelineTimeouts(parse=cfg.loader.parse_timeout)


def _build_embedder_factory(cfg: Settings) -> Any:
    from core.embeddings import embedder_registry

    models = getattr(cfg, "models", None)
    named_embedders = models.embedder if models is not None else {}
    fallback_cfg = _global_embedder_endpoint_config(cfg)

    cache: dict[str, tuple[str, Any]] = {}
    lock = threading.Lock()

    def factory(name: str = "default") -> Any:
        model_cfg = named_embedders.get(name)
        if model_cfg is None:
            if name == "default" and fallback_cfg is not None:
                model_cfg = fallback_cfg
            else:
                raise KeyError(f"Unknown embedder '{name}'. Available: {list(named_embedders)}")
        identity = _endpoint_identity(model_cfg)
        entry = cache.get(name)
        if entry is not None and entry[0] == identity:
            return entry[1]
        with lock:
            entry = cache.get(name)
            if entry is not None and entry[0] == identity:
                return entry[1]
            impl_kwargs = {key: value for key, value in model_cfg.extra.items() if key not in CONTROL_EXTRA_KEYS}
            impl = model_cfg.extra.get("implementation", "vllm")
            # Backfill max_model_len/embed_concurrency from static settings when the
            # endpoint's `extra` omits them — otherwise truncate_prompt_tokens is off
            # and pooling models hang/400 on boundary inputs (vllm#29496). Explicit
            # `extra` wins. Mirrors the API container's _embedder_extra_kwargs.
            embed_defaults = getattr(cfg, "embedder", None)
            for default_key in ("max_model_len", "embed_concurrency"):
                default = getattr(embed_defaults, default_key, None)
                if default is not None:
                    impl_kwargs.setdefault(default_key, default)
            instance = set_provider_name(
                embedder_registry.create(
                    impl,
                    endpoint=model_cfg.endpoint,
                    model_name=model_cfg.model_name,
                    batch_size=model_cfg.batch_size,
                    timeout=model_cfg.timeout,
                    **impl_kwargs,
                ),
                name,
            )
            # From the config this client was built with, not the registry at
            # catalog-write time: a background reload can land mid-file.
            instance.vector_fingerprint = embedder_fingerprint(
                model_cfg.endpoint, model_cfg.model_name, model_cfg.extra
            )
            cache[name] = (identity, instance)
            return instance

    return factory


def _build_vlm_factory(cfg: Settings) -> Any:
    import services.inference.vllm_client  # noqa: F401
    from core.vlm import vlm_registry

    models = getattr(cfg, "models", None)
    named_vlms = models.vlm if models is not None else {}
    fallback_cfg = _global_vlm_endpoint_config(cfg)

    cache: dict[str, tuple[str, Any]] = {}
    lock = threading.Lock()

    def factory(name: str = "default") -> Any:
        model_cfg = named_vlms.get(name)
        if model_cfg is None:
            if name == "default" and fallback_cfg is not None:
                model_cfg = fallback_cfg
            else:
                raise KeyError(f"Unknown vlm '{name}'. Available: {list(named_vlms)}")
        identity = _endpoint_identity(model_cfg)
        entry = cache.get(name)
        if entry is not None and entry[0] == identity:
            return entry[1]
        with lock:
            entry = cache.get(name)
            if entry is not None and entry[0] == identity:
                return entry[1]
            impl_kwargs = {key: value for key, value in model_cfg.extra.items() if key not in CONTROL_EXTRA_KEYS}
            impl = model_cfg.extra.get("implementation", "vllm")
            instance = set_provider_name(
                vlm_registry.create(
                    impl,
                    endpoint=model_cfg.endpoint,
                    model_name=model_cfg.model_name,
                    timeout=model_cfg.timeout,
                    **impl_kwargs,
                ),
                name,
            )
            cache[name] = (identity, instance)
            return instance

    return factory


def _build_contextualizer_factory(cfg: Settings) -> Any:
    """Build a cached factory yielding ``ChunkContextualizer`` instances.

    Each requested LLM name is resolved at call time against the named-endpoint
    registry (``cfg.models.llm``), falling back to the global ``cfg.llm`` block
    for the ``default`` name. The registry is hydrated from the DB lazily by the
    indexer actor *after* this factory is built, so we hold a live reference to
    ``cfg.models.llm`` rather than a snapshot. A name with no entry and no
    fallback raises ``KeyError`` — the pipeline catches it and skips the stage.
    One client is cached per name and rebuilt when that endpoint's full config
    (URL, model, or any ``extra`` such as the api_key) changes, so an edit yields
    a fresh client after the registry reloads. The superseded client is dropped
    from the cache but not explicitly closed — acceptable since endpoint edits
    are rare and the actor reclaims it on exit. Every contextualizer shares the
    cluster-wide ``llmSemaphore`` so contextualization LLM calls obey the same
    global concurrency limit as query-time calls.
    """
    import services.inference.ollama_client  # noqa: F401
    import services.inference.vllm_client  # noqa: F401
    from core.indexing.contextualize import ChunkContextualizer
    from core.llm import llm_registry
    from core.prompts import load_template_by_key
    from services.inference.runtime import inference_semaphore

    models = getattr(cfg, "models", None)
    named_llms = models.llm if models is not None else {}
    fallback_cfg = _global_llm_endpoint_config(cfg)

    # name -> (endpoint-identity, instance). Bounded to one entry per name; a
    # changed identity replaces (not accumulates) the cached client.
    cache: dict[str, tuple[str, ChunkContextualizer]] = {}
    # Prompt + semaphore are built lazily on first successful resolve so a pool
    # with no resolvable LLM does no startup work (and an unknown name raises
    # before touching them).
    shared: dict[str, Any] = {}
    lock = threading.Lock()

    def factory(name: str = "default") -> ChunkContextualizer:
        model_cfg = named_llms.get(name)
        if model_cfg is None:
            if name == "default" and fallback_cfg is not None:
                model_cfg = fallback_cfg
            else:
                raise KeyError(f"Unknown llm '{name}'. Available: {list(named_llms)}")
        identity = _endpoint_identity(model_cfg)
        entry = cache.get(name)
        if entry is not None and entry[0] == identity:
            return entry[1]
        with lock:
            entry = cache.get(name)
            if entry is not None and entry[0] == identity:
                return entry[1]
            if "system_prompt" not in shared:
                # Build both before publishing to `shared` so a failure can't
                # leave it half-initialised (which would later raise a stray
                # KeyError on the missing key, misread as an unresolvable LLM).
                system_prompt = load_template_by_key(cfg.paths.prompts_dir, cfg.prompts, "chunk_contextualizer")
                # Built from ``cfg``: runtime.get_llm_semaphore() would read the
                # global config instead of the one this factory was given.
                llm_semaphore = inference_semaphore("llmSemaphore", cfg.semaphore.llm_semaphore)
                shared["system_prompt"] = system_prompt
                shared["llm_semaphore"] = llm_semaphore
            impl_kwargs = {key: value for key, value in model_cfg.extra.items() if key not in CONTROL_EXTRA_KEYS}
            impl = model_cfg.extra.get("implementation", "vllm")
            llm = set_provider_name(
                llm_registry.create(
                    impl,
                    endpoint=model_cfg.endpoint,
                    model_name=model_cfg.model_name,
                    timeout=model_cfg.timeout,
                    **impl_kwargs,
                ),
                name,
            )
            contextualizer = ChunkContextualizer(
                llm,
                shared["system_prompt"],
                timeout_seconds=cfg.chunker.contextualization_timeout,
                batch_size=cfg.chunker.max_concurrent_contextualization,
                llm_semaphore=shared["llm_semaphore"],
            )
            cache[name] = (identity, contextualizer)
            return contextualizer

    return factory


def _build_topic_tagger_factory(cfg: Settings) -> Any:
    """Build a cached factory yielding ``TopicTagger`` instances.

    Mirrors :func:`_build_contextualizer_factory`: a live reference to the
    DB-hydrated ``cfg.models.llm`` registry, global fallback for ``default``,
    a ``KeyError`` on an unresolvable name (skipped by the pipeline), a
    one-entry-per-name client cache replaced on endpoint change, and a lazily
    loaded prompt. Every tagger shares the cluster-wide ``llmSemaphore``, like
    the contextualizers, so topic tagging counts against the same LLM limit.
    """
    import services.inference.ollama_client  # noqa: F401
    import services.inference.vllm_client  # noqa: F401
    from core.indexing.topic_tags import TopicTagger
    from core.llm import llm_registry
    from core.prompts import load_template_by_key
    from services.inference.runtime import inference_semaphore

    models = getattr(cfg, "models", None)
    named_llms = models.llm if models is not None else {}
    fallback_cfg = _global_llm_endpoint_config(cfg)

    cache: dict[str, tuple[str, TopicTagger]] = {}
    shared: dict[str, Any] = {}
    lock = threading.Lock()

    def factory(name: str = "default") -> TopicTagger:
        model_cfg = named_llms.get(name)
        if model_cfg is None:
            if name == "default" and fallback_cfg is not None:
                model_cfg = fallback_cfg
            else:
                raise KeyError(f"Unknown llm '{name}'. Available: {list(named_llms)}")
        identity = _endpoint_identity(model_cfg)
        entry = cache.get(name)
        if entry is not None and entry[0] == identity:
            return entry[1]
        with lock:
            entry = cache.get(name)
            if entry is not None and entry[0] == identity:
                return entry[1]
            if "system_prompt" not in shared:
                # Both built before publishing to `shared`, as in
                # _build_contextualizer_factory.
                system_prompt = load_template_by_key(cfg.paths.prompts_dir, cfg.prompts, "topic_tagger")
                llm_semaphore = inference_semaphore("llmSemaphore", cfg.semaphore.llm_semaphore)
                shared["system_prompt"] = system_prompt
                shared["llm_semaphore"] = llm_semaphore
            impl_kwargs = {key: value for key, value in model_cfg.extra.items() if key not in CONTROL_EXTRA_KEYS}
            impl = model_cfg.extra.get("implementation", "vllm")
            llm = set_provider_name(
                llm_registry.create(
                    impl,
                    endpoint=model_cfg.endpoint,
                    model_name=model_cfg.model_name,
                    timeout=model_cfg.timeout,
                    **impl_kwargs,
                ),
                name,
            )
            tagger = TopicTagger(
                llm,
                shared["system_prompt"],
                timeout_seconds=model_cfg.timeout,
                llm_semaphore=shared["llm_semaphore"],
            )
            cache[name] = (identity, tagger)
            return tagger

    return factory


def _endpoint_identity(model_cfg: Any) -> str:
    """Stable identity of a resolved endpoint config for client-cache keying.

    Covers the full config — endpoint, model **and** every ``extra`` key
    (``api_key``, ``temperature``, ...) — so any edit (including an api-key
    rotation that keeps the same URL/model) yields a new identity and rebuilds
    the cached client on the next reload, matching the API process's
    invalidate-on-any-change behaviour.
    """
    import hashlib
    import json

    payload = json.dumps(model_cfg.model_dump(mode="json"), sort_keys=True, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _global_llm_endpoint_config(cfg: Any) -> Any | None:
    """Adapt the legacy/global ``cfg.llm`` block into a ``ModelEndpointConfig``.

    Returns ``None`` when the global LLM endpoint or model is unset, signalling
    that no ``default`` contextualizer can be built from the global config.
    """
    from core.config.model_endpoints import ModelEndpointConfig

    llm_cfg = getattr(cfg, "llm", None)
    endpoint = getattr(llm_cfg, "base_url", "")
    model_name = getattr(llm_cfg, "model", "")
    if not endpoint or not model_name:
        return None
    extra = {
        "implementation": "vllm",
        "api_key": getattr(llm_cfg, "api_key", ""),
        "temperature": getattr(llm_cfg, "temperature", 0.1),
        "max_retries": getattr(llm_cfg, "max_retries", 2),
        "logprobs": getattr(llm_cfg, "logprobs", False),
    }
    enable_thinking = getattr(llm_cfg, "enable_thinking", None)
    if enable_thinking is not None:
        extra["enable_thinking"] = enable_thinking
    return ModelEndpointConfig(
        endpoint=endpoint,
        model_name=model_name,
        timeout=getattr(llm_cfg, "timeout", 60),
        extra=extra,
    )


def _global_embedder_endpoint_config(cfg: Any) -> Any | None:
    from core.config.model_endpoints import ModelEndpointConfig

    embed_cfg = getattr(cfg, "embedder", None)
    endpoint = getattr(embed_cfg, "base_url", "")
    model_name = getattr(embed_cfg, "model_name", "")
    if not endpoint or not model_name:
        return None
    return ModelEndpointConfig(
        endpoint=endpoint,
        model_name=model_name,
        batch_size=getattr(embed_cfg, "batch_size", 32),
        timeout=getattr(embed_cfg, "timeout", 120),
        extra={
            "implementation": getattr(embed_cfg, "provider", "vllm"),
            "api_key": getattr(embed_cfg, "api_key", ""),
            "max_model_len": getattr(embed_cfg, "max_model_len", None),
            "embed_concurrency": getattr(embed_cfg, "embed_concurrency", 4),
        },
    )


def _global_vlm_endpoint_config(cfg: Any) -> Any | None:
    from core.config.model_endpoints import ModelEndpointConfig

    vlm_cfg = getattr(cfg, "vlm", None)
    endpoint = getattr(vlm_cfg, "base_url", "")
    model_name = getattr(vlm_cfg, "model", "")
    if not endpoint or not model_name:
        return None
    extra = {
        "implementation": "vllm",
        "api_key": getattr(vlm_cfg, "api_key", ""),
        "temperature": getattr(vlm_cfg, "temperature", 0.1),
        "max_retries": getattr(vlm_cfg, "max_retries", 2),
        "logprobs": getattr(vlm_cfg, "logprobs", False),
    }
    enable_thinking = getattr(vlm_cfg, "enable_thinking", None)
    if enable_thinking is not None:
        extra["enable_thinking"] = enable_thinking
    return ModelEndpointConfig(
        endpoint=endpoint,
        model_name=model_name,
        timeout=getattr(vlm_cfg, "timeout", 60),
        extra=extra,
    )


__all__ = ["IndexerPool", "IndexerWorkerActor", "build_indexer_pool"]


def _ingest_flag_default(flag: str) -> bool:
    """The IndexationPipelineConfig default for an enrichment flag.

    Read from the model so the two cannot drift: the defaults differ per stage
    (captioning is on, contextualization and topic tagging are off).
    """
    from core.config.indexation_pipeline import IndexationPipelineConfig

    field = IndexationPipelineConfig.model_fields.get(flag)
    return bool(field.default) if field is not None else False
