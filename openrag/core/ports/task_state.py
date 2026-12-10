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
when ``fail`` says so. A state the adapter couldn't confirm sends none.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Literal

from core.utils.failure_kind import Failure

#: How the state took the worker's report of success.
#:
#: - ``completed``: the task is complete; the worker sends the success callback.
#: - ``cancelled``: a cancel won after the catalog commit; the worker sends no
#:   callback.
#: - ``rejected``: any other answer; the worker fails the run.
TaskCompletion = Literal["completed", "cancelled", "rejected"]


@dataclass(frozen=True)
class TaskRef:
    """The task a report is about, with what an adapter needs to record it."""

    task_id: str
    partition: str
    file_id: str | None = None
    user_id: int | None = None


class TaskStatePort(ABC):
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

        ``True`` when the failure is recorded as the task's end, so the client
        is told; ``False`` when it isn't (a cancelled task, a stale attempt, a
        failure the state retries). Raises when the outcome is unknown: the
        worker then sends no callback, and whatever settles the task later
        sends it.
        """


__all__ = ["TaskCompletion", "TaskRef", "TaskStatePort"]
