"""The Postgres queue's sweeper (IDX_03B_SPEC T8 and section 5).

Runs in every API process (and, from 3c, in every queue worker), one round at
a time across the cluster: the repository takes a transaction-level advisory
lock per round, and a process that finds it taken skips. The API is always up
while workers can scale to zero, so an expired lease still goes back to the
queue with no worker running.

The poison callbacks of a round are sent after its transaction commits, outside
the lock, each in its own task: a slow or dead callback target can't hold the
lock or delay the next round (R22).
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from core.ports.job_repo import JobRepository, QueueSweepResult
from core.utils.logging import get_logger

logger = get_logger()

#: Seconds between rounds (IDX_03B_SPEC section 7).
SWEEP_INTERVAL_SECONDS = 15.0

CallbackSender = Callable[..., Awaitable[None]]


async def send_queue_callback(repository: JobRepository, job_id: str, sender: CallbackSender) -> bool:
    """Send a settled queue job's callback once, then clear its token, sent or not.

    ``sender`` is :func:`~services.workers.indexing_callback.send_indexing_callback`
    (one attempt, a 5 s deadline, never raises). ``False`` when the job owes
    no callback (none was asked for, or it was already sent or given up on).
    """
    target = await repository.get_queue_callback(job_id)
    if target is None:
        return False
    try:
        await sender(
            target.callback_url,
            target.partition,
            target.file_id,
            target.status,
            metadata=target.metadata,
            callback_token=target.callback_token,
            failure=target.failure,
        )
    finally:
        await repository.clear_queue_callback_token(job_id)
    return True


def _default_sender() -> CallbackSender:
    from services.workers.indexing_callback import send_indexing_callback

    return send_indexing_callback


class QueueSweeper:
    """Run :meth:`JobRepository.sweep_queue` on an interval and send its poison callbacks."""

    def __init__(
        self,
        repository: JobRepository,
        *,
        interval_seconds: float = SWEEP_INTERVAL_SECONDS,
        batch_size: int = 100,
        callback_sender: CallbackSender | None = None,
    ) -> None:
        if interval_seconds <= 0:
            raise ValueError("The sweeper interval must be positive.")
        self._repository = repository
        self._interval_seconds = interval_seconds
        self._batch_size = batch_size
        self._sender = callback_sender or _default_sender()
        self._sends: set[asyncio.Task[Any]] = set()

    async def run_once(self) -> QueueSweepResult:
        """One round. Its callbacks are scheduled, not awaited."""
        result = await self._repository.sweep_queue(batch_size=self._batch_size)
        for job_id in result.poisoned:
            task = asyncio.create_task(self._send(job_id), name=f"queue-callback-{job_id}")
            self._sends.add(task)
            task.add_done_callback(self._sends.discard)
        if result.lock_acquired and (result.reclaimed or result.sent_solo or result.poisoned or result.cancelled):
            logger.info(
                "Queue sweeper reclaimed expired leases",
                reclaimed=result.reclaimed,
                sent_solo=result.sent_solo,
                poisoned=len(result.poisoned),
                cancelled=result.cancelled,
            )
        return result

    async def _send(self, job_id: str) -> None:
        try:
            await send_queue_callback(self._repository, job_id, self._sender)
        except Exception as exc:  # noqa: BLE001 - the hourly token sweep gives up on it
            logger.warning("Queue callback was not sent", job_id=job_id, error_type=type(exc).__name__)

    async def run_forever(self) -> None:
        while True:
            try:
                await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - resume once Postgres is back
                logger.warning("Queue sweeper round failed; will retry", error_type=type(exc).__name__)
            await asyncio.sleep(self._interval_seconds)

    async def drain(self) -> None:
        """Wait for the callbacks still in flight (each has its own deadline)."""
        if self._sends:
            await asyncio.gather(*list(self._sends), return_exceptions=True)
