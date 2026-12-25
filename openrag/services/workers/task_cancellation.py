from __future__ import annotations

import asyncio
from time import monotonic
from typing import Any

import ray
from core.utils.logging import get_logger
from ray.exceptions import OwnerDiedError, TaskCancelledError
from services.workers.failure_reporting import submit_task_failure
from services.workers.ray_utils import (
    RemoteTimeoutError,
    call_ray_actor_method_with_timeout,
    call_ray_actor_with_timeout,
)
from services.workers.task_state import (
    CANCELLABLE_INDEXING_STATES,
    PENDING_TASK_DETAILS,
    STALE_REFLESS_DELETED_TASK_REASON,
    STALE_REFLESS_TASK_ERROR,
    STALE_TASK_STATE_MANAGER_HINT,
    SUBMITTED_TASK_WITHOUT_REF,
    read_ref_when_settled,
)

logger = get_logger()
_REF_WAIT_INTERVAL = 0.05
_ORPHANED_WORKER_POLL_SECONDS = 0.5


async def cancel_active_indexing_tasks(
    task_state_manager: Any,
    *,
    partition: str,
    file_id: str | None = None,
    timeout: float = 60.0,
) -> int:
    """Cancel queued/running indexing tasks matching a partition or file."""
    deadline = monotonic() + timeout
    cancelled = 0
    while True:
        matches = await _get_matching_active_task_refs(
            task_state_manager,
            deadline=deadline,
            partition=partition,
            file_id=file_id,
        )
        cancelled_now, pending_without_ref, pending_details, submitted_without_ref = await _cancel_refs(
            task_state_manager,
            matches,
            deadline=deadline,
            partition=partition,
            file_id=file_id,
        )
        cancelled += cancelled_now
        if not pending_without_ref and not pending_details and not submitted_without_ref:
            return cancelled
        logger.info(
            "Waiting for active indexing tasks to finish registration before delete cleanup",
            partition=partition,
            file_id=file_id,
            pending_without_ref=pending_without_ref,
            pending_details=pending_details,
            submitted_without_ref=submitted_without_ref,
        )
        remaining = deadline - monotonic()
        if remaining <= _REF_WAIT_INTERVAL:
            final_matches = await _get_matching_active_task_refs(
                task_state_manager,
                deadline=deadline,
                partition=partition,
                file_id=file_id,
                final=True,
            )
            cancelled_now, pending_without_ref, pending_details, submitted_without_ref = await _cancel_refs(
                task_state_manager,
                final_matches,
                deadline=deadline,
                partition=partition,
                file_id=file_id,
            )
            cancelled += cancelled_now
            if pending_details:
                _raise_pending_details_timeout(pending_details, partition=partition, file_id=file_id)
            if submitted_without_ref:
                _raise_submitted_without_ref_timeout(
                    submitted_without_ref,
                    partition=partition,
                    file_id=file_id,
                )
            if not pending_without_ref:
                return cancelled
            await _mark_ref_less_tasks_failed(
                task_state_manager,
                pending_without_ref,
                deadline=deadline,
                partition=partition,
                file_id=file_id,
            )
            return cancelled
        await asyncio.sleep(_REF_WAIT_INTERVAL)


async def count_active_indexing_tasks(task_state_manager: Any, *, partition: str, timeout: float = 60.0) -> int:
    """How many indexing tasks are queued or running for *partition*."""
    matches = await _get_matching_active_task_refs(
        task_state_manager,
        deadline=monotonic() + timeout,
        partition=partition,
        file_id=None,
    )
    return len(matches)


async def _get_matching_active_task_refs(
    task_state_manager: Any,
    *,
    deadline: float,
    partition: str,
    file_id: str | None,
    final: bool = False,
) -> dict[str, Any]:
    remote = _remote_actor_method(task_state_manager, "get_matching_active_task_refs_v2")
    suffix = " final" if final else ""
    if remote is not None:
        matches = await call_ray_actor_method_with_timeout(
            submit=lambda: remote(partition=partition, file_id=file_id),
            timeout=_remaining_timeout(deadline, partition=partition, file_id=file_id),
            task_description=f"get_matching_active_task_refs_v2({partition}, {file_id}){suffix}",
        )
    else:
        matches = await _get_matching_active_task_refs_legacy(
            task_state_manager,
            deadline=deadline,
            partition=partition,
            file_id=file_id,
            final=final,
        )
    # Fetching the refs made this process borrow them, and a count drops them
    # unread, on a replica that may not be the one that submitted the task.
    for match in matches.values():
        read_ref_when_settled(match)
    return matches


async def _get_matching_active_task_refs_legacy(
    task_state_manager: Any,
    *,
    deadline: float,
    partition: str,
    file_id: str | None,
    final: bool,
) -> dict[str, Any]:
    get_all_info_remote = _remote_actor_method(task_state_manager, "get_all_info")
    if get_all_info_remote is None:
        logger.warning(
            "TaskStateManager does not expose active-task lookup; refusing delete cleanup",
            partition=partition,
            file_id=file_id,
        )
        raise RuntimeError("TaskStateManager does not expose active-task lookup for delete cleanup")

    suffix = " final" if final else ""
    all_info = await call_ray_actor_method_with_timeout(
        submit=get_all_info_remote,
        timeout=_remaining_timeout(deadline, partition=partition, file_id=file_id),
        task_description=f"get_all_info_for_active_task_refs({partition}, {file_id}){suffix}",
    )
    if not isinstance(all_info, dict):
        raise RuntimeError("TaskStateManager returned invalid task info for delete cleanup")

    get_object_ref_remote = _remote_actor_method(task_state_manager, "get_object_ref")
    matches: dict[str, Any] = {}
    for task_id, info in all_info.items():
        if not isinstance(info, dict):
            continue
        state = info.get("state")
        submission_started = isinstance(info.get("submission_started_at"), (int, float))
        cancelled_unsettled = state == "CANCELLED" and (
            info.get("worker_submitted") is True or submission_started or get_object_ref_remote is not None
        )
        if state not in CANCELLABLE_INDEXING_STATES and not cancelled_unsettled:
            continue
        details = info.get("details") or {}
        if not isinstance(details, dict):
            continue
        if not details:
            matches[task_id] = PENDING_TASK_DETAILS
            continue
        if details.get("partition") != partition:
            continue
        if file_id is not None and details.get("file_id") != file_id:
            continue
        object_ref = None
        if get_object_ref_remote is not None:
            object_ref = await call_ray_actor_method_with_timeout(
                submit=lambda task_id=task_id: get_object_ref_remote(task_id),
                timeout=_remaining_timeout(deadline, partition=partition, file_id=file_id),
                task_description=f"get_object_ref({task_id}) for delete cleanup",
            )
        if (
            state == "CANCELLED"
            and object_ref is None
            and info.get("worker_submitted") is not True
            and not submission_started
        ):
            continue
        if object_ref is None and (info.get("worker_submitted") is True or submission_started):
            matches[task_id] = SUBMITTED_TASK_WITHOUT_REF
        else:
            matches[task_id] = object_ref
    return matches


async def _cancel_refs(
    task_state_manager: Any,
    matches: dict[str, Any],
    *,
    deadline: float,
    partition: str,
    file_id: str | None,
) -> tuple[int, list[str], list[str], list[str]]:
    cancelled = 0
    pending_without_ref: list[str] = []
    pending_details: list[str] = []
    submitted_without_ref: list[str] = []
    for task_id, object_ref in matches.items():
        if _task_details_pending(object_ref):
            pending_details.append(task_id)
            continue
        if _task_submitted_without_ref(object_ref):
            submitted_without_ref.append(task_id)
            continue
        ref = _task_ref(object_ref)
        if ref is None:
            pending_without_ref.append(task_id)
            continue
        try:
            ray.cancel(ref, recursive=True)
        except Exception as exc:
            logger.warning(
                "Failed to cancel active indexing task",
                task_id=task_id,
                partition=partition,
                file_id=file_id,
                error=str(exc),
            )
            raise RuntimeError(f"Failed to cancel active indexing task {task_id}") from exc
        await _wait_for_task_to_settle(
            task_state_manager,
            ref,
            task_id=task_id,
            deadline=deadline,
            partition=partition,
            file_id=file_id,
        )
        remaining = _remaining_timeout(deadline, partition=partition, file_id=file_id)
        set_cancelled_if_active = _remote_actor_method(task_state_manager, "set_cancelled_if_active")
        if set_cancelled_if_active is None:
            raise RuntimeError("TaskStateManager does not expose active-task cancellation")
        await call_ray_actor_method_with_timeout(
            submit=lambda task_id=task_id: set_cancelled_if_active(task_id),
            timeout=remaining,
            task_description=f"set_cancelled_if_active({task_id})",
        )
        finish_cancellation_remote = _remote_actor_method(task_state_manager, "finish_cancellation")
        if finish_cancellation_remote is not None:
            await call_ray_actor_method_with_timeout(
                submit=lambda task_id=task_id: finish_cancellation_remote(task_id),
                timeout=_remaining_timeout(deadline, partition=partition, file_id=file_id),
                task_description=f"finish_cancellation({task_id})",
            )
        cancelled += 1
    return cancelled, pending_without_ref, pending_details, submitted_without_ref


def _task_details_pending(object_ref: Any) -> bool:
    return object_ref == PENDING_TASK_DETAILS


def _task_submitted_without_ref(object_ref: Any) -> bool:
    return object_ref == SUBMITTED_TASK_WITHOUT_REF


def _task_ref(object_ref: Any) -> Any | None:
    return object_ref.get("ref") if isinstance(object_ref, dict) else object_ref


def _remote_actor_method(actor: Any, name: str) -> Any | None:
    method_names = getattr(actor, "_ray_actor_method_names", None)
    if isinstance(method_names, (frozenset, list, set, tuple)) and name not in method_names:
        return None
    method = getattr(actor, name, None)
    return getattr(method, "remote", None)


async def _wait_for_task_to_settle(
    task_state_manager: Any,
    ref: Any,
    *,
    task_id: str,
    deadline: float,
    partition: str,
    file_id: str | None,
) -> None:
    try:
        await call_ray_actor_with_timeout(
            future=ref,
            timeout=_remaining_timeout(deadline, partition=partition, file_id=file_id),
            task_description=f"wait_for_cancelled_indexing_task({task_id})",
        )
    except TaskCancelledError:
        return
    except OwnerDiedError:
        await _wait_for_orphaned_worker_to_settle(
            task_state_manager,
            task_id=task_id,
            deadline=deadline,
            partition=partition,
            file_id=file_id,
        )
    except Exception as exc:
        # A RemoteTimeoutError is the task failing on a timeout of its own (a
        # parse bound, say): it has settled, so only our own wait running out
        # blocks the delete.
        if isinstance(exc, TimeoutError) and not isinstance(exc, RemoteTimeoutError):
            raise _settle_timeout(partition=partition, file_id=file_id, task_id=task_id) from exc
        logger.info(
            "Active indexing task settled after cancellation request",
            task_id=task_id,
            partition=partition,
            file_id=file_id,
            result="failed",
            error=str(exc),
        )


async def _wait_for_orphaned_worker_to_settle(
    task_state_manager: Any,
    *,
    task_id: str,
    deadline: float,
    partition: str,
    file_id: str | None,
) -> None:
    """Wait for a worker whose ref lost its owner, by the rule the file fence uses.

    ``OwnerDiedError`` only says the pool actor that submitted the task died:
    ``ray.cancel`` then returns without reaching the worker, which may still be
    running and would write the document back after the delete. The task is
    marked cancelled first, unless it already finished, so the worker reads it
    on its next lease renewal and stops itself; a task still queued stops when
    the worker picks it up.
    """
    has_worker_settled = _remote_actor_method(task_state_manager, "has_worker_settled")
    if has_worker_settled is None:
        logger.warning(
            "TaskStateManager cannot tell whether an orphaned worker settled; treating it as settled. "
            + STALE_TASK_STATE_MANAGER_HINT,
            task_id=task_id,
            partition=partition,
            file_id=file_id,
        )
        return
    # Only while the task is still active: one that completed meanwhile keeps its state.
    await call_ray_actor_method_with_timeout(
        submit=lambda: task_state_manager.set_cancelled_if_active.remote(task_id),
        timeout=_remaining_timeout(deadline, partition=partition, file_id=file_id),
        task_description=f"set_cancelled_if_active({task_id}) for an orphaned worker",
    )
    while not await call_ray_actor_method_with_timeout(
        submit=lambda: has_worker_settled(task_id),
        timeout=_remaining_timeout(deadline, partition=partition, file_id=file_id),
        task_description=f"has_worker_settled({task_id}) for delete cleanup",
    ):
        if deadline - monotonic() <= _ORPHANED_WORKER_POLL_SECONDS:
            raise _settle_timeout(partition=partition, file_id=file_id, task_id=task_id)
        await asyncio.sleep(_ORPHANED_WORKER_POLL_SECONDS)
    logger.info(
        "Orphaned indexing task settled after cancellation request",
        task_id=task_id,
        partition=partition,
        file_id=file_id,
    )


def _settle_timeout(*, partition: str, file_id: str | None, task_id: str) -> TimeoutError:
    return TimeoutError(
        "Timed out waiting for active indexing task to settle after cancellation request "
        f"before deleting partition={partition!r}, file_id={file_id!r}, task_id={task_id!r}"
    )


async def _mark_ref_less_tasks_failed(
    task_state_manager: Any,
    task_ids: list[str],
    *,
    deadline: float,
    partition: str,
    file_id: str | None,
) -> None:
    set_failed = getattr(task_state_manager, "set_failed_if_not_cancelled", None)
    if set_failed is not None:
        for task_id in task_ids:
            await call_ray_actor_method_with_timeout(
                submit=lambda task_id=task_id: submit_task_failure(
                    task_state_manager,
                    task_id,
                    STALE_REFLESS_TASK_ERROR,
                    # Fencing keys on the error above; this reason tells the
                    # tracker that a delete, like a cancel, owes no callback.
                    STALE_REFLESS_DELETED_TASK_REASON,
                ),
                timeout=_remaining_timeout(deadline, partition=partition, file_id=file_id),
                task_description=f"set_failed_if_not_cancelled({task_id})",
            )
        logger.warning(
            "Marked stale ref-less indexing tasks as failed before delete cleanup",
            partition=partition,
            file_id=file_id,
            task_ids=task_ids,
        )
        return
    for task_id in task_ids:
        await call_ray_actor_method_with_timeout(
            submit=lambda task_id=task_id: task_state_manager.set_state.remote(task_id, "FAILED"),
            timeout=_remaining_timeout(deadline, partition=partition, file_id=file_id),
            task_description=f"set_state({task_id}, FAILED)",
        )
    logger.warning(
        "Marked stale ref-less indexing tasks as failed before delete cleanup",
        partition=partition,
        file_id=file_id,
        task_ids=task_ids,
    )


def _remaining_timeout(deadline: float, *, partition: str, file_id: str | None) -> float:
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise TimeoutError(
            "Timed out waiting for active indexing tasks to become cancellable "
            f"before deleting partition={partition!r}, file_id={file_id!r}"
        )
    return remaining


def _raise_pending_details_timeout(task_ids: list[str], *, partition: str, file_id: str | None) -> None:
    raise TimeoutError(
        "Timed out waiting for active indexing tasks to record routing details "
        f"before deleting partition={partition!r}, file_id={file_id!r}, task_ids={task_ids!r}"
    )


def _raise_submitted_without_ref_timeout(task_ids: list[str], *, partition: str, file_id: str | None) -> None:
    raise TimeoutError(
        "Timed out waiting for submitted indexing tasks to expose worker references or settle "
        f"before deleting partition={partition!r}, file_id={file_id!r}, task_ids={task_ids!r}"
    )
