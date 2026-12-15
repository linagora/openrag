"""A queue worker process: ``python -m di.indexing_worker --lane cpu``.

Same image and settings as the API. The process builds the API's service
container without Ray, opens what indexing reads, starts the queue's sweeper,
and runs a :class:`~services.workers.indexing_worker.QueueWorker` on the given
lanes until SIGTERM or SIGINT, then drains.

It lives in ``di`` because it composes the container; the loop itself is
``services.workers.indexing_worker``.
"""

from __future__ import annotations

import argparse
import asyncio
import math
import signal
from collections.abc import Awaitable, Callable, Sequence
from typing import TYPE_CHECKING, get_args

from core.config import load_config
from core.models.catalog import QueueLane
from core.ports.job_repo import JobRepository
from core.utils.exceptions import ConfigError
from core.utils.logging import get_logger
from di.container import ServiceContainer
from di.indexing_runtime import create_indexing_runtime
from services.persistence.queue_callback import queue_callback_cipher
from services.storage.milvus_store import MilvusVectorStore
from services.workers.indexing_worker import QueueWorker

if TYPE_CHECKING:
    from core.config.root import Settings

logger = get_logger()

#: How long the container's shutdown may take once the worker has stopped:
#: the sweeper's drain, then the pools' close, which waits for every
#: connection still checked out. Past it the process exits anyway, and the
#: connections close with it.
CONTAINER_SHUTDOWN_TIMEOUT_SECONDS = 20.0

LANES: tuple[str, ...] = get_args(QueueLane)


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m di.indexing_worker", description=__doc__.splitlines()[0])
    parser.add_argument(
        "--lane",
        action="append",
        choices=LANES,
        required=True,
        help="A lane to claim jobs from; repeat it for several.",
    )
    parser.add_argument("--concurrency", type=int, default=4, help="How many jobs run at once (default 4).")
    parser.add_argument(
        "--shutdown-grace",
        type=float,
        default=25.0,
        help="Seconds the running jobs get to finish after SIGTERM before they are given back (default 25).",
    )
    args = parser.parse_args(argv)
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
    """
    return settings.model_copy(update={"rdb": settings.rdb.model_copy(update={"run_migrations": False})})


def check_settings(settings: Settings) -> None:
    """What a queue worker refuses to start without."""
    if settings.loader.file_fences != "postgres":
        raise ConfigError("A queue worker needs FILE_FENCES=postgres: a queue job holds its file's fence.")
    # The worker sends the callbacks of the jobs it settles, and its sweeper
    # those of the jobs it poisons: both decrypt the client's token.
    queue_callback_cipher()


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


async def main(argv: Sequence[str] | None = None) -> None:
    args = parse_args(argv)
    settings = worker_settings(load_config())
    check_settings(settings)
    # The queue owns backoff. Waiting for SDK retries here would hold a worker slot.
    container = ServiceContainer(settings, vector_store=MilvusVectorStore(settings.vectordb, retry_on_rate_limit=False))
    try:
        await container.initialize_indexing_worker()
        worker = QueueWorker(
            runtime=create_indexing_runtime(container),
            job_repo=container.job_repo,
            document_repo=container.document_repo,
            vector_store=container.vector_store,
            lanes=args.lane,
            concurrency=args.concurrency,
            open_heartbeat_repository=heartbeat_repository_opener(settings),
            shutdown_grace_seconds=args.shutdown_grace,
        )
        loop = asyncio.get_running_loop()
        for signum in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(signum, worker.request_shutdown)
        await worker.run()
    finally:
        try:
            await asyncio.wait_for(container.shutdown(), CONTAINER_SHUTDOWN_TIMEOUT_SECONDS)
        except TimeoutError:
            logger.warning("The worker's shutdown outlasted its deadline; exiting with connections still open")


if __name__ == "__main__":
    asyncio.run(main())
