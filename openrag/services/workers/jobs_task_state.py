"""The queue's task state: the claimed attempt's row in ``jobs``."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from typing import TypeVar

from core.models.catalog import DocumentStatus
from core.ports.job_repo import JobRepository
from core.ports.task_state import TaskCompletion, TaskRef, TaskStatePort
from core.utils.failure_kind import Failure

_T = TypeVar("_T")

#: How long a stop waits for a terminal report already in flight, its wait
#: for a pool connection included (the database's command timeout doesn't
#: bound that), before it abandons it: a shutdown stays bounded even with the
#: pool exhausted. Within the worker's stop budget.
REPORT_WAIT_SECONDS = 30.0

#: ``fail_job`` outcomes that end the job FAILED: the client is told. The
#: others don't: ``cancelled`` ends it with no callback, ``requeued`` and
#: ``stale`` don't end it with this run.
_ENDED = frozenset({"failed", "poisoned", "budget_exhausted"})
#: How each ``fail_job`` outcome that ends the job ends it.
_FAIL_ENDS = dict.fromkeys(_ENDED, DocumentStatus.FAILED) | {"cancelled": DocumentStatus.CANCELLED}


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
    this adapter's. ``on_report`` is called as a settle or a failure is sent,
    and ``on_end`` once one ended the job, with how: what the worker's
    callback and upload settlement follow, from the outcome itself rather than
    a later read of the row.
    """

    def __init__(
        self,
        job_repo: JobRepository,
        *,
        lease_seconds: int,
        on_report: Callable[[TaskRef], None] | None = None,
        on_end: Callable[[TaskRef, DocumentStatus], None] | None = None,
    ) -> None:
        self._jobs = job_repo
        self._lease_seconds = lease_seconds
        self._on_report = on_report
        self._on_end = on_end

    def _reporting(self, task: TaskRef) -> None:
        if self._on_report is not None:
            self._on_report(task)

    def _ended(self, task: TaskRef, status: DocumentStatus | None) -> None:
        if status is not None and self._on_end is not None:
            self._on_end(task, status)

    async def _report(self, task: TaskRef, call: Awaitable[_T], ended: Callable[[_T], DocumentStatus | None]) -> _T:
        """Send a report that ends the attempt, and tell the worker how it ended the job (``on_end``).

        Once sent, the report may commit whatever happens to this run. A stop
        that lands while it is in flight doesn't abandon it: the report is
        waited for, at most ``REPORT_WAIT_SECONDS``, its outcome is told,
        then the stop goes on. Otherwise a report that committed would lose its
        callback and its upload's settlement, which follow ``on_end``.
        """
        report = asyncio.ensure_future(call)
        try:
            outcome = await asyncio.shield(report)
        except asyncio.CancelledError:
            # A failed report ended nothing this run must follow up on; one
            # still waiting past REPORT_WAIT_SECONDS (a connection it never
            # got) is cancelled, and committed nothing.
            with contextlib.suppress(Exception):
                self._ended(task, ended(await asyncio.wait_for(report, REPORT_WAIT_SECONDS)))
            raise
        self._ended(task, ended(outcome))
        return outcome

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
            self._reporting(task)
            await self._report(
                task,
                self._jobs.settle_job(
                    job_id=task.task_id, attempt=attempt, owner=owner, status=DocumentStatus.CANCELLED
                ),
                lambda outcome: DocumentStatus.CANCELLED if outcome == "settled" else None,
            )
            return False
        return True

    async def complete(self, task: TaskRef, degraded_stages: list[str]) -> TaskCompletion:
        attempt, owner = _token(task)
        self._reporting(task)
        # "stale": the attempt lost its lease after its commit, and the job is
        # someone else's to finish; this run says nothing. Any answer but these
        # three ended the job without completing it (a delete of its file, D20).
        ended = {"settled": DocumentStatus.COMPLETED, "stale": None, "committed": None}
        outcome = await self._report(
            task,
            self._jobs.settle_job(
                job_id=task.task_id,
                attempt=attempt,
                owner=owner,
                status=DocumentStatus.COMPLETED,
                degraded_stages=degraded_stages,
            ),
            lambda outcome: ended.get(outcome, DocumentStatus.CANCELLED),
        )
        return "completed" if outcome == "settled" else "cancelled"

    async def fail(self, task: TaskRef, failure: Failure, traceback_text: str, error_reason: str) -> bool:
        attempt, owner = _token(task)
        self._reporting(task)
        outcome = await self._report(
            task,
            self._jobs.fail_job(
                job_id=task.task_id,
                attempt=attempt,
                owner=owner,
                error=traceback_text,
                error_reason=error_reason,
                failure=failure,
            ),
            _FAIL_ENDS.get,
        )
        return outcome in _ENDED


__all__ = ["JobsTaskState"]
