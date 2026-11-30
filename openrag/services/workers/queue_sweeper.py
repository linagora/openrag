"""Periodic, cluster-elected recovery for durable indexing queue jobs."""

from __future__ import annotations

import asyncio
from collections.abc import Callable

from core.ports.job_repo import JobRepository, QueueSweepResult
from core.utils.logging import get_logger

logger = get_logger()


class QueueSweeper:
    """Run bounded queue recovery from any API or worker process.

    PostgreSQL's transaction advisory lock elects one process for each round.
    API processes keep recovery available when the worker pool is scaled to
    zero, while the detached task tracker runs the same sweeper on workers.
    """

    def __init__(
        self,
        job_repo: JobRepository,
        *,
        interval_seconds: float = 30.0,
        batch_size: int = 100,
        retention_seconds: int = 30 * 24 * 60 * 60,
        sleep: Callable[[float], object] = asyncio.sleep,
    ) -> None:
        if interval_seconds <= 0 or batch_size < 1 or retention_seconds < 0:
            raise ValueError("Invalid queue sweeper interval, batch size, or retention window.")
        self._job_repo = job_repo
        self._interval_seconds = interval_seconds
        self._batch_size = batch_size
        self._retention_seconds = retention_seconds
        self._sleep = sleep
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="indexing-queue-sweeper")

    async def close(self) -> None:
        task, self._task = self._task, None
        if task is None:
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    async def run_once(self) -> QueueSweepResult:
        """Run one sweep round, usable by tests and worker health hooks."""
        return await self._job_repo.sweep_queue_jobs(
            batch_size=self._batch_size,
            retention_seconds=self._retention_seconds,
        )

    async def _run(self) -> None:
        while True:
            try:
                result = await self.run_once()
                if result.lock_acquired and any(
                    (result.requeued, result.poisoned, result.cancelled, result.released_slots, result.purged)
                ):
                    logger.info(
                        "Recovered indexing queue resources",
                        requeued=result.requeued,
                        poisoned=result.poisoned,
                        cancelled=result.cancelled,
                        released_slots=result.released_slots,
                        purged=result.purged,
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - recovery must not stop API readiness
                logger.warning("Indexing queue sweep failed; it will retry on the next round", error=str(exc))
            await self._sleep(self._interval_seconds)
