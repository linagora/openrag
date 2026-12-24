"""The indexing worker's view of its task's state.

``IndexerWorker.process_file`` reports what happens to the task it runs
through this port only: that it started, that it completed, that it failed.
It writes no task state of its own, the ``jobs`` row included: whatever keeps
the state writes it. On the Ray path that is the ``TaskStateManager`` actor and
the ``jobs`` history row (``services.workers.ray_task_state.RayTaskState``,
today's calls, unchanged). An adapter on the ``jobs`` table, for the queue
worker, implements the same three calls.

The adapter also decides whether the client's callback is due: the worker
sends the success callback only on ``completed``, and the error callback only
when ``fail`` answers ``True``. That answer authorizes the callback; it is not
a promise that the failure was stored: the Ray adapter answers ``True`` when
its actor stays unreachable, since nothing else would tell the client. An
adapter that raises means the outcome is unknown, and the worker sends none.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from contextlib import AbstractAsyncContextManager, nullcontext
from dataclasses import dataclass
from typing import Literal

from core.utils.failure_kind import Failure
from core.vector_stores import VectorWrite

#: How the state took the worker's report of success.
#:
#: - ``completed``: the task is complete; the worker sends the success callback.
#: - ``cancelled``: the task ends without this run's report, so the worker
#:   sends no callback: a cancel that won after the catalog commit, or a queue
#:   attempt that is no longer the live one.
#: - ``rejected``: any other answer; the worker fails the run.
TaskCompletion = Literal["completed", "cancelled", "rejected"]


@dataclass(frozen=True)
class TaskRef:
    """The task a report is about, with what an adapter needs to record it."""

    task_id: str
    partition: str
    file_id: str | None = None
    user_id: int | None = None
    #: A queue attempt's fencing token, from its claim; ``None`` on the Ray
    #: path. The catalog commit and the queue's settle are refused without it.
    attempt: int | None = None
    lease_owner: str | None = None


class TaskStatePort(ABC):
    def vector_write_guard(self, task: TaskRef, timeout: float) -> AbstractAsyncContextManager[VectorWrite]:
        """Admit one vector write request, given ``timeout`` seconds, and record it until it can't land any more."""
        return nullcontext(VectorWrite())

    @abstractmethod
    async def start(self, task: TaskRef) -> bool:
        """Mark the task running, before any work on its file.

        ``False`` when it was cancelled before it started: the worker then does
        nothing, and reports neither a failure nor a callback. Raises when the
        state can't be reached; the worker then fails the run.
        """

    @abstractmethod
    async def complete(self, task: TaskRef, degraded_stages: list[str]) -> TaskCompletion:
        """Report success, once the file is fully written and its fence released."""

    @abstractmethod
    async def fail(self, task: TaskRef, failure: Failure, traceback_text: str, error_reason: str) -> bool:
        """Report a failure, classified (``classify_failure``), and say whether the error callback is due.

        ``True`` authorizes the error callback: the failure ends the task (and,
        on the Ray path, when the actor can't be reached to record it, since
        nothing else would tell the client). ``False`` when the task doesn't
        end with it: a cancelled task, a stale attempt, a failure the state
        retries. Raises when the outcome is unknown: the worker then sends no
        callback, and whatever settles the task later sends it.
        """


__all__ = ["TaskCompletion", "TaskRef", "TaskStatePort"]
