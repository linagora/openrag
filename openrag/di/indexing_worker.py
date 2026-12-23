"""A queue worker process: ``python -m di.indexing_worker --lane cpu``.

Same image and settings as the API. The process builds the API's service
container without Ray, opens what indexing reads, starts the queue's sweeper,
and runs a :class:`~services.workers.indexing_worker.QueueWorker` on the given
lanes until SIGTERM or SIGINT, then drains. Its metrics are served on
``--metrics-port`` (``core.observability.metrics_server``).

It lives in ``di`` because it composes the container; the loop itself is
``services.workers.indexing_worker``.
"""

from __future__ import annotations

import argparse
import asyncio
import math
import os
import signal
import threading
from collections.abc import Awaitable, Callable, Sequence
from typing import TYPE_CHECKING, NoReturn, get_args

from core.config import indexing_backend, load_config
from core.config.indexing_backend import local_whisper_formats
from core.models.catalog import QueueLane
from core.observability.metrics_server import MetricsServer, start_metrics_server
from core.ports.job_repo import JobRepository
from core.utils.exceptions import ConfigError
from core.utils.logging import get_logger
from di.container import ServiceContainer
from di.indexing_runtime import create_indexing_runtime
from services.inference.runtime import use_concurrency_limiter
from services.persistence.queue_callback import queue_callback_cipher
from services.storage.milvus_store import MilvusVectorStore
from services.workers.indexing_worker import MAX_VECTOR_WRITE_WAIT_SECONDS, QueueWorker

if TYPE_CHECKING:
    from core.config.root import Settings
    from services.workers.indexer_pool import IndexingRuntime

logger = get_logger()

#: How long the container's shutdown may take once the worker has stopped:
#: the sweeper's drain, then the pools' close, which waits for every
#: connection still checked out. Past it the process exits anyway, and the
#: connections close with it.
CONTAINER_SHUTDOWN_TIMEOUT_SECONDS = 20.0
#: How long the process may take to exit once its tasks are done: ``asyncio.run``
#: still waits for the threads ``asyncio.to_thread`` started (a chunker, a file
#: read), which a cancel doesn't stop, for up to 300 s.
EXIT_WATCHDOG_SECONDS = 5.0

LANES: tuple[str, ...] = get_args(QueueLane)
#: Where the worker serves ``/metrics`` by default: the port Prometheus
#: exporters conventionally take. Never published by the deployments.
DEFAULT_METRICS_PORT = 9464


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m di.indexing_worker", description=__doc__.splitlines()[0])
    parser.add_argument(
        "--lane",
        action="append",
        choices=LANES,
        required=True,
        help="A lane to claim jobs from; repeat it for several.",
    )
    parser.add_argument(
        "--concurrency",
        type=int,
        default=4,
        help=(
            "How many jobs of each lane without an engine of its own (cpu, remote) run at once (default 4). "
            "A GPU lane runs as many as its engine has slots (MARKER_MAX_PROCESSES, DOCLING_MAX_TASKS_PER_WORKER)."
        ),
    )
    parser.add_argument(
        "--shutdown-grace",
        type=float,
        default=25.0,
        help="Seconds the running jobs get to finish after SIGTERM before they are given back (default 25).",
    )
    parser.add_argument(
        "--metrics-port",
        type=int,
        default=DEFAULT_METRICS_PORT,
        help=f"The port /metrics is served on, behind METRICS_TOKEN (default {DEFAULT_METRICS_PORT}); 0 serves none.",
    )
    args = parser.parse_args(argv)
    if not 0 <= args.metrics_port <= 65535:
        parser.error("--metrics-port must be a port number, or 0 to serve none")
    if args.concurrency < 1:
        parser.error("--concurrency must be at least 1")
    # inf would never cut the drain off, and nan compares false to everything.
    if not math.isfinite(args.shutdown_grace) or args.shutdown_grace < 0:
        parser.error("--shutdown-grace must be a finite number of seconds, 0 or more")
    args.lane = list(dict.fromkeys(args.lane))
    return args


def worker_settings(settings: Settings) -> Settings:
    """The API's settings, but the schema left to the API.

    Started together (``--profile queue up``), both would run ``alembic upgrade
    head`` at once on an upgrade. Until the API has migrated, a worker's claims
    and sweeps fail, are logged and are tried again.

    A pool too small for the vector write guard is refused here, before the
    worker claims anything: each write would raise, and fail its job for good.
    """
    from services.persistence.job_repo import MIN_VECTOR_WRITE_POOL_SIZE

    if settings.rdb.pool_max_size < MIN_VECTOR_WRITE_POOL_SIZE:
        raise ConfigError(
            f"A queue worker needs POSTGRES_POOL_MAX_SIZE of at least {MIN_VECTOR_WRITE_POOL_SIZE}: "
            "each vector write holds a connection, and claims and reports need another."
        )
    return settings.model_copy(update={"rdb": settings.rdb.model_copy(update={"run_migrations": False})})


def check_settings(settings: Settings) -> None:
    """What a queue worker refuses to start without."""
    if settings.loader.file_fences != "postgres":
        raise ConfigError("A queue worker needs FILE_FENCES=postgres: a queue job holds its file's fence.")
    if settings.loader.indexing_backend == "queue" and not indexing_backend.QUEUE_DISPATCHER_AVAILABLE:
        # Its sweeper would fail the Ray tasks of an API still on Ray (a task's
        # row only moves with its status), while nothing can serve a queue yet.
        raise ConfigError(
            "INDEXING_BACKEND=queue is not available yet: a worker started with it would fail the Ray tasks "
            "of an API on the Ray backend. Unset it, or use INDEXING_BACKEND=ray."
        )
    if local_whisper := local_whisper_formats(settings):
        raise ConfigError(
            f"A queue worker can't use LocalWhisperLoader, the loader of {', '.join(local_whisper)} (AUDIOLOADER, or "
            "loader.file_loaders in the config file): it transcribes on Ray, which a worker never has. "
            "Set AUDIOLOADER=OpenAIAudioLoader on the worker, with a speech-to-text endpoint."
        )
    # The worker sends the callbacks of the jobs it settles, and its sweeper
    # those of the jobs it poisons: both decrypt the client's token.
    queue_callback_cipher()


def _vector_write_wait(timeout: float) -> float:
    """The drain's wait for a stopped run's vector write: ``VDB_TIMEOUT``, capped for the stop budget."""
    if timeout > MAX_VECTOR_WRITE_WAIT_SECONDS:
        logger.warning(
            "VDB_TIMEOUT is above what a stop waits for a vector write; a write still running then is abandoned",
            vdb_timeout=timeout,
            stop_waits_seconds=MAX_VECTOR_WRITE_WAIT_SECONDS,
        )
        return MAX_VECTOR_WRITE_WAIT_SECONDS
    return timeout


def lane_concurrency(runtime: IndexingRuntime, lanes: Sequence[str]) -> dict[str, int]:
    """How many jobs each lane with an engine of its own runs at once: its engine's slots."""
    limits: dict[str, int] = {}
    for lane in lanes:
        capacity = runtime.capacity(lane)
        if capacity is not None:
            limits[lane] = capacity
    return limits


def heartbeat_repository_opener(
    settings: Settings,
) -> Callable[[], Awaitable[tuple[JobRepository, Callable[[], Awaitable[None]]]]]:
    """The heartbeat's own job repository, on a one-connection pool of its thread's loop."""

    async def open_repository() -> tuple[JobRepository, Callable[[], Awaitable[None]]]:
        from services.persistence.connection import ConnectionManager
        from services.persistence.job_repo import PgJobRepository
        from services.storage.postgres_store import catalog_rdb_config

        rdb = catalog_rdb_config(settings).model_copy(
            update={"pool_min_size": 1, "pool_max_size": 1, "auto_create_database": False}
        )
        connections = ConnectionManager(rdb)
        await connections.initialize()
        return PgJobRepository(lambda: connections.pool), connections.shutdown

    return open_repository


def serve_metrics(port: int, settings: Settings) -> MetricsServer | None:
    """Serve this worker's ``/metrics``, or say why not; a worker never stops for its metrics."""
    if port == 0:
        return None
    server = settings.server
    if server.metrics_token is None:
        if server.metrics_allow_unauthenticated:
            logger.warning("The worker's /metrics is open to anyone reaching its port", port=port)
        else:
            logger.warning(
                "The worker's /metrics answers 403: set METRICS_TOKEN, or METRICS_ALLOW_UNAUTHENTICATED=true",
                port=port,
            )
    try:
        return start_metrics_server(port, server)
    except Exception as exc:  # noqa: BLE001 - a port taken, or anything else: the worker runs without it
        logger.error("The worker's /metrics is not served", port=port, error=str(exc) or type(exc).__name__)
        return None


async def main(argv: Sequence[str] | None = None) -> None:
    args = parse_args(argv)
    settings = worker_settings(load_config())
    check_settings(settings)
    # Before the container: every service it builds that takes inference
    # permits (the parser dispatcher, the chat summarizer) then finds the limiter.
    use_concurrency_limiter(settings)
    # The queue owns backoff. Waiting for SDK retries here would hold a worker slot.
    container = ServiceContainer(settings, vector_store=MilvusVectorStore(settings.vectordb, retry_on_rate_limit=False))
    metrics = serve_metrics(args.metrics_port, settings)
    failure: BaseException | None = None
    try:
        await container.initialize_indexing_worker()
        runtime = create_indexing_runtime(container)
        worker = QueueWorker(
            runtime=runtime,
            job_repo=container.job_repo,
            document_repo=container.document_repo,
            vector_store=container.vector_store,
            lanes=args.lane,
            concurrency=args.concurrency,
            lane_concurrency=lane_concurrency(runtime, args.lane),
            open_heartbeat_repository=heartbeat_repository_opener(settings),
            shutdown_grace_seconds=args.shutdown_grace,
            vector_write_timeout=_vector_write_wait(settings.vectordb.timeout),
            # The bound a model load had inside a file's conversion, before a
            # worker started its engines ahead of the first claim.
            start_timeout=settings.loader.parse_timeout,
        )
        loop = asyncio.get_running_loop()
        for signum in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(signum, worker.request_shutdown)
        await worker.run()
    except BaseException as exc:
        failure = exc
        raise
    finally:
        if metrics is not None:
            # Before the container's shutdown, which may end the process at once.
            await asyncio.to_thread(metrics.stop)
        await _shut_down_within_deadline(container, failure)


#: Leaves the process at once, skipping what ``asyncio.run`` would still wait
#: for. Replaced in tests.
_hard_exit: Callable[[int], NoReturn] = os._exit


async def _shut_down_within_deadline(container: ServiceContainer, failure: BaseException | None) -> None:
    """Shut the container down, then leave no task behind, within a hard deadline.

    ``asyncio.wait_for`` would still wait for a cancelled shutdown to unwind,
    and ``asyncio.run`` waits for every task left when ``main`` returns: a
    pool close or a callback that ignores its cancel would hold the process
    until SIGKILL. So the shutdown gets ``CONTAINER_SHUTDOWN_TIMEOUT_SECONDS``,
    the tasks still left then get 1 s once cancelled, and past that the
    process exits at once: every lease is given back by then, or left to
    expire for the sweeper, and the connections close with the process.
    Once the tasks are done, a watchdog thread still exits the process
    ``EXIT_WATCHDOG_SECONDS`` later: a thread a cancelled run left running
    would otherwise hold ``asyncio.run``'s exit.
    """
    shutdown = asyncio.ensure_future(container.shutdown())
    done, _ = await asyncio.wait({shutdown}, timeout=CONTAINER_SHUTDOWN_TIMEOUT_SECONDS)
    stuck = not done
    if not stuck:
        shutdown.exception()  # read: a failed shutdown is logged by the container
        current = asyncio.current_task()
        left = {task for task in asyncio.all_tasks() if task is not current and not task.done()}
        for task in left:
            task.cancel()
        if left:
            _, still = await asyncio.wait(left, timeout=1.0)
            stuck = bool(still)
    if stuck:
        if failure is not None:
            logger.opt(exception=failure).error("The queue worker stopped on an error")
        logger.warning("The worker's shutdown outlasted its deadline; exiting with connections still open")
        _hard_exit(1)
    _arm_exit_watchdog(failure)


def _arm_exit_watchdog(failure: BaseException | None) -> None:
    """Exit the process if it is still alive ``EXIT_WATCHDOG_SECONDS`` from now.

    A daemon thread: a process that exits sooner takes it along.
    """

    def expire() -> None:
        if failure is not None:
            logger.opt(exception=failure).error("The queue worker stopped on an error")
        logger.warning("The worker's threads outlasted its exit deadline; exiting while they run")
        _hard_exit(1 if failure is not None else 0)

    watchdog = threading.Timer(EXIT_WATCHDOG_SECONDS, expire)
    watchdog.daemon = True
    watchdog.start()


if __name__ == "__main__":
    asyncio.run(main())
