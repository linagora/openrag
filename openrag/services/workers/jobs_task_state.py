"""The queue's task state: the claimed attempt's row in ``jobs``."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from typing import TypeVar

from core.models.catalog import DocumentStatus, IndexationJob
from core.observability.ray_metrics import record_document_terminal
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
      its lease (``start_job``) checks it is still this attempt's and records
      that the attempt started, so an expiry from then on is a crash; one with
      a cancel requested ends ``CANCELLED`` here, before any work.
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
        if status is None:
            return
        # Once per job: only the report that ended it says how, and a stale
        # attempt's says nothing. What the sweeper ends, it counts.
        record_document_terminal(status.value)
        if self._on_end is not None:
            self._on_end(task, status)

    async def _report(
        self,
        task: TaskRef,
        call: Awaitable[_T],
        ended: Callable[[_T], DocumentStatus | None],
        recorded: Callable[[IndexationJob], DocumentStatus | None] | None = None,
    ) -> _T:
        """Send a report that ends the attempt, and tell the worker how it ended the job (``on_end``).

        Once sent, the report may commit whatever happens to this run. A stop
        that lands while it is in flight doesn't abandon it: the report is
        waited for, at most ``REPORT_WAIT_SECONDS``, its outcome is told,
        then the stop goes on. Otherwise a report that committed would lose its
        callback and its upload's settlement, which follow ``on_end``.

        A report can also commit and lose its answer (the connection dropped
        after the commit): it raises, yet the job may be ended. ``recorded``
        then reads the job's row and says how this report ended it, if the
        row shows it did, so the callback and the upload's settlement still
        follow; the error is raised as before.
        """
        report = asyncio.ensure_future(call)
        try:
            outcome = await asyncio.shield(report)
        except asyncio.CancelledError:
            # One still waiting past REPORT_WAIT_SECONDS (a connection it
            # never got) is cancelled, and committed nothing.
            try:
                self._ended(task, ended(await asyncio.wait_for(report, REPORT_WAIT_SECONDS)))
            except Exception:  # noqa: BLE001 - its answer is lost: the row may still say
                await self._ended_as_recorded(task, recorded)
            raise
        except Exception:
            await self._ended_as_recorded(task, recorded)
            raise
        self._ended(task, ended(outcome))
        return outcome

    async def _ended_as_recorded(
        self, task: TaskRef, recorded: Callable[[IndexationJob], DocumentStatus | None] | None
    ) -> None:
        """After a report that raised: tell how it ended the job, if the job's row shows it did."""
        if recorded is None:
            return
        try:
            row = await asyncio.wait_for(self._jobs.get_job(task.task_id), REPORT_WAIT_SECONDS)
        except Exception:  # noqa: BLE001 - unknown: nothing is followed up, as before
            return
        attempt, owner = _token(task)
        if row is not None and (row.attempt, row.lease_owner) == (attempt, owner):
            self._ended(task, recorded(row))

    def vector_write_guard(self, task: TaskRef) -> AbstractAsyncContextManager[None]:
        attempt, owner = _token(task)
        if task.file_id is None:
            raise ValueError("A queue vector write requires a file ID.")
        return self._jobs.vector_write_guard(
            partition=task.partition, file_id=task.file_id, job_id=task.task_id, attempt=attempt, owner=owner
        )

    async def start(self, task: TaskRef) -> bool:
        attempt, owner = _token(task)
        # Renews the lease and records the start: from here the sweeper treats
        # an expiry as this attempt's crash (charged to a solo run).
        cancel_requested = await self._jobs.start_job(
            job_id=task.task_id, attempt=attempt, owner=owner, lease_seconds=self._lease_seconds
        )
        if cancel_requested is None:
            # No longer this attempt's: reclaimed, or ended by someone else.
            return False
        if cancel_requested:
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
        # three ended the job without completing it (a delete of its file).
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
            # Only this attempt's own settle completes the job: no other writer
            # sets COMPLETED, so a completed row under its token is its doing.
            lambda row: DocumentStatus.COMPLETED if row.status == DocumentStatus.COMPLETED else None,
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
            # The sweeper also ends jobs under the token it found (poisoned,
            # cancelled): the reason this report wrote tells its end apart.
            lambda row: (
                row.status
                if row.status in (DocumentStatus.FAILED, DocumentStatus.CANCELLED) and row.error_reason == error_reason
                else None
            ),
        )
        return outcome in _ENDED


__all__ = ["JobsTaskState"]
