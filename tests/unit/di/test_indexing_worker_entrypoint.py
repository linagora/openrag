"""The queue worker process's entrypoint: its arguments, what it refuses to start without, its startup."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from core.utils.exceptions import ConfigError
from cryptography.fernet import Fernet
from di import indexing_worker


def test_lanes_are_repeatable_and_deduplicated() -> None:
    args = indexing_worker.parse_args(["--lane", "cpu", "--lane", "remote", "--lane", "cpu"])

    assert args.lane == ["cpu", "remote"]
    assert (args.concurrency, args.shutdown_grace) == (4, 25.0)


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["--lane", "gpu"],
        ["--lane", "cpu", "--concurrency", "0"],
        ["--lane", "cpu", "--shutdown-grace", "inf"],
        ["--lane", "cpu", "--shutdown-grace", "nan"],
        ["--lane", "cpu", "--shutdown-grace", "-1"],
    ],
)
def test_bad_arguments_are_refused(argv) -> None:
    with pytest.raises(SystemExit):
        indexing_worker.parse_args(argv)


def test_a_zero_grace_is_an_immediate_drain_cutoff() -> None:
    assert indexing_worker.parse_args(["--lane", "cpu", "--shutdown-grace", "0"]).shutdown_grace == 0.0


def test_the_worker_leaves_the_migrations_to_the_api() -> None:
    """Started with the API, both would run alembic upgrade head at once."""
    from core.config.infrastructure import RDBConfig, VectorDBConfig
    from core.config.root import Settings
    from di.repositories import create_catalog_store

    settings = Settings(rdb=RDBConfig(password="x", run_migrations=True), vectordb=VectorDBConfig(collection_name="c"))

    worker = indexing_worker.worker_settings(settings)

    assert worker.rdb.run_migrations is False and settings.rdb.run_migrations is True
    assert create_catalog_store(worker)._run_migrations is False


def _settings(file_fences: str = "postgres") -> SimpleNamespace:
    return SimpleNamespace(loader=SimpleNamespace(file_fences=file_fences))


def test_it_refuses_to_start_without_postgres_fences(monkeypatch) -> None:
    monkeypatch.setenv("INDEXING_SECRETS_KEY", Fernet.generate_key().decode())

    with pytest.raises(ConfigError, match="FILE_FENCES=postgres"):
        indexing_worker.check_settings(_settings("memory"))


def test_it_refuses_to_start_without_the_callback_key(monkeypatch) -> None:
    monkeypatch.delenv("INDEXING_SECRETS_KEY", raising=False)

    with pytest.raises(ConfigError, match="INDEXING_SECRETS_KEY"):
        indexing_worker.check_settings(_settings())


def test_it_starts_with_both(monkeypatch) -> None:
    monkeypatch.setenv("INDEXING_SECRETS_KEY", Fernet.generate_key().decode())

    indexing_worker.check_settings(_settings())


@pytest.mark.asyncio
async def test_the_worker_startup_opens_the_store_loads_endpoints_and_starts_the_sweeper() -> None:
    """Not the API's startup: no seeding, no embedder-swap resume."""
    from di.container import ServiceContainer

    container = ServiceContainer.__new__(ServiceContainer)
    calls: list[str] = []
    container._catalog_store = SimpleNamespace(initialize=AsyncMock(side_effect=lambda: calls.append("store")))
    container._model_endpoint_service = SimpleNamespace(
        load_all=AsyncMock(side_effect=lambda: calls.append("endpoints"))
    )
    container._queue_sweeper_task = None
    container._start_queue_sweeper = MagicMock(side_effect=lambda: calls.append("sweeper"))
    container._initialized = False

    await container.initialize_indexing_worker()

    assert calls == ["store", "endpoints", "sweeper"]
    assert container.is_initialized


@pytest.mark.asyncio
async def test_the_heartbeat_gets_a_one_connection_pool_of_its_own(monkeypatch) -> None:
    from core.config.infrastructure import RDBConfig, VectorDBConfig
    from core.config.root import Settings

    opened: list[RDBConfig] = []
    pools: list[object] = []

    class _Connections:
        def __init__(self, config: RDBConfig) -> None:
            opened.append(config)
            self.pool = object()
            pools.append(self.pool)

        async def initialize(self) -> None:
            return None

        async def shutdown(self) -> None:
            return None

    monkeypatch.setattr("services.persistence.connection.ConnectionManager", _Connections)
    settings = Settings(rdb=RDBConfig(password="x"), vectordb=VectorDBConfig(collection_name="c"))

    repository, close = await indexing_worker.heartbeat_repository_opener(settings)()
    await close()

    [config] = opened
    assert (config.pool_min_size, config.pool_max_size, config.auto_create_database) == (1, 1, False)
    assert config.database == "partitions_for_collection_c"
    from services.persistence.job_repo import PgJobRepository

    assert isinstance(repository, PgJobRepository)
    assert repository.pool is pools[0]


@pytest.mark.asyncio
async def test_only_the_queue_disables_milvus_rate_limit_retries(monkeypatch):
    from core.config.root import Settings
    from di.container import ServiceContainer
    from services.storage import milvus_store

    settings = Settings()
    monkeypatch.setattr(milvus_store, "MilvusClient", MagicMock())
    monkeypatch.setattr(milvus_store, "AsyncMilvusClient", MagicMock())
    monkeypatch.setattr(indexing_worker, "load_config", lambda: settings)
    monkeypatch.setattr(indexing_worker, "check_settings", lambda _: None)
    observed = []

    async def check(store):
        write = AsyncMock(return_value={"insert_count": 1})
        await store._write_in_batches(write, [[{"_id": 1}]], operation="insert", count_key="insert_count")
        observed.append(write.await_args.kwargs.get("retry_on_rate_limit", True))

    class StartupChecked(Exception):
        pass

    async def initialize(container):
        await check(container.vector_store)
        raise StartupChecked

    monkeypatch.setattr(ServiceContainer, "initialize_indexing_worker", initialize)
    monkeypatch.setattr(ServiceContainer, "shutdown", AsyncMock())
    with pytest.raises(StartupChecked):
        await indexing_worker.main(["--lane", "cpu"])
    await check(ServiceContainer(settings).vector_store)
    assert observed == [False, True]


@pytest.mark.asyncio
async def test_a_shutdown_that_hangs_on_the_pools_is_cut_off(monkeypatch):
    """CodeRabbit on #1614: closing a pool waits for every connection still checked out. Past its deadline, the
    worker exits anyway, and its connections close with the process."""
    from core.config.root import Settings
    from di.container import ServiceContainer
    from services.storage import milvus_store

    monkeypatch.setattr(milvus_store, "MilvusClient", MagicMock())
    monkeypatch.setattr(milvus_store, "AsyncMilvusClient", MagicMock())
    monkeypatch.setattr(indexing_worker, "load_config", lambda: Settings())
    monkeypatch.setattr(indexing_worker, "check_settings", lambda _: None)
    monkeypatch.setattr(indexing_worker, "CONTAINER_SHUTDOWN_TIMEOUT_SECONDS", 0.05)

    class Stopped(Exception):
        pass

    async def initialize(container):
        raise Stopped

    async def hangs(container):
        await asyncio.Event().wait()

    monkeypatch.setattr(ServiceContainer, "initialize_indexing_worker", initialize)
    monkeypatch.setattr(ServiceContainer, "shutdown", hangs)

    with pytest.raises(Stopped):
        await asyncio.wait_for(indexing_worker.main(["--lane", "cpu"]), timeout=5)
