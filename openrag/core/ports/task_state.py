"""The indexing worker's view of its task's state.

``IndexerWorker.process_file`` reports what happens to the task it runs
through this port only: that it started, that it completed, that it failed.
The worker doesn't know what keeps the state. On the Ray path it is the
``TaskStateManager`` actor (``services.workers.ray_task_state.RayTaskState``,
today's calls, unchanged). An adapter on the ``jobs`` table, for the queue
worker, implements the same three calls.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Literal

#: How the state took the worker's report of success.
#:
#: - ``completed``: the task is complete; the worker sends the success callback.
#: - ``cancelled``: a cancel won after the catalog commit; the worker sends no
#:   callback.
#: - ``missing``: the state no longer knows the task (an evicted receipt); the
#:   worker repairs the task's durable row, then reports success.
#: - ``rejected``: any other answer; the worker fails the run.
TaskCompletion = Literal["completed", "cancelled", "missing", "rejected"]


class TaskStatePort(ABC):
    @abstractmethod
    async def start(self, task_id: str) -> bool:
        """Mark the task running, before any work on its file.

        ``False`` when the task was cancelled before it started: the worker
        then does nothing, and reports neither a failure nor a callback.
        Raises when the state can't be reached; the worker then fails the run
        and sends the error callback.
        """

    @abstractmethod
    async def complete(self, task_id: str, degraded_stages: list[str]) -> TaskCompletion:
        """Report success, once the file is fully written and its fence released."""

    @abstractmethod
    async def fail(self, task_id: str, traceback_text: str, error_reason: str) -> bool:
        """Report a failure, unless the task was cancelled.

        ``True`` when the failure was recorded, so the error callback is due;
        ``False`` for a task already cancelled, which gets none. Raises when the
        state can't be reached; the worker then sends the callback anyway.
        """


__all__ = ["TaskCompletion", "TaskStatePort"]
