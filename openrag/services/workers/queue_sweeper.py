"""The Postgres queue's sweeper (IDX_03B_SPEC T8 and section 5).

Runs in every API process (and, from 3c, in every queue worker), one round at
a time across the cluster: the repository takes a transaction-level advisory
lock per round, and a process that finds it taken skips. The API is always up
while workers can scale to zero, so an expired lease still goes back to the
queue with no worker running.

The poison callbacks of a round are sent after its transaction commits, outside
the lock, each in its own task: a slow or dead callback target can't hold the
lock or delay the next round (R22). So are the chunk removals of jobs that ended
with no later run (section 4): the settle records them, and the sweeper retries
each until Milvus confirms it, one removal task at a time. Only the process that
won a round's lock starts its removals, so each pending job is removed by one
process per round, not by every API process. A removal still running when
another process wins the next round can overlap it; a Milvus delete is
idempotent, so the overlap costs a call, nothing more.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from core.models.catalog import DocumentStatus
from core.observability.ray_metrics import initialize_ingest_counters, record_document_terminal
from core.ports.job_repo import JobRepository, QueueSweepResult
from core.utils.logging import get_logger
from services.workers.ray_failure_callbacks import send_ray_failure_callbacks
from services.workers.stages.store import remove_job_vectors

logger = get_logger()

#: Seconds between rounds (IDX_03B_SPEC section 7).
SWEEP_INTERVAL_SECONDS = 15.0

#: What a Ray task left behind by a switch to the queue fails with.
ABANDONED_RAY_JOB_ERROR = (
    "The indexing backend was switched from Ray to the queue before this task finished, so it was not completed."
)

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
        vector_store: Any = None,
        abandoned_ray_grace_seconds: float | None = None,
    ) -> None:
        if interval_seconds <= 0:
            raise ValueError("The sweeper interval must be positive.")
        self._repository = repository
        self._interval_seconds = interval_seconds
        self._batch_size = batch_size
        self._sender = callback_sender or _default_sender()
        self._sends: set[asyncio.Task[Any]] = set()
        self._vector_store = vector_store
        self._removal: asyncio.Task[int] | None = None
        # Set only with ``INDEXING_BACKEND=queue``: no Ray tracker runs then, so
        # a Ray task a switch left unfinished has no one to settle it.
        self._abandoned_ray_grace = abandoned_ray_grace_seconds
        self._ray_callbacks: asyncio.Task[int] | None = None
        # Set by drain: the Ray callbacks in flight finish, no new batch starts.
        self._draining = False

    async def run_once(self) -> QueueSweepResult:
        """One round. Its callbacks are scheduled, not awaited."""
        result = await self._repository.sweep_queue(batch_size=self._batch_size)
        for job_id in result.poisoned:
            task = asyncio.create_task(self._send(job_id), name=f"queue-callback-{job_id}")
            self._sends.add(task)
            task.add_done_callback(self._sends.discard)
        # The jobs the round ended, once its transaction committed: no worker
        # reports these.
        for _ in result.poisoned:
            record_document_terminal(DocumentStatus.FAILED.value)
        for _ in range(result.cancelled):
            record_document_terminal(DocumentStatus.CANCELLED.value)
        if self._vector_store is not None and result.lock_acquired and (self._removal is None or self._removal.done()):
            self._removal = asyncio.create_task(self.remove_pending_vectors(), name="queue-vector-removal")
        if result.lock_acquired and (result.reclaimed or result.sent_solo or result.poisoned or result.cancelled):
            logger.info(
                "Queue sweeper reclaimed expired leases",
                reclaimed=result.reclaimed,
                sent_solo=result.sent_solo,
                poisoned=len(result.poisoned),
                cancelled=result.cancelled,
            )
        await self._fail_abandoned_ray_jobs()
        return result

    async def _fail_abandoned_ray_jobs(self) -> None:
        """After the round's callbacks are scheduled: the round has committed, and an error here
        must not cost those jobs their callback (the next round never returns them)."""
        if self._abandoned_ray_grace is None:
            return
        try:
            abandoned = await self._repository.fail_abandoned_ray_jobs(
                error=ABANDONED_RAY_JOB_ERROR,
                before=datetime.now(UTC) - timedelta(seconds=self._abandoned_ray_grace),
                limit=self._batch_size,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - tried again next round
            logger.warning(
                "Ray tasks left by a switch to the queue not failed; will retry", error_type=type(exc).__name__
            )
            return
        for _ in range(abandoned):
            record_document_terminal(DocumentStatus.FAILED.value)
        if abandoned:
            logger.warning("Failed Ray tasks left unfinished by a switch to the queue", failed=abandoned)
        # Every round on the queue whose fail statement ran, not only one that
        # failed a task: a process that died between failing tasks and sending
        # their callbacks leaves them due.
        # Scheduled, not awaited, like the poison callbacks; one sender at a time.
        if not self._draining and (self._ray_callbacks is None or self._ray_callbacks.done()):
            self._ray_callbacks = asyncio.create_task(
                send_ray_failure_callbacks(self._repository, self._sender, stopping=lambda: self._draining),
                name="ray-failure-callbacks",
            )

    async def remove_pending_vectors(self) -> int:
        """Remove the chunks of ended jobs the settle recorded; returns how many jobs are done.

        A removal that fails keeps its record for the next round. Every chunk
        of the job goes: it has ended, uncommitted, and no later run uses its
        task id. With no collection yet, there is nothing to remove.
        """
        if self._vector_store is None:
            return 0
        done = 0
        for job_id, partition, file_id in await self._repository.pending_vector_removals(limit=self._batch_size):
            try:
                await remove_job_vectors(self._vector_store, partition=partition, file_id=file_id, job_id=job_id)
            except Exception as exc:  # noqa: BLE001 - kept for the next round
                logger.warning(
                    "Queue job's chunks not removed yet; will retry", job_id=job_id, error_type=type(exc).__name__
                )
                continue
            done += await self._repository.complete_vector_removal(job_id)
        return done

    async def _send(self, job_id: str) -> None:
        try:
            await send_queue_callback(self._repository, job_id, self._sender)
        except Exception as exc:  # noqa: BLE001 - the hourly token sweep gives up on it
            logger.warning("Queue callback was not sent", job_id=job_id, error_type=type(exc).__name__)

    async def run_forever(self) -> None:
        # A poison this process counts must not be its series' first sample.
        initialize_ingest_counters()
        while True:
            try:
                await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - resume once Postgres is back
                logger.warning("Queue sweeper round failed; will retry", error_type=type(exc).__name__)
            await asyncio.sleep(self._interval_seconds)

    async def drain(self) -> None:
        """Wait for the callbacks and the chunk removal still in flight.

        The Ray tasks' callbacks finish the batch they claimed, and claim no
        other: the rest stays due for the next process.
        """
        self._draining = True
        pending = [
            *self._sends,
            *(task for task in (self._removal, self._ray_callbacks) if task is not None),
        ]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
