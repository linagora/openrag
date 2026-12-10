"""The Ray path's task state: the worker's calls to the ``TaskStateManager`` actor."""

from __future__ import annotations

from typing import Any

from core.ports.task_state import TaskCompletion, TaskStatePort
from services.workers.failure_reporting import submit_task_failure
from services.workers.ray_utils import retry_idempotent_ray_actor_method

# A tuple, compared with ==: an unhashable answer is "rejected", not a TypeError.
_COMPLETIONS = ("completed", "cancelled", "missing")


class RayTaskState(TaskStatePort):
    """``TaskStatePort`` over a ``TaskStateManager`` actor handle.

    Each call is the one ``IndexerWorker`` made on the handle itself, retried
    the same way while the actor is being reconstructed: ``set_state``,
    ``complete_with_degraded_stages`` and the richest failure transition the
    running actor offers (``submit_task_failure``).
    """

    def __init__(self, task_state_manager: Any) -> None:
        self._tsm = task_state_manager

    async def start(self, task_id: str) -> bool:
        accepted = await retry_idempotent_ray_actor_method(
            lambda: self._tsm.set_state.remote(task_id, "SERIALIZING"),
            task_description=f"set_state({task_id}, SERIALIZING)",
        )
        # The actor answers False for a task already fenced (cancelled).
        return accepted is not False

    async def complete(self, task_id: str, degraded_stages: list[str]) -> TaskCompletion:
        outcome = await retry_idempotent_ray_actor_method(
            lambda: self._tsm.complete_with_degraded_stages.remote(task_id, degraded_stages),
            task_description=f"complete_with_degraded_stages({task_id})",
        )
        return outcome if outcome in _COMPLETIONS else "rejected"

    async def fail(self, task_id: str, traceback_text: str, error_reason: str) -> bool:
        return bool(
            await retry_idempotent_ray_actor_method(
                lambda: submit_task_failure(self._tsm, task_id, traceback_text, error_reason),
                task_description=f"set_failed_if_not_cancelled({task_id})",
            )
        )


__all__ = ["RayTaskState"]
