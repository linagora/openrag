"""The Ray path's task state: the ``TaskStateManager`` actor and the ``jobs`` history row."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from core.models.catalog import DocumentStatus, IndexationJob
from core.ports.task_state import TaskCompletion, TaskRef, TaskStatePort
from core.utils.failure_kind import Failure
from core.utils.logging import get_logger
from services.workers.failure_reporting import submit_task_failure
from services.workers.ray_utils import retry_idempotent_ray_actor_method

logger = get_logger()


class RayTaskState(TaskStatePort):
    """``TaskStatePort`` over a ``TaskStateManager`` actor handle, and the task's ``jobs`` row.

    Each actor call is the one ``IndexerWorker`` made on the handle itself,
    retried the same way while the actor is being reconstructed:
    ``set_state``, ``complete_with_degraded_stages`` and the richest failure
    transition the running actor offers (``submit_task_failure``). The ``jobs``
    row is written as the worker wrote it, best effort: the start's
    ``started_at``, and the completion when the actor no longer knows the task.
    """

    def __init__(self, task_state_manager: Any, job_repo: Any = None) -> None:
        self._tsm = task_state_manager
        self._job_repo = job_repo

    async def start(self, task: TaskRef) -> bool:
        accepted = await retry_idempotent_ray_actor_method(
            lambda: self._tsm.set_state.remote(task.task_id, "SERIALIZING"),
            task_description=f"set_state({task.task_id}, SERIALIZING)",
        )
        # The actor answers False for a task already fenced (cancelled).
        if accepted is False:
            return False
        # Stamped here because this is the only place that sees the task leave
        # the queue: ``started_at`` is what makes queue wait separable from
        # service time.
        await self._record(task, DocumentStatus.SERIALIZING, started_at=datetime.now(UTC))
        return True

    async def complete(self, task: TaskRef, degraded_stages: list[str]) -> TaskCompletion:
        outcome = await retry_idempotent_ray_actor_method(
            lambda: self._tsm.complete_with_degraded_stages.remote(task.task_id, degraded_stages),
            task_description=f"complete_with_degraded_stages({task.task_id})",
        )
        if outcome == "missing":
            # The actor's receipt was evicted: the durable row is the record.
            await self._record(
                task, DocumentStatus.COMPLETED, degraded_stages=degraded_stages, completed_at=datetime.now(UTC)
            )
            logger.bind(task_id=task.task_id, file_id=task.file_id, partition=task.partition).warning(
                "Task receipt was missing after the catalog commit; durable history was repaired"
            )
            await self._drop_kept_callback(task)
            return "completed"
        # Compared with ==: an unhashable answer is "rejected", not a TypeError.
        if outcome == "completed":
            await self._drop_kept_callback(task)
            return outcome
        if outcome == "cancelled":
            return outcome
        return "rejected"

    async def fail(self, task: TaskRef, failure: Failure, traceback_text: str, error_reason: str) -> bool:
        try:
            due = bool(
                await retry_idempotent_ray_actor_method(
                    lambda: submit_task_failure(self._tsm, task.task_id, traceback_text, error_reason),
                    task_description=f"set_failed_if_not_cancelled({task.task_id})",
                )
            )
        except Exception:
            # The actor still unreachable: the Ray path has no other settler,
            # so the client is told now.
            due = True
        if due:
            await self._drop_kept_callback(task)
        return due

    async def _drop_kept_callback(self, task: TaskRef) -> None:
        """The worker sends its callback next: drop the one the dispatch kept (#1535).

        Else a restart before the settle's write would fail the task and send
        a second. Best effort: a failure here costs at most that duplicate.
        A worker that dies between this and its send sends nothing, as before.
        """
        if self._job_repo is None:
            return
        try:
            await self._job_repo.drop_ray_callback(task.task_id)
        except Exception as exc:
            logger.warning(
                "Failed to drop the kept indexing callback", task_id=task.task_id, error_type=type(exc).__name__
            )

    async def _record(self, task: TaskRef, status: DocumentStatus, **fields: Any) -> None:
        """Best effort, like every other job write: history must never fail indexing."""
        if self._job_repo is None:
            return
        try:
            await self._job_repo.upsert_job(
                IndexationJob(
                    id=task.task_id,
                    status=status,
                    partition=task.partition,
                    file_id=task.file_id,
                    user_id=task.user_id,
                    stage_tracking_version=1,
                    **fields,
                )
            )
        except Exception as exc:
            logger.warning(f"Failed to record indexing job {status.value}", task_id=task.task_id, error=str(exc))


__all__ = ["RayTaskState"]
