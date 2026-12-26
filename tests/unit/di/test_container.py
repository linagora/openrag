"""Phase 7E — ServiceContainer storage wiring."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from core.config.auth import AuthConfig, SeedUserConfig
from core.config.infrastructure import RDBConfig, VectorDBConfig
from core.config.model_endpoints import ModelEndpointConfig, ModelEndpointRow, ModelsConfig
from core.config.root import Settings
from core.embeddings import embedder_registry
from core.llm import llm_registry
from core.ports.audit_log_repo import AuditLogRepository
from core.ports.catalog_store import CatalogStore
from core.ports.chunk_repo import ChunkRepository
from core.ports.conversation_repo import ConversationRepository
from core.ports.document_repo import DocumentRepository
from core.ports.entity_repo import EntityRepository
from core.ports.idempotency_repo import IdempotencyRepository
from core.ports.job_repo import JobRepository
from core.ports.model_endpoint_repo import ModelEndpointRepository
from core.ports.oidc_session_repo import OIDCSessionRepository
from core.ports.partition_repo import PartitionRepository
from core.ports.preset_repo import PresetRepository
from core.ports.prompt_repo import PromptRepository
from core.ports.topic_tag_repo import TopicTagRepository
from core.ports.user_repo import UserRepository
from core.ports.workspace_repo import WorkspaceRepository
from core.rerankers import reranker_registry
from core.vlm import vlm_registry
from di.container import ServiceContainer
from di.object_stores import create_upload_store
from di.repositories import create_catalog_store
from di.vector_stores import create_vector_store
from fastapi import HTTPException
from loguru import logger


def _settings(database: str | None = None, collection: str = "vdb_test") -> Settings:
    """Build minimal settings for container wiring tests."""
    return Settings(
        rdb=RDBConfig(password="x", database=database),
        vectordb=VectorDBConfig(collection_name=collection),
    )


async def _async_call(calls: list, value: object) -> None:
    """Record an async lifecycle method call."""
    calls.append(value)


class _NamedClient:
    """Inference client double built by named component factories."""

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.closed = False

    async def aclose(self):
        """Record shutdown cleanup."""
        self.closed = True


def _settings_with_named_models() -> Settings:
    """Build settings with one endpoint per model kind."""
    return Settings(
        rdb=RDBConfig(password="x"),
        vectordb=VectorDBConfig(collection_name="vdb_test"),
        models=ModelsConfig(
            embedder={
                "embed-a": ModelEndpointConfig(
                    endpoint="http://embedder:8000/v1",
                    model_name="embed-model",
                    batch_size=16,
                    timeout=12.5,
                    extra={"implementation": "phase14i-test", "api_key": "embed-key", "dimension": 384},
                )
            },
            reranker={
                "rank-a": ModelEndpointConfig(
                    endpoint="http://reranker:8000",
                    model_name="rank-model",
                    timeout=3.5,
                    extra={"implementation": "phase14i-test", "api_key": "rank-key"},
                )
            },
            llm={
                "chat-a": ModelEndpointConfig(
                    endpoint="http://llm:8000/v1",
                    model_name="chat-model",
                    timeout=42.0,
                    extra={"implementation": "phase14i-test", "temperature": 0.2},
                )
            },
            vlm={
                "vision-a": ModelEndpointConfig(
                    endpoint="http://vlm:8000/v1",
                    model_name="vision-model",
                    timeout=7.0,
                    extra={"implementation": "phase14i-test", "max_tokens": 256},
                )
            },
        ),
    )


@pytest.fixture(autouse=True)
def _stub_milvus_clients(monkeypatch):
    """Replace the pymilvus gRPC clients with mocks for the whole module.

    ``ServiceContainer(settings)`` eagerly builds a :class:`MilvusVectorStore`
    in its constructor; the real pymilvus client tries to open a channel
    immediately and hangs if Milvus is unreachable. These tests only need
    to verify the *wiring*, so we stub the clients out. Real Milvus
    coverage lives in ``tests/integration/test_milvus_store_integration.py``.
    """
    from unittest.mock import MagicMock

    import services.storage.milvus_store as ms

    monkeypatch.setattr(ms, "MilvusClient", MagicMock())
    monkeypatch.setattr(ms, "AsyncMilvusClient", MagicMock())


class TestLegacyContainerStillWorks:
    """The pre-Phase-7E callers do ``ServiceContainer()`` with no settings."""

    def test_constructs_without_settings(self):
        """Keep the legacy no-argument container constructor available."""
        ServiceContainer()  # must not raise

    def test_catalog_store_raises_when_unconfigured(self):
        """Reject catalog store access when settings were not provided."""
        c = ServiceContainer()
        with pytest.raises(RuntimeError, match="without a Settings instance"):
            _ = c.catalog_store

    def test_vector_store_raises_when_unconfigured(self):
        """Reject vector store access when settings were not provided."""
        c = ServiceContainer()
        with pytest.raises(RuntimeError, match="without a Settings instance"):
            _ = c.vector_store

    def test_upload_store_raises_when_unconfigured(self):
        """Reject upload store access when settings were not provided."""
        c = ServiceContainer()
        with pytest.raises(RuntimeError, match="without a Settings instance"):
            _ = c.upload_store

    @pytest.mark.parametrize(
        "name",
        [
            "document_repo",
            "user_repo",
            "partition_repo",
            "oidc_session_repo",
            "workspace_repo",
            "job_repo",
            "chunk_repo",
            "prompt_repo",
            "conversation_repo",
            "audit_log_repo",
            "idempotency_repo",
            "entity_repo",
            "topic_tag_repo",
            "model_endpoint_repo",
            "preset_repo",
        ],
    )
    def test_repo_properties_raise_when_unconfigured(self, name):
        """Reject repository shortcuts when settings were not provided."""
        c = ServiceContainer()
        with pytest.raises(RuntimeError, match="without a Settings instance"):
            getattr(c, name)


class TestCatalogStoreWiring:
    """Verify relational store wiring exposed by the service container."""

    def test_catalog_store_satisfies_port(self):
        """Expose the catalog store through the expected core port."""
        c = ServiceContainer(_settings())
        assert isinstance(c.catalog_store, CatalogStore)

    def test_database_name_derived_from_collection(self):
        """Derive the relational database name from the vector collection."""
        c = ServiceContainer(_settings(database=None, collection="my_collection"))
        assert c.catalog_store._conn._conn_kwargs["database"] == "partitions_for_collection_my_collection"

    def test_explicit_database_overrides_fallback(self):
        """Prefer an explicit relational database over the derived fallback."""
        c = ServiceContainer(_settings(database="custom_db", collection="my_collection"))
        assert c.catalog_store._conn._conn_kwargs["database"] == "custom_db"

    @pytest.mark.parametrize(
        ("name", "port"),
        [
            ("document_repo", DocumentRepository),
            ("user_repo", UserRepository),
            ("partition_repo", PartitionRepository),
            ("oidc_session_repo", OIDCSessionRepository),
            ("workspace_repo", WorkspaceRepository),
            ("job_repo", JobRepository),
            ("chunk_repo", ChunkRepository),
            ("prompt_repo", PromptRepository),
            ("conversation_repo", ConversationRepository),
            ("audit_log_repo", AuditLogRepository),
            ("idempotency_repo", IdempotencyRepository),
            ("entity_repo", EntityRepository),
            ("topic_tag_repo", TopicTagRepository),
            ("model_endpoint_repo", ModelEndpointRepository),
            ("preset_repo", PresetRepository),
        ],
    )
    def test_repo_property_returns_port_typed_instance(self, name, port):
        """Expose each repository shortcut as the matching core port."""
        c = ServiceContainer(_settings())
        repo = getattr(c, name)
        assert isinstance(repo, port)
        # Container shortcuts must be the same object exposed by the store —
        # otherwise orchestrator injection drifts from store state.
        assert repo is getattr(c.catalog_store, name)

    @pytest.mark.asyncio
    async def test_initialize_seeds_admin_token(self, monkeypatch):
        """Seed the configured admin token during container initialization."""
        calls = []

        async def ensure_admin_user(token):
            """Record admin token seeding calls."""
            calls.append(token)

        class FakeCatalogStore:
            """Small catalog-store stand-in for initialization sequencing."""

            user_repo = SimpleNamespace(ensure_admin_user=ensure_admin_user)

            async def initialize(self):
                """Record catalog initialization calls."""
                calls.append("initialize")

        monkeypatch.setenv("AUTH_TOKEN", "admin-token")
        c = ServiceContainer(_settings())
        c._catalog_store = FakeCatalogStore()
        c._model_endpoint_service = SimpleNamespace(
            seed_defaults=lambda: _async_call(calls, "endpoint.seed"),
            load_all=lambda: _async_call(calls, "endpoint.load"),
        )
        c._preset_service = SimpleNamespace(
            seed_defaults=lambda: _async_call(calls, "preset.seed"),
            load_all=lambda: _async_call(calls, "preset.load"),
        )
        c._prompt_service = SimpleNamespace(
            seed_defaults=lambda: _async_call(calls, "prompt.seed"),
        )
        c._partition_service = SimpleNamespace(
            seed_default_partition=lambda: _async_call(calls, "partition.seed"),
            load_partitions=lambda: _async_call(calls, "partition.load"),
        )
        c._embedder_swap_service = SimpleNamespace(
            watch=lambda: _async_call(calls, "swaps.watch"),
        )

        await c.initialize()

        assert calls == [
            "initialize",
            "admin-token",
            "endpoint.seed",
            "endpoint.load",
            "preset.seed",
            "preset.load",
            "prompt.seed",
            "partition.seed",
            "partition.load",
            "swaps.watch",
        ]

    @staticmethod
    def _seeding_container(
        calls: list,
        seed_users: list,
        seed_error: Exception | None = None,
        *,
        file_fences: str = "ray",
        indexing_backend: str = "ray",
    ) -> ServiceContainer:
        """A container whose startup steps only record their order."""

        async def ensure_admin_user(token):
            calls.append("admin")

        async def ensure_seed_users(configured):
            calls.append(("seed_users", [s.external_user_id for s in configured]))
            if seed_error is not None:
                raise seed_error

        async def claim_superseded_uploads(*, limit, source_prefix):
            calls.append(("claim_superseded_uploads", source_prefix))
            return []

        class FakeCatalogStore:
            job_repo = SimpleNamespace(claim_superseded_uploads=claim_superseded_uploads)
            user_repo = SimpleNamespace(ensure_admin_user=ensure_admin_user, ensure_seed_users=ensure_seed_users)

            async def initialize(self):
                calls.append("initialize")

        settings = _settings()
        settings = settings.model_copy(
            update={
                "auth": AuthConfig(seed_users=seed_users),
                "loader": settings.loader.model_copy(
                    update={"file_fences": file_fences, "indexing_backend": indexing_backend}
                ),
            }
        )
        c = ServiceContainer(settings)
        c._catalog_store = FakeCatalogStore()
        c._model_endpoint_service = SimpleNamespace(
            seed_defaults=lambda: _async_call(calls, "endpoint.seed"),
            load_all=lambda: _async_call(calls, "endpoint.load"),
        )
        c._preset_service = SimpleNamespace(
            seed_defaults=lambda: _async_call(calls, "preset.seed"),
            load_all=lambda: _async_call(calls, "preset.load"),
        )
        c._prompt_service = SimpleNamespace(seed_defaults=lambda: _async_call(calls, "prompt.seed"))
        c._partition_service = SimpleNamespace(
            seed_default_partition=lambda: _async_call(calls, "partition.seed"),
            load_partitions=lambda: _async_call(calls, "partition.load"),
        )
        c._embedder_swap_service = SimpleNamespace(watch=lambda: _async_call(calls, "swaps.watch"))
        return c

    @pytest.mark.asyncio
    @pytest.mark.parametrize("file_fences", ["ray", "postgres"])
    async def test_superseded_upload_sweep_runs_only_with_postgres_fences(self, file_fences):
        """The sweep deletes originals, so it follows D11: on only with FILE_FENCES=postgres."""
        calls: list = []
        c = self._seeding_container(calls, [], file_fences=file_fences)

        await c.initialize(seed_users=True)
        task = c._superseded_upload_cleanup
        try:
            if file_fences == "ray":
                assert task is None
            else:
                assert task is not None
                for _ in range(100):
                    if any(isinstance(call, tuple) and call[0] == "claim_superseded_uploads" for call in calls):
                        break
                    await asyncio.sleep(0)
                data_dir = Path(c._settings.paths.data_dir).resolve()
                assert ("claim_superseded_uploads", f"{data_dir}/") in calls
        finally:
            if task is not None:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("file_fences", ["ray", "postgres"])
    async def test_superseded_upload_sweep_runs_only_in_the_api_process(self, file_fences):
        """Ray workers build a container too (seed_users=False): only the API process sweeps."""
        calls: list = []
        c = self._seeding_container(calls, [], file_fences=file_fences)

        await c.initialize(seed_users=False)

        assert c._superseded_upload_cleanup is None

    @pytest.mark.asyncio
    async def test_a_second_initialize_keeps_the_running_sweep(self):
        calls: list = []
        c = self._seeding_container(calls, [], file_fences="postgres")
        await c.initialize(seed_users=True)
        first = c._superseded_upload_cleanup
        assert first is not None
        try:
            await c.initialize(seed_users=True)

            assert c._superseded_upload_cleanup is first
            assert [task for task in asyncio.all_tasks() if task.get_name() == "superseded-upload-cleanup"] == [first]
        finally:
            for task in [first, c._superseded_upload_cleanup]:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    @pytest.mark.asyncio
    async def test_shutdown_waits_for_the_unserved_jobs_callbacks_before_the_pool_closes(self):
        """They run after ``POST /queue/fail-unserved`` answered, and read and clear their token in Postgres."""
        from di.container import ServiceContainer

        order: list[str] = []

        class _JobService:
            async def drain(self):
                await asyncio.sleep(0)
                order.append("callbacks")

        class _Store:
            async def shutdown(self):
                order.append("pool")

        c = ServiceContainer()
        c._job_service = _JobService()
        c._catalog_store = _Store()

        await c.shutdown()

        assert order == ["callbacks", "pool"]

    @pytest.mark.asyncio
    async def test_shutdown_cancels_the_superseded_upload_sweep(self):
        """The sweep loops for good: shutdown cancels it before closing the pool under it."""
        calls: list = []
        c = self._seeding_container(calls, [], file_fences="postgres")

        await c.initialize(seed_users=True)
        task = c._superseded_upload_cleanup
        assert task is not None
        # Nothing else to close: the sweep is what this test watches.
        c._embedder_swap_service = None
        c._catalog_store = None
        try:
            await asyncio.wait_for(c.shutdown(), timeout=5)
            assert task.cancelled()
            assert c._superseded_upload_cleanup is None
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("process", ["api", "worker"])
    @pytest.mark.parametrize(("backend", "grace"), [("ray", None), ("queue", 300.0)])
    async def test_the_sweeper_fails_abandoned_ray_tasks_only_with_the_queue_backend(
        self, monkeypatch, backend, grace, process
    ):
        """With ``ray``, the default, those tasks are running: failing them would cut every long parse short."""
        started: list[dict] = []

        class _Sweeper:
            def __init__(self, job_repo, **kwargs):
                started.append(kwargs)

            async def run_forever(self):
                return None

        monkeypatch.setattr("services.workers.queue_sweeper.QueueSweeper", _Sweeper)
        c = self._seeding_container([], [], indexing_backend=backend)

        await (c.initialize(seed_users=True) if process == "api" else c.initialize_indexing_worker())
        assert c._queue_sweeper_task is not None
        await c._queue_sweeper_task

        assert [kwargs["abandoned_ray_grace_seconds"] for kwargs in started] == [grace]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("backend", "waiting", "logged"), [("ray", 3, True), ("ray", 0, False), ("queue", 3, False)]
    )
    async def test_startup_reports_the_queue_jobs_a_ray_backend_will_not_run(self, backend, waiting, logged):
        async def count_unserved_queue_jobs():
            return waiting

        c = self._seeding_container([], [], indexing_backend=backend)
        c._catalog_store.job_repo.count_unserved_queue_jobs = count_unserved_queue_jobs
        records: list = []
        sink = logger.add(lambda m: records.append(m.record), level="ERROR")
        try:
            await c._report_unserved_queue_jobs()
        finally:
            logger.remove(sink)

        assert [record["extra"].get("queued_jobs") for record in records] == ([waiting] if logged else [])

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("process", "reports"), [("api", 1), ("mcp", 0), ("worker", 0)])
    async def test_only_the_api_startup_reports_the_unserved_jobs(self, monkeypatch, process, reports):
        calls: list = []
        c = self._seeding_container([], [])
        monkeypatch.setattr(c, "_start_queue_sweeper", lambda: None)
        monkeypatch.setattr(c, "_report_unserved_queue_jobs", lambda: _async_call(calls, "report"))

        if process == "worker":
            await c.initialize_indexing_worker()
        else:
            await c.initialize(seed_users=process == "api")

        assert calls == ["report"] * reports

    @pytest.mark.asyncio
    async def test_a_failed_count_of_the_unserved_jobs_does_not_fail_startup(self):
        async def count_unserved_queue_jobs():
            raise RuntimeError("no database")

        c = self._seeding_container([], [])
        c._catalog_store.job_repo.count_unserved_queue_jobs = count_unserved_queue_jobs

        await c._report_unserved_queue_jobs()

    @pytest.mark.asyncio
    async def test_seed_users_run_after_the_partitions_when_asked(self):
        """The API process seeds auth.seed_users once the partitions exist."""
        calls: list = []
        seeds = [SeedUserConfig(external_user_id="svc-a", token_env="SVC_A_TOKEN")]
        c = self._seeding_container(calls, seeds)

        await c.initialize(seed_users=True)

        assert calls.index(("seed_users", ["svc-a"])) == calls.index("partition.seed") + 1
        assert calls.index("partition.load") == calls.index("partition.seed") + 2

    @pytest.mark.asyncio
    async def test_seed_users_are_not_run_by_default(self):
        """Chainlit and the MCP server initialise without the flag: no second writer."""
        calls: list = []
        c = self._seeding_container(calls, [SeedUserConfig(external_user_id="svc-a", token_env="SVC_A_TOKEN")])

        await c.initialize()

        assert not [call for call in calls if isinstance(call, tuple)]

    @pytest.mark.asyncio
    async def test_an_empty_seed_list_still_runs_the_step(self):
        """Removing the last entry must revoke it: the repo is called with []."""
        calls: list = []
        c = self._seeding_container(calls, [])

        await c.initialize(seed_users=True)

        assert ("seed_users", []) in calls

    @pytest.mark.asyncio
    async def test_a_failed_seeding_step_does_not_fail_startup(self):
        """Seeding errors are logged, never raised: the API still starts (#1153)."""
        calls: list = []
        secret = "or-xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"
        c = self._seeding_container(
            calls,
            [SeedUserConfig(external_user_id="svc-a", token_env="SVC_A_TOKEN")],
            seed_error=RuntimeError(f"duplicate key value (token)=({secret})"),
        )
        records: list[str] = []
        sink = logger.add(lambda m: records.append(str(m) + repr(m.record["extra"])), level="DEBUG")
        try:
            await c.initialize(seed_users=True)
        finally:
            logger.remove(sink)

        assert c._initialized is True
        assert "partition.load" in calls and "swaps.watch" in calls
        joined = "\n".join(records)
        assert "Seed users not provisioned" in joined
        assert secret not in joined


class TestVectorStoreWiring:
    """The factory returns a real :class:`MilvusVectorStore`; pymilvus gRPC
    clients are patched out so these unit tests don't need Milvus reachable.
    The full integration coverage lives in
    ``tests/integration/test_milvus_store_integration.py``."""

    def test_factory_returns_milvus_vector_store(self):
        """Build Milvus vector stores from the DI factory."""
        from services.storage.milvus_store import MilvusVectorStore

        store = create_vector_store(_settings())
        assert isinstance(store, MilvusVectorStore)

    def test_container_property_returns_milvus_vector_store(self):
        """Expose a Milvus vector store from the service container."""
        from services.storage.milvus_store import MilvusVectorStore

        c = ServiceContainer(_settings())
        assert isinstance(c.vector_store, MilvusVectorStore)

    def test_container_caches_vector_store(self):
        """Cache the vector store so repeated reads reuse one client."""
        c = ServiceContainer(_settings())
        # Repeated property reads must return the same instance — every
        # construction opens a fresh pymilvus gRPC channel.
        assert c.vector_store is c.vector_store


class TestUploadStoreWiring:
    """The store of uploaded files: the filesystem one under ``paths.data_dir``, or a bucket, measured either way."""

    @staticmethod
    def _settings_with_data_dir(data_dir) -> Settings:
        settings = _settings()
        return settings.model_copy(update={"paths": settings.paths.model_copy(update={"data_dir": data_dir})})

    def test_factory_returns_a_filesystem_store_under_data_dir(self, tmp_path):
        """Root the store at the resolved ``paths.data_dir``."""
        from core.ports.object_store import ObjectStore
        from services.storage.fs_object_store import FsObjectStore
        from services.storage.instrumented_object_store import InstrumentedObjectStore

        store = create_upload_store(self._settings_with_data_dir(tmp_path / "data"))
        assert isinstance(store, ObjectStore)
        assert isinstance(store, InstrumentedObjectStore)
        assert isinstance(store.inner, FsObjectStore)
        assert store.inner.root == (tmp_path / "data").resolve()

    def test_upload_store_s3_builds_a_bucket_store_that_still_reads_data_dir_paths(self, tmp_path, monkeypatch):
        """No request at construction; a path recorded under ``data_dir`` names the key its file was copied to."""
        # Credentials resolved here, never from the host's AWS files or its instance metadata.
        monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
        monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test")
        monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test")
        from services.storage.instrumented_object_store import InstrumentedObjectStore
        from services.storage.s3_object_store import S3ObjectStore

        settings = self._settings_with_data_dir(tmp_path / "data")
        upload_store = settings.upload_store.model_validate(
            {
                "type": "s3",
                "s3": {"bucket": "uploads", "endpoint_url": "http://127.0.0.1:1", "temp_dir": str(tmp_path / "tmp")},
            }
        )
        store = create_upload_store(settings.model_copy(update={"upload_store": upload_store}))

        assert isinstance(store, InstrumentedObjectStore)
        assert isinstance(store.inner, S3ObjectStore) and store.inner.bucket == "uploads"
        legacy = (tmp_path / "data").resolve() / "1713700000000_a1b2_report.pdf"
        assert store.key_for_source(str(legacy)) == "legacy/1713700000000_a1b2_report.pdf"

    def test_building_the_container_creates_nothing_on_disk(self, tmp_path):
        """Leave ``data_dir`` alone until something is written."""
        c = ServiceContainer(self._settings_with_data_dir(tmp_path / "data"))
        assert c.upload_store.inner.root == (tmp_path / "data").resolve()
        assert not (tmp_path / "data").exists()

    def test_container_caches_the_upload_store(self, tmp_path):
        """Keep one store, and so one set of per-key locks, per container."""
        c = ServiceContainer(self._settings_with_data_dir(tmp_path / "data"))
        assert c.upload_store is c.upload_store


class TestRepositoriesFactory:
    """Verify repository factory behavior independent of the container."""

    def test_returns_a_catalog_store(self):
        """Build a catalog store through the repositories factory."""
        assert isinstance(create_catalog_store(_settings()), CatalogStore)

    def test_run_migrations_flag_propagates(self):
        """Pass the migration flag through to the catalog store."""
        store = create_catalog_store(_settings(), run_migrations=False)
        assert store._run_migrations is False

    def test_run_migrations_defaults_to_rdb_config(self):
        """Use the RDB config migration policy when no override is provided."""
        settings = Settings(
            rdb=RDBConfig(password="x", run_migrations=False),
            vectordb=VectorDBConfig(collection_name="vdb_test"),
        )

        store = create_catalog_store(settings)

        assert store._run_migrations is False

    def test_run_migrations_argument_overrides_rdb_config(self):
        """Keep explicit factory overrides for tests and one-off callers."""
        settings = Settings(
            rdb=RDBConfig(password="x", run_migrations=False),
            vectordb=VectorDBConfig(collection_name="vdb_test"),
        )

        store = create_catalog_store(settings, run_migrations=True)

        assert store._run_migrations is True

    def test_does_not_mutate_input_settings(self):
        """Leave caller-owned settings unchanged when deriving defaults."""
        s = _settings(database=None, collection="abc")
        original_database = s.rdb.database
        create_catalog_store(s)
        # The factory uses model_copy with an update — the source must stay None.
        assert s.rdb.database == original_database


# Phase 8F — every orchestrator is a lazy cached property on the
# container and is reachable through a one-liner provider. Keyed by the
# container property name; value is the matching provider function.
_ORCHESTRATORS = [
    ("auth_service", "get_auth_service"),
    ("user_service", "get_user_service"),
    ("partition_service", "get_partition_service"),
    ("embedder_swap_service", "get_embedder_swap_service"),
    ("workspace_service", "get_workspace_service"),
    ("retrieval_service", "get_retrieval_service"),
    ("retrieval_snapshot_service", "get_retrieval_snapshot_service"),
    ("chat_service", "get_chat_service"),
    ("indexing_service", "get_indexing_service"),
    ("job_service", "get_job_service"),
    ("conversion_service", "get_conversion_service"),
    ("mcp_service", "get_mcp_service"),
]

_OPTIONAL_PHASE_PROVIDERS = {"get_model_endpoint_service", "get_preset_service", "get_prompt_service"}


class TestPhase8OrchestratorWiring:
    """8F: all orchestrators wired consistently (container + providers)."""

    async def test_default_and_named_searchers_filter_deleted_documents(self, monkeypatch):
        from unittest.mock import AsyncMock, MagicMock

        container = ServiceContainer(_settings())
        embedder = AsyncMock()
        embedder.embed.return_value = [[0.1]]
        monkeypatch.setattr(container, "create_embedder", lambda *a, **kw: embedder)
        monkeypatch.setattr(container, "create_llm", lambda *a, **kw: MagicMock())
        monkeypatch.setattr(container, "embedder_factory", lambda name: embedder)
        monkeypatch.setattr(
            container.vector_store,
            "search",
            AsyncMock(return_value=[{"id": "1", "file_id": "deleted", "partition": "a"}]),
        )
        monkeypatch.setattr(container.document_repo, "get_indexed_documents", AsyncMock(return_value={}))

        service = container.retrieval_service
        for searcher in (service._pipelines._searcher, service._pipelines._searcher_factory("named")):
            assert await searcher.search("q", ["a"], 5, with_surrounding_chunks=False) == []

    def test_clients_built_from_static_settings_are_labelled_default(self, monkeypatch):
        """An unlabelled client records its inference metrics under
        ``unconfigured``, where no per-provider alert can see it."""
        from types import SimpleNamespace

        from core.observability.inference_metrics import PROVIDER_NAME_ATTR

        built: list[SimpleNamespace] = []

        def _build(*_args, **_kwargs):
            built.append(SimpleNamespace())
            return built[-1]

        base = _settings()
        settings = base.model_copy(update={"reranker": base.reranker.model_copy(update={"enabled": True})})
        container = ServiceContainer(settings)
        for method in ("create_embedder", "create_llm", "create_reranker"):
            monkeypatch.setattr(container, method, _build)
        monkeypatch.setattr("services.websearch.WebSearchFactory.create_service", lambda settings: None)

        container.retrieval_service
        container.chat_service

        assert len(built) == 3
        assert [getattr(client, PROVIDER_NAME_ATTR, None) for client in built] == ["default"] * 3

    @pytest.mark.parametrize("prop,_provider", _ORCHESTRATORS)
    def test_property_is_lazy_and_cache_slot_starts_none(self, prop, _provider):
        """Keep orchestrator properties lazy until the first access."""
        # The public accessor is a property (lazy), not an eager attribute.
        assert isinstance(getattr(ServiceContainer, prop), property)
        # The cache slot exists and is None before first access (no
        # settings needed — the legacy no-arg path must keep working).
        assert getattr(ServiceContainer(), f"_{prop}") is None

    @pytest.mark.parametrize("prop,provider", _ORCHESTRATORS)
    def test_provider_delegates_to_container_property(self, prop, provider):
        """Delegate each FastAPI provider to its container property."""
        from types import SimpleNamespace

        from di import providers

        sentinel = object()
        fake_container = SimpleNamespace(**{prop: sentinel})
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(container=fake_container)))

        resolved = getattr(providers, provider)(request)
        assert resolved is sentinel

    def test_no_orchestrator_is_missing_a_provider(self):
        """Keep the provider surface aligned with container orchestrators."""
        from di import providers

        wired = {name for name in vars(providers) if name.startswith("get_") and name.endswith("_service")}
        wired -= _OPTIONAL_PHASE_PROVIDERS
        assert wired == {p for _, p in _ORCHESTRATORS}


class TestPhase11ProviderBridge:
    """Verify Phase 11 request and process-level provider bridge behavior."""

    def test_set_container_supports_no_request_lookup(self):
        """Resolve services from the process-level override without a request."""
        from di import providers

        fake_container = SimpleNamespace(is_initialized=True, config=object())
        try:
            providers.set_container(fake_container)
            assert providers.get_container() is fake_container
            assert providers.get_config() is fake_container.config
        finally:
            providers.set_container(None)

    def test_request_container_takes_precedence_over_process_container(self):
        """Prefer request app-state containers over process-level overrides."""
        from di import providers

        process_container = SimpleNamespace(auth_service=object())
        request_container = SimpleNamespace(auth_service=object())
        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(container=request_container)))
        try:
            providers.set_container(process_container)
            assert providers.get_container(request) is request_container
            assert providers.get_auth_service(request) is request_container.auth_service
        finally:
            providers.set_container(None)

    def test_request_container_none_returns_503(self):
        """Return service-unavailable when request state has no container."""
        from di import providers

        request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(container=None)))
        with pytest.raises(HTTPException) as exc:
            providers.get_container(request)

        assert exc.value.status_code == 503

    def test_uninitialized_container_returns_503_for_service_getter(self):
        """Return service-unavailable until the active container is initialized."""
        from di import providers

        fake_container = SimpleNamespace(is_initialized=False, auth_service=object())
        try:
            providers.set_container(fake_container)
            with pytest.raises(HTTPException) as exc:
                providers.get_auth_service()
        finally:
            providers.set_container(None)

        assert exc.value.status_code == 503

    @pytest.mark.parametrize(
        ("provider", "attribute_name"),
        [
            ("get_model_endpoint_service", "model_endpoint_service"),
            ("get_preset_service", "preset_service"),
        ],
    )
    def test_optional_phase14_provider_resolves_if_present(self, provider, attribute_name):
        """Resolve optional Phase 14 services once the container exposes them."""
        from di import providers

        sentinel = object()
        fake_container = SimpleNamespace(is_initialized=True, **{attribute_name: sentinel})
        try:
            providers.set_container(fake_container)
            assert getattr(providers, provider)() is sentinel
        finally:
            providers.set_container(None)

    @pytest.mark.parametrize(
        "provider",
        [
            "get_model_endpoint_service",
            "get_preset_service",
        ],
    )
    def test_optional_phase14_provider_missing_returns_503(self, provider):
        """Return service-unavailable until optional Phase 14 services are wired."""
        from di import providers

        fake_container = SimpleNamespace(is_initialized=True)
        try:
            providers.set_container(fake_container)
            with pytest.raises(HTTPException) as exc:
                getattr(providers, provider)()
        finally:
            providers.set_container(None)

        assert exc.value.status_code == 503


class TestPhase11ContainerLifecycle:
    """Phase 11 introspection + lifecycle the provider bridge relies on."""

    def test_config_returns_wired_settings(self):
        """Expose the settings the container was built from."""
        settings = _settings()
        assert ServiceContainer(settings).config is settings

    def test_is_initialized_false_before_initialize(self):
        """Report not-initialized until the async phase has run."""
        assert ServiceContainer(_settings()).is_initialized is False

    @pytest.mark.asyncio
    async def test_initialize_sets_is_initialized(self):
        """Flip the init guard once the async phase completes."""
        c = ServiceContainer()  # no settings: initialize is a no-op but still flips the flag
        await c.initialize()
        assert c.is_initialized is True

    def test_create_tracks_inference_client(self):
        """Record clients built through the factory for shutdown cleanup."""
        c = ServiceContainer()
        client = c.create_llm(endpoint="http://vllm:8000/v1", model_name="m")
        assert c._inference_clients == [client]

    @pytest.mark.asyncio
    async def test_shutdown_closes_clients_and_resets_state(self):
        """Close every tracked client, clear the list, and drop the init flag."""
        closed = []

        class _FakeClient:
            """Client double that records successful close calls."""

            async def aclose(self):
                """Record that the client was closed."""
                closed.append(self)

        c = ServiceContainer()
        c._initialized = True
        fake = _FakeClient()
        c._inference_clients.append(fake)

        await c.shutdown()

        assert closed == [fake]
        assert c._inference_clients == []
        assert c.is_initialized is False


class TestPhase14NamedComponentFactories:
    """14I: ServiceContainer exposes named, cached component factories."""

    @pytest.fixture(autouse=True)
    def _register_named_client(self, monkeypatch):
        """Register one test implementation in every inference registry."""
        for registry in (embedder_registry, reranker_registry, llm_registry, vlm_registry):
            monkeypatch.setitem(registry._registry, "phase14i-test", _NamedClient)

    def test_container_wires_named_factories_from_models_config(self):
        """Build each component kind from ``settings.models`` by endpoint name."""
        c = ServiceContainer(_settings_with_named_models())

        embedder = c.embedder_factory("embed-a")
        reranker = c.reranker_factory("rank-a")
        llm = c.llm_factory("chat-a")
        vlm = c.vlm_factory("vision-a")

        # max_model_len / embed_concurrency aren't carried by the endpoint config,
        # so the embedder factory backfills them from the static ``embedder`` settings.
        assert embedder.kwargs == {
            "endpoint": "http://embedder:8000/v1",
            "model_name": "embed-model",
            "batch_size": 16,
            "timeout": 12.5,
            "api_key": "embed-key",
            "dimension": 384,
            "max_model_len": 2047,
            "embed_concurrency": 4,
        }
        assert reranker.kwargs["endpoint"] == "http://reranker:8000"
        assert reranker.kwargs["model_name"] == "rank-model"
        assert reranker.kwargs["api_key"] == "rank-key"
        assert llm.kwargs["endpoint"] == "http://llm:8000/v1"
        assert llm.kwargs["temperature"] == 0.2
        assert vlm.kwargs["endpoint"] == "http://vlm:8000/v1"
        assert vlm.kwargs["max_tokens"] == 256

        # batch_size is embedder-only. The LLM/VLM/reranker clients absorb
        # unknown kwargs into the request body, so it must not reach them (#712).
        assert "batch_size" not in llm.kwargs
        assert "batch_size" not in vlm.kwargs
        assert "batch_size" not in reranker.kwargs

    def test_embedder_extra_overrides_backfilled_embedder_defaults(self):
        """Per-endpoint embedder extras win over the settings defaults."""
        settings = _settings_with_named_models()
        settings.models.embedder["embed-a"].extra["max_model_len"] = 4096
        settings.models.embedder["embed-a"].extra["embed_concurrency"] = 9
        c = ServiceContainer(settings)

        embedder = c.embedder_factory("embed-a")
        assert embedder.kwargs["max_model_len"] == 4096
        assert embedder.kwargs["embed_concurrency"] == 9

    def test_saved_null_embedder_extras_are_preserved(self):
        settings = _settings_with_named_models()
        settings.models.embedder["embed-a"].extra["max_model_len"] = None
        settings.models.embedder["embed-a"].extra["embed_concurrency"] = None
        c = ServiceContainer(settings)

        embedder = c.embedder_factory("embed-a")

        assert embedder.kwargs["max_model_len"] is None
        assert embedder.kwargs["embed_concurrency"] is None

    def test_embedder_extra_batch_size_wins_over_top_level(self):
        """An explicit extra['batch_size'] must override the top-level value.

        The top-level field is backfilled only when extra omits it, so moving
        batch_size into extra_kwargs_fn (#712) does not invert the precedence the
        base kwargs applied — extra still wins.
        """
        settings = _settings_with_named_models()
        settings.models.embedder["embed-a"].batch_size = 16
        settings.models.embedder["embed-a"].extra["batch_size"] = 128
        c = ServiceContainer(settings)

        assert c.embedder_factory("embed-a").kwargs["batch_size"] == 128

    @pytest.mark.parametrize("setting", ["embed_concurrency", "batch_size"])
    @pytest.mark.parametrize("legacy_value", [True, False, 0, -3, 1, 0.5, 1.0, 0.0, -0.5])
    @pytest.mark.asyncio
    async def test_api_factory_uses_legacy_batching_fallback(self, setting, legacy_value):
        """API inference receives runtime normalization while the saved row remains unchanged."""
        from datetime import UTC, datetime

        import services.inference.vllm_client  # noqa: F401  register production embedder
        from services.orchestrators.model_endpoint_service import _endpoint_config

        now = datetime.now(UTC)
        saved_extra = {"implementation": "vllm", setting: legacy_value}
        row = ModelEndpointRow(
            name="embed-a",
            model_type="embedder",
            endpoint="http://embedder:8000/v1",
            model_name="embed-model",
            batch_size=16,
            timeout=12.5,
            extra=saved_extra,
            is_default=True,
            created_at=now,
            updated_at=now,
        )
        settings = _settings_with_named_models()
        settings.models.embedder["embed-a"] = _endpoint_config(row)

        client = ServiceContainer(settings).embedder_factory("embed-a")

        actual_setting = "_embed_concurrency" if setting == "embed_concurrency" else "_batch_size"
        assert getattr(client, actual_setting) == 1
        assert type(getattr(client, actual_setting)) is int
        assert row.extra[setting] is legacy_value
        assert saved_extra[setting] is legacy_value
        await client.aclose()

    @pytest.mark.parametrize("setting", ["embed_concurrency", "batch_size_extra", "batch_size_column"])
    @pytest.mark.parametrize(
        "bad", [None, "4", 1.5, -1.5, float("nan"), float("inf"), float("-inf"), True, False, 0, -3]
    )
    def test_api_embedder_factory_rejects_invalid_saved_batching_settings(self, setting, bad):
        """The API's named factory refuses legacy rows before a search embeds a query."""
        import services.inference.vllm_client  # noqa: F401  register the production embedder

        settings = _settings_with_named_models()
        config = settings.models.embedder["embed-a"]
        config.extra["implementation"] = "vllm"
        if setting == "embed_concurrency":
            config.extra[setting] = bad
            match = setting
        elif setting == "batch_size_extra":
            config.extra["batch_size"] = bad
            match = "batch_size"
        else:
            settings.models.embedder["embed-a"] = config.model_copy(update={"batch_size": bad})
            match = "batch_size"

        with pytest.raises(ValueError, match=match):
            ServiceContainer(settings).embedder_factory("embed-a")

    @pytest.mark.asyncio
    async def test_a_partition_switched_elsewhere_resolves_its_endpoint_created_elsewhere(self):
        """Another process created embed-b, swapped p1 onto it and bumped the revision.

        This one reloads p1 on that revision, then builds embed-b for it, an
        endpoint it never loaded (#1016). Without the endpoint load, the factory
        raises ``KeyError`` and every search of p1 is a 500.
        """
        from datetime import UTC, datetime

        from core.config.model_endpoints import ModelEndpointRow

        now = datetime(2026, 1, 1, tzinfo=UTC)
        settings = _settings_with_named_models()
        created_elsewhere = ModelEndpointRow(
            name="embed-b",
            model_type="embedder",
            endpoint="http://embedder-b:8000/v1",
            model_name="embed-model-b",
            extra={"implementation": "phase14i-test"},
            vector_field="vector_embed_b",
            created_at=now,
            updated_at=now,
        )

        class PresetRepo:
            revision = 0

            async def latest_revision(self):
                return self.revision

            async def load_all_with_revision(self):
                return [], self.revision

        class EndpointRepo:
            async def list_all(self, model_type=None):
                return [created_elsewhere]

        class SwappedPartitions:
            async def load_partitions(self):
                settings.partitions["p1"] = SimpleNamespace(embedder="embed-b")

        c = ServiceContainer(settings)
        preset_repo = PresetRepo()
        c._catalog_store = SimpleNamespace(preset_repo=preset_repo, model_endpoint_repo=EndpointRepo())
        c._partition_service = SwappedPartitions()
        c._prompt_service = object()
        await c.preset_service.load_all()

        preset_repo.revision += 1
        await c.preset_service.refresh_if_stale()

        embedder = c.embedder_factory(settings.partitions["p1"].embedder)
        assert embedder.kwargs["model_name"] == "embed-model-b"

    def test_named_factories_cache_by_endpoint_name(self):
        """Repeated factory calls for the same endpoint return one client."""
        c = ServiceContainer(_settings_with_named_models())

        assert c.embedder_factory("embed-a") is c.embedder_factory("embed-a")
        assert c.llm_factory("chat-a") is c.llm_factory("chat-a")

    @pytest.mark.asyncio
    async def test_shutdown_closes_named_factory_clients(self):
        """Shutdown closes clients created through named factory caches."""
        c = ServiceContainer(_settings_with_named_models())
        embedder = c.embedder_factory("embed-a")
        llm = c.llm_factory("chat-a")
        c._initialized = True

        await c.shutdown()

        assert embedder.closed is True
        assert llm.closed is True
        assert c.is_initialized is False

    def test_no_settings_named_factory_fails_with_settings_error(self):
        """Legacy no-settings containers reject named factory use clearly."""
        c = ServiceContainer()

        with pytest.raises(RuntimeError, match="without a Settings instance"):
            c.embedder_factory("default")

    @pytest.mark.asyncio
    async def test_shutdown_is_best_effort_when_a_client_fails(self):
        """One client close failure must not skip the rest or the reset."""
        closed = []

        class _BadClient:
            """Client double that fails during close."""

            async def aclose(self):
                """Fail to close, exercising the best-effort path."""
                raise RuntimeError("boom")

        class _GoodClient:
            """Client double that records close calls after a failure."""

            async def aclose(self):
                """Record a successful close after a prior failure."""
                closed.append(self)

        c = ServiceContainer()
        c._initialized = True
        good = _GoodClient()
        c._inference_clients.extend([_BadClient(), good])

        await c.shutdown()  # must not raise

        assert closed == [good]
        assert c._inference_clients == []
        assert c.is_initialized is False


class TestPhase14ServiceWiring:
    """14K: endpoint/preset services and startup resolution are wired."""

    def test_model_endpoint_service_is_lazy_cached_and_shares_factory_caches(self):
        """Expose ModelEndpointService with the same caches used by named factories."""
        from services.orchestrators.model_endpoint_service import ModelEndpointService

        c = ServiceContainer(_settings())

        service = c.model_endpoint_service

        assert isinstance(service, ModelEndpointService)
        assert c.model_endpoint_service is service
        assert service._client_caches["embedder"] is c._embedder_cache
        assert service._client_caches["reranker"] is c._reranker_cache
        assert service._client_caches["llm"] is c._llm_cache
        assert service._client_caches["vlm"] is c._vlm_cache
        assert service._prompt_service is c.prompt_service

    def test_preset_service_is_lazy_cached_with_partition_back_reference(self):
        """Expose PresetService with the config-aware PartitionService reference."""
        from services.orchestrators.preset_service import PresetService

        settings = _settings()
        c = ServiceContainer(settings)

        service = c.preset_service

        assert isinstance(service, PresetService)
        assert c.preset_service is service
        assert service._partition_service is c.partition_service
        assert c.partition_service._config is settings

    def test_mcp_service_downloads_into_the_upload_store(self):
        """index_url stores its download where the upload routes store a file, by the same rule."""
        settings = _settings()
        c = ServiceContainer(settings)
        for name in ("retrieval", "indexing", "job", "conversion"):
            setattr(c, f"_{name}_service", object())

        assert c.mcp_service._upload_store is c.upload_store
        assert c.mcp_service._save_uploaded_files == settings.loader.save_uploaded_files

    def test_prompt_service_is_lazy_cached_on_shared_prompt_repo(self):
        """Expose PromptService wired to the shared prompt_repo."""
        from services.orchestrators.prompt_service import PromptService

        c = ServiceContainer(_settings())

        service = c.prompt_service

        assert isinstance(service, PromptService)
        assert c.prompt_service is service
        assert service._repo is c.prompt_repo

    @pytest.mark.asyncio
    async def test_conversion_stt_resolver_refreshes_registry_for_each_audio_request(self, monkeypatch):
        """Keep direct extraction in every API replica aligned with Admin UI changes."""
        import services.workers.parsers.file_serializer as serializer_module

        settings = _settings()
        endpoint = ModelEndpointConfig(
            endpoint="http://moss:8000/v1",
            model_name="moss-transcribe-diarize",
        )
        refreshes = []
        captured = {}

        class FakeEndpointService:
            async def load_all(self):
                refreshes.append(True)
                settings.models.stt["default"] = endpoint

        def build_file_serializer(**kwargs):
            captured.update(kwargs)
            return object()

        monkeypatch.setattr(serializer_module, "build_file_serializer", build_file_serializer)
        c = ServiceContainer(settings)
        c._model_endpoint_service = FakeEndpointService()

        _ = c.conversion_service
        resolved = await captured["transcription_endpoint_resolver"]()

        assert refreshes == [True]
        assert resolved is endpoint

    @pytest.mark.asyncio
    async def test_initialize_loads_phase14_registries_before_partitions(self, monkeypatch):
        """Load endpoints, then presets, then partitions after admin seeding."""
        calls = []

        async def ensure_admin_user(token):
            """Record admin token seeding calls."""
            calls.append(("admin", token))

        class FakeCatalogStore:
            """Small catalog-store stand-in for initialization sequencing."""

            user_repo = SimpleNamespace(ensure_admin_user=ensure_admin_user)

            async def initialize(self):
                """Record catalog initialization calls."""
                calls.append("catalog")

        class FakeEndpointService:
            """Endpoint registry lifecycle recorder."""

            async def seed_defaults(self):
                """Record endpoint seeding."""
                calls.append("endpoint.seed")

            async def load_all(self):
                """Record endpoint loading."""
                calls.append("endpoint.load")

        class FakePresetService:
            """Preset registry lifecycle recorder."""

            async def seed_defaults(self):
                """Record preset seeding."""
                calls.append("preset.seed")

            async def load_all(self):
                """Record preset loading."""
                calls.append("preset.load")

        class FakePromptService:
            """Prompt library lifecycle recorder (seed only — no cache to load)."""

            async def seed_defaults(self):
                """Record prompt seeding."""
                calls.append("prompt.seed")

        class FakePartitionService:
            """Partition cache lifecycle recorder."""

            async def seed_default_partition(self):
                """Record default partition seeding."""
                calls.append("partition.seed")

            async def load_partitions(self):
                """Record partition config loading."""
                calls.append("partition.load")

        class FakeEmbedderSwapService:
            """Embedder swap resume recorder."""

            async def watch(self):
                """Record resuming interrupted swaps — after partitions load, which a swap completes into."""
                calls.append("swaps.watch")

        monkeypatch.setenv("AUTH_TOKEN", "admin-token")
        c = ServiceContainer(_settings())
        c._catalog_store = FakeCatalogStore()
        c._model_endpoint_service = FakeEndpointService()
        c._preset_service = FakePresetService()
        c._prompt_service = FakePromptService()
        c._partition_service = FakePartitionService()
        c._embedder_swap_service = FakeEmbedderSwapService()

        await c.initialize()

        assert calls == [
            "catalog",
            ("admin", "admin-token"),
            "endpoint.seed",
            "endpoint.load",
            "preset.seed",
            "preset.load",
            "prompt.seed",
            "partition.seed",
            "partition.load",
            "swaps.watch",
        ]
        assert c.is_initialized is True


class TestOriginalsCleanerWiring:
    """One cleaner, on the upload store, shared by the services that delete files.

    Built only with ``FILE_FENCES=postgres``, the v2.4.0 default.
    """

    @staticmethod
    def _settings(data_dir, file_fences: str = "postgres") -> Settings:
        settings = _settings()
        return settings.model_copy(
            update={
                "paths": settings.paths.model_copy(update={"data_dir": data_dir}),
                "loader": settings.loader.model_copy(update={"file_fences": file_fences}),
            }
        )

    @staticmethod
    def _dispatcher_kwargs(container, monkeypatch) -> dict:
        import services.workers.dispatcher as dispatcher_module

        seen: dict = {}

        def fake_from_ray_namespace(**kwargs):
            seen.update(kwargs)
            return object()

        monkeypatch.setattr(dispatcher_module, "from_ray_namespace", fake_from_ray_namespace)
        _ = container.indexing_service
        return seen

    def test_the_cleaner_deletes_from_the_upload_store_and_is_built_once(self, tmp_path):
        c = ServiceContainer(self._settings(tmp_path / "data"))
        cleaner = c.originals_cleaner
        assert cleaner is c.originals_cleaner
        assert cleaner._store is c.upload_store
        assert cleaner._document_repo is c.document_repo

    def test_the_workspace_service_gets_it(self, tmp_path):
        c = ServiceContainer(self._settings(tmp_path / "data"))
        assert c.workspace_service._originals_cleaner is c.originals_cleaner

    def test_the_partition_service_gets_it(self, tmp_path):
        c = ServiceContainer(self._settings(tmp_path / "data"))
        assert c.partition_service._originals_cleaner is c.originals_cleaner

    def test_the_dispatcher_gets_it(self, tmp_path, monkeypatch):
        c = ServiceContainer(self._settings(tmp_path / "data"))
        assert self._dispatcher_kwargs(c, monkeypatch)["originals_cleaner"] is c.originals_cleaner

    def test_the_dispatcher_gets_the_partition_repo(self, tmp_path, monkeypatch):
        # A refused copy asks it whether its partition is still there (#1625).
        c = ServiceContainer(self._settings(tmp_path / "data"))
        assert self._dispatcher_kwargs(c, monkeypatch)["partition_repo"] is c.partition_repo

    def test_the_cleaner_needs_settings(self):
        with pytest.raises(RuntimeError, match="without a Settings instance"):
            _ = ServiceContainer().originals_cleaner

    def test_ray_fences_the_default_keep_every_original(self, tmp_path, monkeypatch):
        assert _settings().loader.file_fences == "ray"
        c = ServiceContainer(self._settings(tmp_path / "data", file_fences="ray"))
        assert c.originals_cleaner is None
        assert c.workspace_service._originals_cleaner is None
        assert c.partition_service._originals_cleaner is None
        assert self._dispatcher_kwargs(c, monkeypatch)["originals_cleaner"] is None


class TestIndexingRuntimeFromTheContainer:
    """A queue worker indexes through the API's container, without Ray (IDX_03, "The worker")."""

    @pytest.fixture(autouse=True)
    def _restore_ray_semaphores(self, monkeypatch):
        import services.inference.runtime as inference_runtime

        monkeypatch.setattr(inference_runtime, "_concurrency_limiter", None)

    def test_it_uses_the_containers_settings_stores_and_services(self):
        from di.indexing_runtime import create_indexing_runtime

        c = ServiceContainer(_settings())

        runtime = create_indexing_runtime(c)

        assert runtime._cfg is c.config
        assert runtime._catalog_store is c.catalog_store
        assert runtime._vector_store is c.vector_store
        assert runtime._upload_store is c.upload_store
        assert runtime._model_endpoint_service is c.model_endpoint_service
        assert runtime._get_prompt_service() is c.prompt_service

    def test_its_worker_writes_through_the_containers_repositories(self):
        from core.ports.task_state import TaskStatePort
        from di.indexing_runtime import create_indexing_runtime

        c = ServiceContainer(_settings())

        from unittest.mock import MagicMock

        worker = create_indexing_runtime(c).build_worker(MagicMock(spec=TaskStatePort), max_active_tasks=2)

        assert worker._document_repo is c.document_repo
        assert worker._job_repo is c.job_repo
        assert worker._file_fence_repo is c.catalog_store.file_fence_repo
        assert worker._vector_store is c.vector_store
        assert worker._upload_store is c.upload_store

    def test_its_limiter_takes_the_containers_budgets(self, monkeypatch):
        """The caption stage takes ``get_vlm_semaphore()``, which reads ``load_config()`` with Ray: the limiter is
        built from the container's settings instead, so injected settings bound the calls (#1613 review)."""
        import services.inference.runtime as inference_runtime
        from core.config.endpoints import SemaphoreConfig
        from di.indexing_runtime import create_indexing_runtime

        settings = _settings().model_copy(
            update={"semaphore": SemaphoreConfig(llm_semaphore=2, vlm_semaphore=1, llm_indexing_concurrency=3)}
        )
        elsewhere = _settings().model_copy(update={"semaphore": SemaphoreConfig(llm_semaphore=9, vlm_semaphore=9)})
        monkeypatch.setattr(inference_runtime, "load_config", lambda: elsewhere)

        create_indexing_runtime(ServiceContainer(settings))

        semaphores = inference_runtime.concurrency_limiter()._semaphores
        assert semaphores["vlm"]._value == 1
        assert semaphores["llm_chat"]._value == 2
        assert semaphores["llm_indexing"]._value == 3

    def test_it_converts_pdfs_in_this_process_and_the_ray_actor_on_the_pools(self):
        """A runtime without Ray must not send PDFs to the Ray pools (#1613 review); the actor's default stays."""
        from di.indexing_runtime import create_indexing_runtime
        from services.workers.indexer_pool import IndexingRuntime

        c = ServiceContainer(_settings())

        assert create_indexing_runtime(c)._pipeline.parser._pdf_engines == "local"
        assert (
            IndexingRuntime(
                settings=c.config,
                catalog_store=c.catalog_store,
                vector_store=c.vector_store,
                upload_store=c.upload_store,
            )._pipeline.parser._pdf_engines
            == "ray"
        )

    def test_it_calls_no_ray_and_bounds_inference_per_process(self, monkeypatch):
        import asyncio

        import ray
        import services.inference.runtime as inference_runtime
        from di.indexing_runtime import create_indexing_runtime
        from services.inference.local_concurrency_limiter import LocalConcurrencyLimiter

        def no_ray(*_args, **_kwargs):
            raise AssertionError("the runtime of a process without Ray called Ray")

        for name in ("init", "get_actor", "get", "put"):
            monkeypatch.setattr(ray, name, no_ray)

        create_indexing_runtime(ServiceContainer(_settings()))

        assert isinstance(inference_runtime.concurrency_limiter(), LocalConcurrencyLimiter)

        async def take_every_permit() -> None:
            async with inference_runtime.get_llm_semaphore(), inference_runtime.get_vlm_semaphore():
                pass
            async with inference_runtime.embed_indexing_permit():
                pass

        asyncio.run(take_every_permit())
