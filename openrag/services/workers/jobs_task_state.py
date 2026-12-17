"""The queue's task state: the claimed attempt's row in ``jobs``."""

from __future__ import annotations

from contextlib import AbstractAsyncContextManager

from core.models.catalog import DocumentStatus
from core.ports.job_repo import JobRepository
from core.ports.task_state import TaskCompletion, TaskRef, TaskStatePort
from core.utils.failure_kind import Failure

#: ``fail_job`` outcomes that end the job FAILED: the client is told. The
#: others (``requeued``, ``cancelled``, ``stale``) don't end it with this run.
_ENDED = frozenset({"failed", "poisoned", "budget_exhausted"})


def _token(task: TaskRef) -> tuple[int, str]:
    if task.attempt is None or not task.lease_owner:
        raise ValueError(f"Queue task {task.task_id} has no fencing token: a claimed attempt carries one.")
    return task.attempt, task.lease_owner


class JobsTaskState(TaskStatePort):
    """``TaskStatePort`` over the ``jobs`` row a queue worker claimed.

    Every call carries the attempt's fencing token (``TaskRef.attempt`` and
    ``lease_owner``, set from the claim), so the adapter keeps nothing per job
    and a stale attempt's report changes nothing:

    - ``start``: the claim already made the job ``SERIALIZING``. A renewal of
      its lease checks it is still this attempt's; one with a cancel
      requested ends ``CANCELLED`` here, before any work.
    - ``complete``: ``settle_job(COMPLETED)``, with the degraded stages.
    - ``fail``: ``fail_job`` with the classified failure, which decides between
      a retry, a final failure and poison; only a final failure has the error
      callback sent.

    The heartbeat that keeps a running attempt's lease is the worker's, not
    this adapter's.
    """

    def __init__(self, job_repo: JobRepository, *, lease_seconds: int) -> None:
        self._jobs = job_repo
        self._lease_seconds = lease_seconds

    def vector_write_guard(self, task: TaskRef) -> AbstractAsyncContextManager[None]:
        attempt, owner = _token(task)
        if task.file_id is None:
            raise ValueError("A queue vector write requires a file ID.")
        return self._jobs.vector_write_guard(
            partition=task.partition, file_id=task.file_id, job_id=task.task_id, attempt=attempt, owner=owner
        )

    async def start(self, task: TaskRef) -> bool:
        attempt, owner = _token(task)
        renewed = await self._jobs.heartbeat_jobs(
            claims=[(task.task_id, attempt)], owner=owner, lease_seconds=self._lease_seconds
        )
        if task.task_id not in renewed:
            # No longer this attempt's: reclaimed, or ended by someone else.
            return False
        if renewed[task.task_id]:
            # Cancelled while it waited for this worker: nothing ran, so it
            # ends now. A committed job ("committed") is never cancelled; it
            # can't be waiting to start.
            await self._jobs.settle_job(
                job_id=task.task_id, attempt=attempt, owner=owner, status=DocumentStatus.CANCELLED
            )
            return False
        return True

    async def complete(self, task: TaskRef, degraded_stages: list[str]) -> TaskCompletion:
        attempt, owner = _token(task)
        outcome = await self._jobs.settle_job(
            job_id=task.task_id,
            attempt=attempt,
            owner=owner,
            status=DocumentStatus.COMPLETED,
            degraded_stages=degraded_stages,
        )
        # "stale": the attempt lost its lease after its commit, and the job is
        # someone else's to finish; this run says nothing.
        return "completed" if outcome == "settled" else "cancelled"

    async def fail(self, task: TaskRef, failure: Failure, traceback_text: str, error_reason: str) -> bool:
        attempt, owner = _token(task)
        outcome = await self._jobs.fail_job(
            job_id=task.task_id,
            attempt=attempt,
            owner=owner,
            error=traceback_text,
            error_reason=error_reason,
            failure=failure,
        )
        return outcome in _ENDED


__all__ = ["JobsTaskState"]
