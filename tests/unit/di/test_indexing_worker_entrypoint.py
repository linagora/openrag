"""The queue worker process's entrypoint: its arguments, what it refuses to start without, its startup."""

from __future__ import annotations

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


@pytest.mark.parametrize("argv", [[], ["--lane", "gpu"], ["--lane", "cpu", "--concurrency", "0"]])
def test_bad_arguments_are_refused(argv) -> None:
    with pytest.raises(SystemExit):
        indexing_worker.parse_args(argv)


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
