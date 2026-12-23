"""The queue worker process's entrypoint: its arguments, what it refuses to start without, its startup."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from core.utils.exceptions import ConfigError
from cryptography.fernet import Fernet
from di import indexing_worker


@pytest.fixture(autouse=True)
def _no_exit_watchdog(request, monkeypatch):
    """A watchdog armed by an in-process ``main`` would call the real ``os._exit`` seconds later, inside pytest."""
    if "watchdog" not in request.node.name:
        monkeypatch.setattr(indexing_worker, "_arm_exit_watchdog", lambda failure: None)


@pytest.fixture(autouse=True)
def _no_metrics_port(request, monkeypatch):
    """An in-process ``main`` would otherwise bind the default metrics port inside pytest."""
    if "metrics" not in request.node.name:
        monkeypatch.setattr(indexing_worker, "serve_metrics", lambda port, settings: None)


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


def test_the_metrics_port_defaults_to_the_exporter_port_and_0_serves_none() -> None:
    assert indexing_worker.parse_args(["--lane", "cpu"]).metrics_port == indexing_worker.DEFAULT_METRICS_PORT
    assert indexing_worker.parse_args(["--lane", "cpu", "--metrics-port", "0"]).metrics_port == 0
    assert indexing_worker.serve_metrics(0, SimpleNamespace()) is None


@pytest.mark.parametrize("port", ["-1", "65536", "nine"])
def test_a_bad_metrics_port_is_refused(port) -> None:
    with pytest.raises(SystemExit):
        indexing_worker.parse_args(["--lane", "cpu", "--metrics-port", port])


def test_the_worker_serves_metrics_behind_the_scrape_token() -> None:
    import socket
    import urllib.error
    import urllib.request

    from core.config.infrastructure import ServerConfig

    settings = SimpleNamespace(server=ServerConfig(metrics_token="s3cret"))
    # A free port: bind one, then let the worker take it.
    with socket.socket() as probe:
        probe.bind(("", 0))
        port = probe.getsockname()[1]
    running = indexing_worker.serve_metrics(port, settings)
    assert running is not None
    try:
        with pytest.raises(urllib.error.HTTPError) as refused:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=5)  # noqa: S310 - local
        assert refused.value.code == 403
        request = urllib.request.Request(f"http://127.0.0.1:{port}/metrics", headers={"Authorization": "Bearer s3cret"})
        with urllib.request.urlopen(request, timeout=5) as response:  # noqa: S310 - local
            assert response.status == 200
    finally:
        running.stop()


@pytest.mark.parametrize("error", [OSError(98, "Address already in use"), ValueError("bad host")])
def test_a_metrics_server_that_cannot_start_never_stops_the_worker(monkeypatch, error) -> None:
    """It starts before the worker's shutdown is armed: anything it raised would skip that shutdown."""
    from core.config.infrastructure import ServerConfig

    def fails(port, server):
        raise error

    monkeypatch.setattr(indexing_worker, "start_metrics_server", fails)

    assert indexing_worker.serve_metrics(9464, SimpleNamespace(server=ServerConfig(metrics_token="t"))) is None


def test_a_zero_grace_is_an_immediate_drain_cutoff() -> None:
    assert indexing_worker.parse_args(["--lane", "cpu", "--shutdown-grace", "0"]).shutdown_grace == 0.0


@pytest.mark.parametrize(("pool_max_size", "refused"), [(1, True), (2, False), (20, False)])
def test_the_worker_refuses_a_pool_too_small_for_its_vector_writes(pool_max_size, refused) -> None:
    """CodeRabbit on #1667: each vector write holds a connection. With one, every write would raise and fail its job
    for good, after the worker had started and claimed it."""
    from core.config.infrastructure import RDBConfig, VectorDBConfig
    from core.config.root import Settings

    settings = Settings(
        rdb=RDBConfig(password="x", pool_min_size=1, pool_max_size=pool_max_size),
        vectordb=VectorDBConfig(collection_name="c"),
    )

    if refused:
        with pytest.raises(ConfigError, match="POSTGRES_POOL_MAX_SIZE of at least 2"):
            indexing_worker.worker_settings(settings)
    else:
        assert indexing_worker.worker_settings(settings).rdb.pool_max_size == pool_max_size


def test_the_worker_leaves_the_migrations_to_the_api() -> None:
    """Started with the API, both would run alembic upgrade head at once."""
    from core.config.infrastructure import RDBConfig, VectorDBConfig
    from core.config.root import Settings
    from di.repositories import create_catalog_store

    settings = Settings(rdb=RDBConfig(password="x", run_migrations=True), vectordb=VectorDBConfig(collection_name="c"))

    worker = indexing_worker.worker_settings(settings)

    assert worker.rdb.run_migrations is False and settings.rdb.run_migrations is True
    assert create_catalog_store(worker)._run_migrations is False


def _settings(
    file_fences: str = "postgres", audio: str = "OpenAIAudioLoader", indexing_backend: str = "ray"
) -> SimpleNamespace:
    loaders = {"pdf": "MarkerLoader", "mp3": audio, "wav": audio}
    file_loaders = SimpleNamespace(model_dump=lambda: dict(loaders))
    return SimpleNamespace(
        loader=SimpleNamespace(file_fences=file_fences, file_loaders=file_loaders, indexing_backend=indexing_backend)
    )


def test_it_refuses_to_start_without_postgres_fences(monkeypatch) -> None:
    monkeypatch.setenv("INDEXING_SECRETS_KEY", Fernet.generate_key().decode())

    with pytest.raises(ConfigError, match="FILE_FENCES=postgres"):
        indexing_worker.check_settings(_settings("memory"))


def test_it_refuses_to_start_without_the_callback_key(monkeypatch) -> None:
    monkeypatch.delenv("INDEXING_SECRETS_KEY", raising=False)

    with pytest.raises(ConfigError, match="INDEXING_SECRETS_KEY"):
        indexing_worker.check_settings(_settings())


def test_it_refuses_the_queue_backend_while_the_queue_is_not_available(monkeypatch) -> None:
    """Its sweeper would fail the live Ray tasks of an API still on Ray (their rows only move with their status)."""
    from core.config import indexing_backend

    monkeypatch.setenv("INDEXING_SECRETS_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(indexing_backend, "QUEUE_DISPATCHER_AVAILABLE", False)

    with pytest.raises(ConfigError, match="INDEXING_BACKEND=queue is not available"):
        indexing_worker.check_settings(_settings(indexing_backend="queue"))


def test_it_accepts_the_queue_backend_once_the_queue_is_available(monkeypatch) -> None:
    from core.config import indexing_backend

    monkeypatch.setenv("INDEXING_SECRETS_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(indexing_backend, "QUEUE_DISPATCHER_AVAILABLE", True)

    indexing_worker.check_settings(_settings(indexing_backend="queue"))


def test_it_starts_with_both(monkeypatch) -> None:
    monkeypatch.setenv("INDEXING_SECRETS_KEY", Fernet.generate_key().decode())

    indexing_worker.check_settings(_settings())


def test_it_refuses_the_local_whisper_loader(monkeypatch) -> None:
    """It transcribes in a Ray actor, which a queue worker doesn't have."""
    monkeypatch.setenv("INDEXING_SECRETS_KEY", Fernet.generate_key().decode())

    with pytest.raises(ConfigError, match="AUDIOLOADER=OpenAIAudioLoader") as refused:
        indexing_worker.check_settings(_settings(audio="LocalWhisperLoader"))

    # The worker doesn't read the switch: neither value of it would let it start.
    assert "INDEXING_BACKEND" not in refused.value.message


@pytest.mark.asyncio
async def test_main_checks_the_settings_before_it_builds_anything(monkeypatch) -> None:
    from core.config.root import Settings

    settings = Settings()
    assert settings.loader.file_fences != "postgres"
    container = MagicMock()
    monkeypatch.setattr(indexing_worker, "load_config", lambda: settings)
    monkeypatch.setattr(indexing_worker, "MilvusVectorStore", MagicMock())
    monkeypatch.setattr(indexing_worker, "ServiceContainer", container)

    with pytest.raises(ConfigError, match="FILE_FENCES=postgres"):
        await indexing_worker.main(["--lane", "cpu"])

    container.assert_not_called()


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


_STALLED_WORKER = """
import asyncio, sys, time
from unittest.mock import MagicMock
from core.config.root import Settings
from di import indexing_worker
from di.container import ServiceContainer
from services.storage import milvus_store

milvus_store.MilvusClient = MagicMock()
milvus_store.AsyncMilvusClient = MagicMock()
indexing_worker.load_config = lambda: Settings()
indexing_worker.check_settings = lambda _: None
indexing_worker.CONTAINER_SHUTDOWN_TIMEOUT_SECONDS = 0.2
indexing_worker.EXIT_WATCHDOG_SECONDS = 0.5
mode = sys.argv[1]


async def ignore_cancels():
    while True:
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            pass  # a pool close or a callback that won't let go


async def initialize(container):
    if mode == "callback":
        asyncio.get_running_loop().create_task(ignore_cancels())
    raise RuntimeError("stopped")


async def shutdown(container):
    if mode == "pool":
        await ignore_cancels()
    if mode == "thread":
        # A run's chunker, cancelled: its thread goes on, and asyncio.run waits for it on exit.
        asyncio.get_running_loop().create_task(asyncio.to_thread(time.sleep, 60))
        await asyncio.sleep(0)


ServiceContainer.initialize_indexing_worker = initialize
ServiceContainer.shutdown = shutdown
asyncio.run(indexing_worker.main(["--lane", "cpu", "--metrics-port", "0"]))
"""


@pytest.mark.parametrize(
    ("stalled", "said"),
    [
        ("pool", "shutdown outlasted its deadline"),
        ("callback", "shutdown outlasted its deadline"),
        ("thread", "threads outlasted its exit deadline"),
    ],
)
def test_a_worker_whose_shutdown_ignores_its_cancel_still_exits_on_time_watchdog(tmp_path, stalled, said):
    """CodeRabbit on #1614: ``wait_for`` waits for a cancelled shutdown to unwind, and ``asyncio.run`` for every task
    left, then for the threads ``asyncio.to_thread`` started. As a real process: a pool close, a callback, or a
    thread a cancelled run left running can't keep the worker from exiting within its shutdown budget."""
    import os
    import subprocess
    import sys
    import time
    from pathlib import Path

    script = tmp_path / "stalled_worker.py"
    script.write_text(_STALLED_WORKER)
    package = Path(indexing_worker.__file__).resolve().parents[1]
    env = {**os.environ, "PYTHONPATH": str(package)}

    started = time.monotonic()
    result = subprocess.run([sys.executable, str(script), stalled], env=env, capture_output=True, text=True, timeout=60)

    assert time.monotonic() - started < 30, result.stderr[-2000:]
    assert result.returncode == 1, result.stderr[-2000:]
    assert said in result.stderr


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

    class Exited(BaseException):
        pass

    def hard_exit(code: int):
        raise Exited(code)

    monkeypatch.setattr(ServiceContainer, "initialize_indexing_worker", initialize)
    monkeypatch.setattr(ServiceContainer, "shutdown", hangs)
    monkeypatch.setattr(indexing_worker, "_hard_exit", hard_exit)

    with pytest.raises(Exited) as exited:
        await asyncio.wait_for(indexing_worker.main(["--lane", "cpu"]), timeout=5)
    assert exited.value.args == (1,)


def test_the_exit_watchdog_exits_a_process_still_alive_after_its_deadline_watchdog(monkeypatch):
    """With no failure, the exit is a clean one: only a thread outlasted the deadline."""
    import threading

    monkeypatch.setattr(indexing_worker, "EXIT_WATCHDOG_SECONDS", 0.05)
    exited: list[int] = []
    fired = threading.Event()

    def hard_exit(code: int) -> None:
        exited.append(code)
        fired.set()

    monkeypatch.setattr(indexing_worker, "_hard_exit", hard_exit)
    indexing_worker._arm_exit_watchdog(None)

    assert fired.wait(5)
    assert exited == [0]


@pytest.mark.asyncio
async def test_worker_drain_uses_the_configured_vector_write_timeout(monkeypatch):
    from core.config.infrastructure import VectorDBConfig
    from core.config.root import Settings

    settings = Settings(vectordb=VectorDBConfig(collection_name="c", timeout=73))
    monkeypatch.setattr(indexing_worker, "load_config", lambda: settings)
    monkeypatch.setattr(indexing_worker, "check_settings", lambda _: None)
    monkeypatch.setattr(indexing_worker, "MilvusVectorStore", MagicMock())
    container = MagicMock(initialize_indexing_worker=AsyncMock(), shutdown=AsyncMock())
    monkeypatch.setattr(indexing_worker, "ServiceContainer", lambda *args, **kwargs: container)
    monkeypatch.setattr(indexing_worker, "create_indexing_runtime", MagicMock())
    worker = MagicMock()
    worker.return_value.run = AsyncMock()
    monkeypatch.setattr(indexing_worker, "QueueWorker", worker)
    monkeypatch.setattr(asyncio.get_running_loop(), "add_signal_handler", MagicMock())

    await indexing_worker.main(["--lane", "cpu"])

    assert worker.call_args.kwargs["vector_write_timeout"] == 73


@pytest.mark.asyncio
async def test_worker_start_is_bounded_by_the_parse_timeout(monkeypatch):
    """The bound a model load had inside a file's conversion, before the worker started its engines first."""
    from core.config.indexation import LoaderConfig
    from core.config.infrastructure import VectorDBConfig
    from core.config.root import Settings

    settings = Settings(vectordb=VectorDBConfig(collection_name="c"), loader=LoaderConfig(parse_timeout=91))
    monkeypatch.setattr(indexing_worker, "load_config", lambda: settings)
    monkeypatch.setattr(indexing_worker, "check_settings", lambda _: None)
    monkeypatch.setattr(indexing_worker, "MilvusVectorStore", MagicMock())
    container = MagicMock(initialize_indexing_worker=AsyncMock(), shutdown=AsyncMock())
    monkeypatch.setattr(indexing_worker, "ServiceContainer", lambda *args, **kwargs: container)
    monkeypatch.setattr(indexing_worker, "create_indexing_runtime", MagicMock())
    worker = MagicMock()
    worker.return_value.run = AsyncMock()
    monkeypatch.setattr(indexing_worker, "QueueWorker", worker)
    monkeypatch.setattr(asyncio.get_running_loop(), "add_signal_handler", MagicMock())

    await indexing_worker.main(["--lane", "cpu"])

    assert worker.call_args.kwargs["start_timeout"] == 91


@pytest.mark.asyncio
async def test_the_worker_is_built_with_its_gpu_lanes_engine_slots(monkeypatch):
    """A GPU lane claims no more jobs than its engine's slots (#1585), whatever ``--concurrency`` says."""
    from core.config.infrastructure import VectorDBConfig
    from core.config.root import Settings

    settings = Settings(vectordb=VectorDBConfig(collection_name="c"))
    monkeypatch.setattr(indexing_worker, "load_config", lambda: settings)
    monkeypatch.setattr(indexing_worker, "check_settings", lambda _: None)
    monkeypatch.setattr(indexing_worker, "MilvusVectorStore", MagicMock())
    container = MagicMock(initialize_indexing_worker=AsyncMock(), shutdown=AsyncMock())
    monkeypatch.setattr(indexing_worker, "ServiceContainer", lambda *args, **kwargs: container)
    runtime = MagicMock()
    runtime.capacity = lambda lane: {"gpu-marker": 2}.get(lane)
    monkeypatch.setattr(indexing_worker, "create_indexing_runtime", lambda _container: runtime)
    worker = MagicMock()
    worker.return_value.run = AsyncMock()
    monkeypatch.setattr(indexing_worker, "QueueWorker", worker)
    monkeypatch.setattr(asyncio.get_running_loop(), "add_signal_handler", MagicMock())

    await indexing_worker.main(["--lane", "cpu", "--lane", "gpu-marker", "--concurrency", "4"])

    assert worker.call_args.kwargs["runtime"] is runtime
    assert worker.call_args.kwargs["lane_concurrency"] == {"gpu-marker": 2}


@pytest.mark.asyncio
async def test_the_worker_installs_the_concurrency_limiter_before_it_builds_the_container(monkeypatch):
    """The services the container builds (the parser dispatcher, the summarizer) find the limiter."""
    from core.config.root import Settings
    from services.inference import runtime

    monkeypatch.setattr(indexing_worker, "load_config", lambda: Settings())
    monkeypatch.setattr(indexing_worker, "check_settings", lambda _: None)
    monkeypatch.setattr(indexing_worker, "MilvusVectorStore", MagicMock())
    container = MagicMock(initialize_indexing_worker=AsyncMock(), shutdown=AsyncMock())
    seen: list[object] = []

    def build_container(*args, **kwargs):
        seen.append(runtime.concurrency_limiter())
        return container

    monkeypatch.setattr(indexing_worker, "ServiceContainer", build_container)
    monkeypatch.setattr(indexing_worker, "create_indexing_runtime", MagicMock())
    worker = MagicMock()
    worker.return_value.run = AsyncMock()
    monkeypatch.setattr(indexing_worker, "QueueWorker", worker)
    monkeypatch.setattr(asyncio.get_running_loop(), "add_signal_handler", MagicMock())

    await indexing_worker.main(["--lane", "cpu"])

    assert len(seen) == 1 and seen[0] is not None


def test_the_vector_write_wait_is_capped_for_the_stop_budget():
    from di.indexing_worker import _vector_write_wait
    from services.workers.indexing_worker import MAX_VECTOR_WRITE_WAIT_SECONDS

    assert _vector_write_wait(73) == 73
    assert _vector_write_wait(MAX_VECTOR_WRITE_WAIT_SECONDS * 5) == MAX_VECTOR_WRITE_WAIT_SECONDS


def test_the_default_vdb_timeout_fits_the_vector_write_cap():
    from core.config.infrastructure import VectorDBConfig
    from services.workers.indexing_worker import MAX_VECTOR_WRITE_WAIT_SECONDS

    assert VectorDBConfig.model_fields["timeout"].default <= MAX_VECTOR_WRITE_WAIT_SECONDS


def test_each_gpu_lane_runs_its_engine_s_slots_and_the_others_the_cli_concurrency():
    from di.indexing_worker import lane_concurrency

    class _Runtime:
        def capacity(self, lane):
            return {"gpu-marker": 2, "gpu-docling": 1}.get(lane)

    assert lane_concurrency(_Runtime(), ["cpu", "gpu-marker", "gpu-docling", "remote"]) == {
        "gpu-marker": 2,
        "gpu-docling": 1,
    }
    assert lane_concurrency(_Runtime(), ["cpu"]) == {}
