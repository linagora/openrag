from __future__ import annotations

import asyncio
import weakref
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


def _remote_mock(return_value: Any = None) -> MagicMock:
    method = MagicMock()
    method.remote = AsyncMock(return_value=return_value)
    return method


@pytest.fixture(autouse=True)
def _stub_periodic_reconcile(request, monkeypatch):
    """Keep recover()'s background reconcile loop from dangling past each test.

    Skipped for the tests that exercise the real loop directly.
    """
    if request.node.name in {
        "test_periodic_reconcile_keeps_sweeping_until_cancelled",
        "test_periodic_reconcile_retries_unrecorded_terminal_outcomes",
        "test_periodic_reconcile_retries_cancelled_worker_fence_cleanup",
        "test_the_periodic_reconcile_sweeps_slots_too",
    }:
        return
    from services.workers import task_completion

    async def _noop(self, interval=None):
        return None

    monkeypatch.setattr(task_completion.TaskCompletionTracker, "_periodic_reconcile", _noop)


class _FakeUserRepo:
    """Records quota-slot releases instead of touching Postgres."""

    def __init__(self) -> None:
        self.released: list[str] = []
        self.sweeps: list[dict[str, Any]] = []
        self.release_error: BaseException | None = None
        # The fake database clock: each cutoff read is one step later, so a
        # test can tell which read a sweep received.
        self.cutoff_reads: list[datetime] = []

    async def file_slot_cutoff(self, grace_seconds: float) -> datetime:
        cutoff = (
            datetime(2026, 1, 1, tzinfo=UTC)
            + timedelta(seconds=len(self.cutoff_reads))
            - timedelta(seconds=grace_seconds)
        )
        self.cutoff_reads.append(cutoff)
        return cutoff

    async def release_file_slot(self, reservation_id: str) -> bool:
        if self.release_error is not None:
            raise self.release_error
        self.released.append(reservation_id)
        return True

    async def release_stale_file_slots(self, *, live_ids, settled_ids, created_before) -> int:
        self.sweeps.append(
            {"live_ids": sorted(live_ids), "settled_ids": sorted(settled_ids), "created_before": created_before}
        )
        return 0


@pytest.fixture(autouse=True)
def user_repo(monkeypatch) -> _FakeUserRepo:
    """Keep every tracker in this module off a real catalog store for slot releases."""
    from services.workers import task_completion

    repo = _FakeUserRepo()

    async def _user_repo(self):
        return repo

    monkeypatch.setattr(task_completion.TaskCompletionTracker, "_user_repo", _user_repo)
    return repo


def _task_state_manager(
    *,
    all_info: dict[str, dict] | None = None,
    object_ref: Any = None,
    state: str | None = None,
) -> MagicMock:
    tsm = MagicMock()
    tsm.get_all_info = _remote_mock(all_info or {})
    tsm.get_object_ref = _remote_mock(object_ref)
    tsm.get_state = _remote_mock(state)
    tsm.get_error = _remote_mock()
    tsm.get_details = _remote_mock()
    tsm.set_details = _remote_mock()
    tsm.finish_cancellation = _remote_mock()
    tsm.expire_refless_task_if_stale = _remote_mock(False)
    tsm.has_unsettled_cancelled_worker = _remote_mock(False)
    tsm.has_worker_settled = _remote_mock(True)
    return tsm


def test_tracker_reports_degraded_stage_history_capability() -> None:
    from services.workers.task_completion import TaskCompletionTracker

    assert TaskCompletionTracker().supports_degraded_stage_history() is True


def test_tracker_reports_error_reason_history_capability() -> None:
    from services.workers.task_completion import TaskCompletionTracker

    assert TaskCompletionTracker().supports_error_reason_history() is True


def test_tracker_reports_interrupted_stage_history_capability() -> None:
    from services.workers.task_completion import TaskCompletionTracker

    assert TaskCompletionTracker().supports_interrupted_stage_history() is True


def test_tracker_reports_file_slot_release_capability() -> None:
    from services.workers.task_completion import TaskCompletionTracker

    assert TaskCompletionTracker().supports_file_slot_release() is True


def test_tracker_reports_ray_failure_callbacks_capability() -> None:
    from services.workers.task_completion import TaskCompletionTracker

    assert TaskCompletionTracker().supports_ray_failure_callbacks() is True


@pytest.mark.asyncio
async def test_tracker_records_completion_after_worker_settles() -> None:
    from services.workers.task_completion import TaskCompletionTracker

    ref = asyncio.get_running_loop().create_future()
    tsm = _task_state_manager()
    tsm.get_details.remote.return_value = {
        "file_id": "file-1",
        "partition": "tenant-a",
        "metadata": {"filename": "report.pdf", "_openrag_job_created_at": "2026-07-20T08:00:00+00:00"},
        "user_id": 42,
    }

    with (
        patch("services.workers.task_completion.ray.get_actor", return_value=tsm),
        patch("services.workers.task_completion._utc_now_iso", return_value="2026-07-20T08:01:05+00:00"),
    ):
        tracker = TaskCompletionTracker()
        watch = asyncio.create_task(tracker.track("task-1", {"ref": ref}))
        await asyncio.sleep(0)
        ref.set_result(None)
        await watch

    tsm.set_details.remote.assert_awaited_once_with(
        "task-1",
        file_id="file-1",
        partition="tenant-a",
        metadata={
            "filename": "report.pdf",
            "_openrag_job_created_at": "2026-07-20T08:00:00+00:00",
            "_openrag_job_finished_at": "2026-07-20T08:01:05+00:00",
        },
        user_id=42,
    )
    tsm.finish_cancellation.remote.assert_awaited_once_with("task-1")


@pytest.mark.asyncio
async def test_tracker_recovers_active_task_after_restart() -> None:
    from services.workers.task_completion import TaskCompletionTracker

    ref = asyncio.get_running_loop().create_future()
    details = {
        "file_id": "file-1",
        "partition": "tenant-a",
        "metadata": {"_openrag_job_created_at": "2026-07-20T08:00:00+00:00"},
        "user_id": 42,
    }
    tsm = _task_state_manager(
        all_info={"task-1": {"state": "SERIALIZING", "details": details}},
        object_ref={"ref": ref},
    )
    tsm.get_details.remote.return_value = details
    tracker_handle = MagicMock()

    def get_actor(name: str, namespace: str):
        assert namespace == "openrag"
        return tsm if name == "TaskStateManager" else tracker_handle

    with patch("services.workers.task_completion.ray.get_actor", side_effect=get_actor):
        tracker = TaskCompletionTracker()
        await tracker.recover()

    tsm.get_object_ref.remote.assert_awaited_once_with("task-1")
    tracker_handle.track.remote.assert_called_once_with("task-1", {"ref": ref})


@pytest.mark.parametrize("bare_ref", [False, True], ids=["wrapped-ref", "bare-ref"])
@pytest.mark.asyncio
async def test_tracker_keeps_recovered_cancellation_tracked_until_worker_settles(bare_ref: bool) -> None:
    from services.workers.task_completion import TaskCompletionTracker

    ref = asyncio.get_running_loop().create_future()
    details = {
        "metadata": {
            "_openrag_job_finished_at": "2026-07-20T08:01:05+00:00",
        }
    }
    tsm = _task_state_manager(
        all_info={"task-1": {"state": "CANCELLED", "details": details}},
        object_ref=ref if bare_ref else {"ref": ref},
    )
    tracker_handle = MagicMock()

    def get_actor(name: str, namespace: str):
        assert namespace == "openrag"
        return tsm if name == "TaskStateManager" else tracker_handle

    with patch("services.workers.task_completion.ray.get_actor", side_effect=get_actor):
        tracker = TaskCompletionTracker()
        await tracker.recover()

    tsm.get_object_ref.remote.assert_awaited_once_with("task-1")
    tracker_handle.track.remote.assert_called_once_with("task-1", {"ref": ref})


@pytest.mark.asyncio
async def test_tracker_keeps_submitted_refless_cancellation_pending() -> None:
    from services.workers.task_completion import TaskCompletionTracker

    details = {
        "file_id": "file-1",
        "partition": "tenant-a",
        "metadata": {"_openrag_job_created_at": "2026-07-20T08:00:00+00:00"},
        "user_id": 42,
    }
    tsm = _task_state_manager(
        all_info={
            "task-1": {
                "state": "CANCELLED",
                "details": details,
                "worker_submitted": True,
            }
        },
        object_ref=None,
    )
    tracker_handle = MagicMock()

    def get_actor(name: str, namespace: str):
        assert namespace == "openrag"
        return tsm if name == "TaskStateManager" else tracker_handle

    with patch("services.workers.task_completion.ray.get_actor", side_effect=get_actor):
        tracker = TaskCompletionTracker()
        await tracker.recover()

    tracker_handle.recover_refless.remote.assert_called_once_with("task-1", preserve_cancelled_submission=True)
    tsm.set_details.remote.assert_not_called()


@pytest.mark.asyncio
async def test_tracker_retries_active_task_without_stored_ref_after_restart() -> None:
    from services.workers.task_completion import TaskCompletionTracker

    details = {
        "file_id": "file-1",
        "partition": "tenant-a",
        "metadata": {"_openrag_job_created_at": "2026-07-20T08:00:00+00:00"},
        "user_id": 42,
    }
    tsm = _task_state_manager(
        all_info={"task-1": {"state": "SERIALIZING", "details": details}},
        object_ref=None,
    )
    tracker_handle = MagicMock()

    def get_actor(name: str, namespace: str):
        assert namespace == "openrag"
        return tsm if name == "TaskStateManager" else tracker_handle

    with patch("services.workers.task_completion.ray.get_actor", side_effect=get_actor):
        tracker = TaskCompletionTracker()
        await tracker.recover()

    tracker_handle.recover_refless.remote.assert_called_once_with("task-1")


@pytest.mark.asyncio
async def test_tracker_records_recovered_refless_task_when_it_reaches_terminal_state() -> None:
    details = {
        "file_id": "file-1",
        "partition": "tenant-a",
        "metadata": {"_openrag_job_created_at": "2026-07-20T08:00:00+00:00"},
        "user_id": 42,
    }
    tsm = _task_state_manager(object_ref=None)
    tsm.get_details.remote.return_value = details
    # Four reads: two by the poll loop, one to confirm the recovered outcome,
    # and one by the history write that must succeed before the actor is stamped.
    tsm.get_state.remote.side_effect = ["SERIALIZING", "COMPLETED", "COMPLETED", "COMPLETED"]

    with (
        patch("services.workers.task_completion.ray.get_actor", return_value=tsm),
        patch("services.workers.task_completion._utc_now_iso", return_value="2026-07-20T08:01:05+00:00"),
        patch("services.workers.task_completion.asyncio.sleep", AsyncMock()),
    ):
        # A settled task now only stamps the actor once its history row is
        # written, so the tracker needs a repository that answers.
        tracker = _tracker_with_repo(_FakeJobRepo())
        await tracker.recover_refless("task-1", poll_interval=0)

    tsm.set_details.remote.assert_awaited_once_with(
        "task-1",
        file_id="file-1",
        partition="tenant-a",
        metadata={
            "_openrag_job_created_at": "2026-07-20T08:00:00+00:00",
            "_openrag_job_finished_at": "2026-07-20T08:01:05+00:00",
        },
        user_id=42,
    )


@pytest.mark.asyncio
async def test_tracker_waits_for_submitted_cancelled_worker_ref() -> None:
    ref = asyncio.get_running_loop().create_future()
    ref.set_result(None)
    details = {
        "file_id": "file-1",
        "partition": "tenant-a",
        "metadata": {"_openrag_job_created_at": "2026-07-20T08:00:00+00:00"},
        "user_id": 42,
    }
    tsm = _task_state_manager(state="CANCELLED")
    tsm.get_details.remote.return_value = details
    tsm.get_object_ref.remote.side_effect = [None, {"ref": ref}]
    tsm.has_unsettled_cancelled_worker.remote.return_value = True

    with (
        patch("services.workers.task_completion.ray.get_actor", return_value=tsm),
        patch("services.workers.task_completion._utc_now_iso", return_value="2026-07-20T08:01:05+00:00"),
        patch("services.workers.task_completion.asyncio.sleep", AsyncMock()),
    ):
        # A settled task now only stamps the actor once its history row is
        # written, so the tracker needs a repository that answers.
        tracker = _tracker_with_repo(_FakeJobRepo())
        await tracker.recover_refless(
            "task-1",
            poll_interval=0,
            preserve_cancelled_submission=True,
        )

    assert tsm.get_object_ref.remote.await_count == 2
    tsm.set_details.remote.assert_awaited_once()
    tsm.finish_cancellation.remote.assert_awaited_once_with("task-1")


@pytest.mark.asyncio
async def test_tracker_finishes_cancelled_submission_after_pool_clears_fence() -> None:
    details = {
        "file_id": "file-1",
        "partition": "tenant-a",
        "metadata": {"_openrag_job_created_at": "2026-07-20T08:00:00+00:00"},
        "user_id": 42,
    }
    tsm = _task_state_manager(state="CANCELLED")
    tsm.get_details.remote.return_value = details
    tsm.has_unsettled_cancelled_worker.remote.side_effect = [True, False]

    with (
        patch("services.workers.task_completion.ray.get_actor", return_value=tsm),
        patch("services.workers.task_completion._utc_now_iso", return_value="2026-07-20T08:01:05+00:00"),
        patch("services.workers.task_completion.asyncio.sleep", AsyncMock()),
    ):
        # A settled task now only stamps the actor once its history row is
        # written, so the tracker needs a repository that answers.
        tracker = _tracker_with_repo(_FakeJobRepo())
        await tracker.recover_refless(
            "task-1",
            poll_interval=0,
            preserve_cancelled_submission=True,
        )

    assert tsm.has_unsettled_cancelled_worker.remote.await_count == 2
    tsm.set_details.remote.assert_awaited_once()
    tsm.finish_cancellation.remote.assert_awaited_once_with("task-1")


@pytest.mark.asyncio
async def test_tracker_expires_recovered_refless_task_after_registration_grace() -> None:
    from services.workers.task_completion import TaskCompletionTracker

    details = {
        "file_id": "file-1",
        "partition": "tenant-a",
        "metadata": {"_openrag_job_created_at": "2000-01-01T00:00:00+00:00"},
        "user_id": 42,
    }
    tsm = _task_state_manager(object_ref=None)
    tsm.get_details.remote.return_value = details
    tsm.expire_refless_task_if_stale.remote.return_value = True

    with patch("services.workers.task_completion.ray.get_actor", return_value=tsm):
        tracker = TaskCompletionTracker()
        await tracker.recover_refless("task-1", poll_interval=0)

    tsm.expire_refless_task_if_stale.remote.assert_awaited_once_with("task-1")
    tsm.set_details.remote.assert_awaited_once()


@pytest.mark.asyncio
async def test_tracker_bounds_refless_expiration_actor_call() -> None:
    from services.workers.task_completion import TaskCompletionTracker

    tsm = _task_state_manager(object_ref=None)
    tsm.get_details.remote.return_value = {"metadata": {}}
    bounded_call = AsyncMock(side_effect=[{"metadata": {}}, TimeoutError])

    with (
        patch("services.workers.task_completion.ray.get_actor", return_value=tsm),
    ):
        tracker = TaskCompletionTracker()
        tracker._call_task_state = bounded_call
        await tracker.recover_refless("task-1", poll_interval=0)

    assert "task-1" not in tracker._tracked_task_ids
    assert bounded_call.await_count == 2
    assert bounded_call.await_args.args[1] == "expire_refless_task_if_stale(task-1)"


@pytest.mark.asyncio
async def test_tracker_bounds_cancelled_worker_ref_lookup() -> None:
    from services.workers.task_completion import TaskCompletionTracker

    tsm = _task_state_manager(all_info={"task-1": {"state": "CANCELLED"}})
    tracker_handle = MagicMock()

    def get_actor(name: str, namespace: str):
        assert namespace == "openrag"
        return tsm if name == "TaskStateManager" else tracker_handle

    with patch("services.workers.task_completion.ray.get_actor", side_effect=get_actor):
        tracker = TaskCompletionTracker()
        tracker._call_task_state = AsyncMock(side_effect=[{"task-1": {"state": "CANCELLED"}}, TimeoutError])
        await tracker.recover()

    assert tracker._call_task_state.await_count == 2
    assert tracker._call_task_state.await_args.args[1] == "get_object_ref(task-1) for cancellation recovery"


@pytest.mark.asyncio
async def test_tracker_bounds_cancellation_finalization_actor_call() -> None:
    from services.workers.task_completion import TaskCompletionTracker

    tsm = _task_state_manager()
    bounded_call = AsyncMock(side_effect=TimeoutError)

    with (
        patch("services.workers.task_completion.ray.get_actor", return_value=tsm),
        patch("services.workers.task_completion.call_ray_actor_method_with_timeout", bounded_call),
    ):
        tracker = TaskCompletionTracker()
        await tracker._finish_cancellation("task-1")

    assert bounded_call.await_args.kwargs["timeout"] == 30.0
    assert bounded_call.await_args.kwargs["task_description"] == "finish_cancellation(task-1)"


@pytest.mark.asyncio
async def test_tracker_backfills_terminal_task_missed_during_api_restart() -> None:
    async def call_actor_method(submit, **_kwargs):
        return await submit()

    details = {
        "file_id": "file-1",
        "partition": "tenant-a",
        "metadata": {"_openrag_job_created_at": "2026-07-20T08:00:00+00:00"},
        "user_id": 42,
    }
    tsm = _task_state_manager(all_info={"task-1": {"state": "COMPLETED", "details": details}})
    tsm.get_details.remote.return_value = details

    with (
        patch("services.workers.task_completion.ray.get_actor", return_value=tsm),
        patch("services.workers.task_completion._utc_now_iso", return_value="2026-07-20T08:01:05+00:00"),
        patch("services.workers.task_completion.call_ray_actor_method_with_timeout", side_effect=call_actor_method),
    ):
        tracker = _tracker_with_repo(_FakeJobRepo())
        await tracker.recover()
        await asyncio.gather(*list(tracker._background_tasks))

    tsm.get_object_ref.remote.assert_not_called()
    tsm.set_details.remote.assert_awaited_once()


@pytest.mark.asyncio
async def test_recover_continues_tracking_while_terminal_worker_settlement_is_pending() -> None:
    async def call_actor_method(submit, **_kwargs):
        return await submit()

    terminal_details = {"partition": "tenant-a", "metadata": {}}
    active_details = {"partition": "tenant-a", "metadata": {}}
    tsm = _task_state_manager(
        all_info={
            "terminal-first": {"state": "FAILED", "details": terminal_details},
            "active-second": {"state": "QUEUED", "details": active_details},
        },
        object_ref={"ref": object()},
    )
    settlement_started = asyncio.Event()

    async def unsettled(_task_id):
        settlement_started.set()
        return False

    async def details(task_id):
        return terminal_details if task_id == "terminal-first" else active_details

    tsm.has_worker_settled.remote = AsyncMock(side_effect=unsettled)
    tsm.get_details.remote = AsyncMock(side_effect=details)

    with (
        patch("services.workers.task_completion.ray.get_actor", return_value=tsm),
        patch("services.workers.task_completion.call_ray_actor_method_with_timeout", side_effect=call_actor_method),
    ):
        tracker = _tracker_with_repo(_FakeJobRepo())
        await tracker.recover()
        await asyncio.wait_for(settlement_started.wait(), timeout=1)

    tsm.get_object_ref.remote.assert_awaited_once_with("active-second")
    tsm.track.remote.assert_called_once_with(
        "active-second",
        {"ref": tsm.get_object_ref.remote.return_value["ref"]},
    )
    assert "terminal-first" in tracker._tracked_task_ids
    assert len(tracker._background_tasks) == 1

    background_tasks = list(tracker._background_tasks)
    for task in background_tasks:
        task.cancel()
    await asyncio.gather(*background_tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_tracker_does_not_replace_existing_completion_time() -> None:
    from services.workers.task_completion import TaskCompletionTracker

    details = {
        "metadata": {
            "_openrag_job_created_at": "2026-07-20T08:00:00+00:00",
            "_openrag_job_finished_at": "2026-07-20T08:01:05+00:00",
        }
    }
    tsm = _task_state_manager(all_info={"task-1": {"state": "COMPLETED", "details": details}})

    with patch("services.workers.task_completion.ray.get_actor", return_value=tsm):
        tracker = TaskCompletionTracker()
        await tracker.recover()

    tsm.get_details.remote.assert_not_called()
    tsm.set_details.remote.assert_not_called()


class _FakeJobRepo:
    def __init__(self) -> None:
        self.saved: list[Any] = []
        self.interrupted_calls: list[str] = []
        self.failed_calls: list[dict] = []
        self.purged_before: list[Any] = []
        self.owed: list[bool] = []

    async def upsert_job(self, job, *, owes_failure_callback=False):
        self.saved.append(job)
        self.owed.append(owes_failure_callback)
        return job

    async def mark_stage_progress_interrupted(self, task_id: str) -> bool:
        self.interrupted_calls.append(task_id)
        return True

    async def fail_orphaned_jobs(self, *, active_ids, error, before):
        self.failed_calls.append({"active_ids": list(active_ids), "error": error, "before": before})
        return len(self.failed_calls)

    async def purge_terminal_jobs(self, *, older_than):
        self.purged_before.append(older_than)
        return 0

    async def claim_ray_failure_callbacks(self, *, limit=32):
        from core.ports.job_repo import RayCallbackClaim

        return RayCallbackClaim(claimed=0, callbacks=[])


def _tracker_with_repo(repo):
    from services.workers.task_completion import TaskCompletionTracker

    tracker = TaskCompletionTracker()
    tracker._job_repo = AsyncMock(return_value=repo)
    return tracker


@pytest.mark.asyncio
async def test_settled_task_is_written_to_the_job_history() -> None:
    from core.models.catalog import DocumentStatus

    repo = _FakeJobRepo()
    tsm = _task_state_manager(state="COMPLETED")
    tsm.get_details.remote.return_value = {
        "file_id": "file-1",
        "partition": "tenant-a",
        "metadata": {"filename": "report.pdf"},
        "user_id": 42,
        "degraded_stages": ["caption"],
    }

    with patch("services.workers.task_completion.ray.get_actor", return_value=tsm):
        tracker = _tracker_with_repo(repo)
        await tracker._record_finished_at("task-1")

    assert len(repo.saved) == 1
    job = repo.saved[0]
    assert (job.id, job.status, job.partition, job.file_id, job.user_id) == (
        "task-1",
        DocumentStatus.COMPLETED,
        "tenant-a",
        "file-1",
        42,
    )
    assert job.completed_at is not None
    assert job.degraded_stages == ["caption"]
    assert job.filename == "report.pdf"
    assert repo.interrupted_calls == []


@pytest.mark.asyncio
async def test_recovered_completed_task_does_not_require_worker_settlement_probe() -> None:
    from core.models.catalog import DocumentStatus

    repo = _FakeJobRepo()
    tsm = _task_state_manager(state="COMPLETED")
    tsm.get_details.remote.return_value = {
        "file_id": "file-1",
        "partition": "tenant-a",
        "metadata": {"filename": "recovered.pdf"},
        "user_id": 42,
    }
    settlement_probe = tsm.has_worker_settled.remote
    del tsm.has_worker_settled

    with patch("services.workers.task_completion.ray.get_actor", return_value=tsm):
        tracker = _tracker_with_repo(repo)
        await tracker._record_finished_at("task-1")

    assert [job.status for job in repo.saved] == [DocumentStatus.COMPLETED]
    assert repo.interrupted_calls == []
    settlement_probe.assert_not_awaited()
    tsm.set_details.remote.assert_awaited_once()


@pytest.mark.asyncio
async def test_failed_job_waits_for_settlement_before_interruption_marker_and_stamp() -> None:
    repo = _FakeJobRepo()
    tsm = _task_state_manager(state="FAILED")
    tsm.get_details.remote.return_value = {"partition": "tenant-a", "metadata": {}}
    tsm.has_worker_settled.remote.side_effect = [False, True]

    with (
        patch("services.workers.task_completion.ray.get_actor", return_value=tsm),
        patch("services.workers.task_completion.asyncio.sleep", new=AsyncMock()),
    ):
        tracker = _tracker_with_repo(repo)
        await tracker._record_finished_at("task-1")

    assert tsm.has_worker_settled.remote.await_count == 2
    assert repo.interrupted_calls == ["task-1"]
    tsm.set_details.remote.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("state", "error", "owed"),
    [
        ("FAILED", "STALE_REFLESS_TASK_ERROR", True),
        ("FAILED", "ABANDONED_QUEUED_TASK_ERROR", True),
        ("FAILED", "Traceback: the parser crashed", False),
        ("COMPLETED", None, False),
    ],
)
async def test_only_a_failure_no_worker_reported_owes_the_kept_callback(state, error, owed) -> None:
    """The task-state actor decided it, so no worker sent a callback (#1535).

    Any other failure was reported by a worker that sends its own; one from an
    earlier release doesn't drop the kept callback first, so owing it too would
    notify the client twice.
    """
    import services.workers.task_state as task_state

    error = getattr(task_state, error or "", error)  # a constant named, or the text itself
    repo = _FakeJobRepo()
    tsm = _task_state_manager(state=state)
    tsm.get_error = _remote_mock(error)
    tsm.get_details.remote.return_value = {"partition": "tenant-a", "metadata": {}}

    with patch("services.workers.task_completion.ray.get_actor", return_value=tsm):
        tracker = _tracker_with_repo(repo)
        await tracker._record_finished_at("task-1")

    assert [job.status.value for job in repo.saved] == [state]
    assert repo.owed == [owed]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reason", "owed"),
    [("STALE_REFLESS_DELETED_TASK_REASON", False), ("STALE_REFLESS_TASK_ERROR", True)],
    ids=["failed-by-a-delete", "failed-by-the-task-state-actor"],
)
async def test_a_stale_task_a_delete_failed_owes_no_callback(reason, owed) -> None:
    """Like a cancel, a delete sends nothing: only its reason tells it from the actor's own stale failure."""
    import services.workers.task_state as task_state

    repo = _FakeJobRepo()
    tsm = _task_state_manager(state="FAILED")
    tsm._ray_actor_method_names = frozenset({"get_error_reason"})
    tsm.get_error = _remote_mock(task_state.STALE_REFLESS_TASK_ERROR)
    tsm.get_error_reason = _remote_mock(getattr(task_state, reason))
    tsm.get_details.remote.return_value = {"partition": "tenant-a", "metadata": {}}

    with patch("services.workers.task_completion.ray.get_actor", return_value=tsm):
        tracker = _tracker_with_repo(repo)
        await tracker._record_finished_at("task-1")

    assert [job.error_reason for job in repo.saved] == [getattr(task_state, reason)]
    assert repo.owed == [owed]


@pytest.mark.asyncio
async def test_a_held_settlement_still_owes_the_kept_callback_when_retried() -> None:
    import services.workers.task_state as task_state

    repo = _FakeJobRepo()
    repo.upsert_job = AsyncMock(side_effect=[RuntimeError("postgres is unreachable"), None])
    tsm = _task_state_manager(state="FAILED")
    tsm.get_error = _remote_mock(task_state.ABANDONED_QUEUED_TASK_ERROR)
    tsm.get_details.remote.return_value = {"partition": "tenant-a", "metadata": {}}

    with patch("services.workers.task_completion.ray.get_actor", return_value=tsm):
        tracker = _tracker_with_repo(repo)
        await tracker._record_finished_at("task-1")
        tracker._settlement_retry.cancel()
        await tracker._retry_pending_settlements(delay=0)

    assert [call.kwargs["owes_failure_callback"] for call in repo.upsert_job.await_args_list] == [True, True]


@pytest.mark.asyncio
async def test_tracker_leaves_task_unstamped_when_settlement_cannot_be_confirmed() -> None:
    repo = _FakeJobRepo()
    tsm = SimpleNamespace(
        get_details=_remote_mock({"partition": "tenant-a", "metadata": {}}),
        get_state=_remote_mock("FAILED"),
        set_details=_remote_mock(),
    )

    with patch("services.workers.task_completion.ray.get_actor", return_value=tsm):
        tracker = _tracker_with_repo(repo)
        await tracker._record_finished_at("task-1")

    assert repo.saved == []
    assert repo.interrupted_calls == []
    tsm.set_details.remote.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_task_reason_is_written_to_job_history() -> None:
    repo = _FakeJobRepo()
    tsm = _task_state_manager(state="FAILED")
    tsm._ray_actor_method_names = {"get_error_reason"}
    tsm.get_error.remote.return_value = "traceback"
    tsm.get_error_reason = _remote_mock("RuntimeError: parser failed")

    with patch("services.workers.task_completion.ray.get_actor", return_value=tsm):
        tracker = _tracker_with_repo(repo)
        await tracker._record_settled_job("task-1", {"partition": "tenant-a"})

    assert repo.saved[0].error == "traceback"
    assert repo.saved[0].error_reason == "RuntimeError: parser failed"
    assert repo.interrupted_calls == ["task-1"]


@pytest.mark.asyncio
async def test_old_task_state_actor_derives_reason_for_job_history() -> None:
    repo = _FakeJobRepo()
    tsm = _task_state_manager(state="FAILED")
    tsm._ray_actor_method_names = {"get_error"}
    tsm.get_error.remote.return_value = (
        "Traceback (most recent call last):\nRuntimeError: parser failed\n<html>\n</html>"
    )

    with patch("services.workers.task_completion.ray.get_actor", return_value=tsm):
        tracker = _tracker_with_repo(repo)
        await tracker._record_settled_job("task-1", {"partition": "tenant-a"})

    assert repo.saved[0].error_reason == "RuntimeError: parser failed"


class _RayLikeActorMethod:
    """Hold the handle weakly, as Ray's ActorMethod does."""

    def __init__(self, handle: _RayLikeActorHandle, name: str) -> None:
        self._handle = weakref.ref(handle)
        self._name = name

    def remote(self, *args: Any, **kwargs: Any) -> Any:
        handle = self._handle()
        if handle is None:
            raise RuntimeError("Lost reference to actor. Actor handles must be stored as variables")
        return getattr(handle.backing, self._name).remote(*args, **kwargs)


class _RayLikeActorHandle:
    def __init__(self, backing: MagicMock) -> None:
        self.backing = backing

    def __getattr__(self, name: str) -> _RayLikeActorMethod:
        return _RayLikeActorMethod(self, name)


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["COMPLETED", "CANCELLED"])
async def test_settled_task_is_recorded_through_ray_like_actor_handles(state: str) -> None:
    """A method called off an unstored ``ray.get_actor`` handle raises in Ray.

    The MagicMock above is one object kept alive for the whole test, so it
    cannot catch that; here every ``get_actor`` returns a fresh handle.
    """
    from core.models.catalog import DocumentStatus

    repo = _FakeJobRepo()
    tsm = _task_state_manager(state=state)
    tsm.get_details.remote.return_value = {"file_id": "file-1", "partition": "tenant-a", "metadata": {}}
    ref = asyncio.get_running_loop().create_future()
    ref.set_result(None)

    with patch(
        "services.workers.task_completion.ray.get_actor",
        side_effect=lambda *args, **kwargs: _RayLikeActorHandle(tsm),
    ):
        tracker = _tracker_with_repo(repo)
        await tracker.track("task-1", {"ref": ref})

    assert [job.status for job in repo.saved] == [DocumentStatus(state)]
    tsm.set_details.remote.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_failed_history_write_leaves_the_task_unstamped() -> None:
    """The stamp is what stops recovery retrying, so it must follow the write.

    Stamping regardless strands the row at its last non-terminal status until
    orphan reconciliation marks a completed job FAILED after a restart.
    """
    repo = _FakeJobRepo()
    repo.upsert_job = AsyncMock(side_effect=RuntimeError("postgres is unreachable"))
    tsm = _task_state_manager(state="COMPLETED")
    tsm.get_details.remote.return_value = {
        "file_id": "file-1",
        "partition": "tenant-a",
        "metadata": {},
        "user_id": 42,
    }

    with patch("services.workers.task_completion.ray.get_actor", return_value=tsm):
        tracker = _tracker_with_repo(repo)
        await tracker._record_finished_at("task-1")

    tsm.set_details.remote.assert_not_awaited()
    assert list(tracker._pending_settlements) == ["task-1"]
    tracker._settlement_retry.cancel()


@pytest.mark.asyncio
async def test_a_failed_interruption_marker_leaves_the_task_unstamped_for_retry() -> None:
    repo = _FakeJobRepo()
    repo.mark_stage_progress_interrupted = AsyncMock(side_effect=RuntimeError("postgres is unavailable"))
    tsm = _task_state_manager(state="FAILED")
    tsm.get_details.remote.return_value = {"partition": "tenant-a", "metadata": {}}

    with patch("services.workers.task_completion.ray.get_actor", return_value=tsm):
        tracker = _tracker_with_repo(repo)
        await tracker._record_finished_at("task-1", worker_settled=True)

    tsm.set_details.remote.assert_not_awaited()
    assert list(tracker._pending_settlements) == ["task-1"]
    tracker._settlement_retry.cancel()


@pytest.mark.asyncio
async def test_active_task_is_not_written_as_settled() -> None:
    repo = _FakeJobRepo()
    tsm = _task_state_manager(state="SERIALIZING")

    with patch("services.workers.task_completion.ray.get_actor", return_value=tsm):
        tracker = _tracker_with_repo(repo)
        await tracker._record_settled_job("task-1", {"partition": "tenant-a"})

    assert repo.saved == []


@pytest.mark.asyncio
async def test_job_history_failure_never_breaks_completion_tracking() -> None:
    repo = _FakeJobRepo()
    repo.upsert_job = AsyncMock(side_effect=RuntimeError("jobs table is missing"))
    tsm = _task_state_manager(state="FAILED")

    with patch("services.workers.task_completion.ray.get_actor", return_value=tsm):
        tracker = _tracker_with_repo(repo)
        await tracker._record_settled_job("task-1", {"partition": "tenant-a"})

    tracker._settlement_retry.cancel()


@pytest.mark.asyncio
async def test_a_held_settlement_is_retried_until_postgres_takes_it() -> None:
    # Nothing re-reads a settled task later: track() forgets it and the actor
    # evicts its record, so a dropped write leaves the row non-terminal and
    # orphan reconciliation reports a finished job as failed.
    repo = _FakeJobRepo()
    repo.upsert_job = AsyncMock(side_effect=[RuntimeError("postgres is unreachable"), None])
    tsm = _task_state_manager(state="COMPLETED")
    tsm.get_details.remote.return_value = {
        "file_id": "file-1",
        "partition": "tenant-a",
        "metadata": {},
        "user_id": 42,
    }

    with patch("services.workers.task_completion.ray.get_actor", return_value=tsm):
        tracker = _tracker_with_repo(repo)
        await tracker._record_finished_at("task-1")

        assert list(tracker._pending_settlements) == ["task-1"]

        tracker._settlement_retry.cancel()
        await tracker._retry_pending_settlements(delay=0)

    assert tracker._pending_settlements == {}
    assert repo.upsert_job.await_count == 2
    assert repo.upsert_job.await_args_list[1].args[0].status.value == "COMPLETED"
    tsm.set_details.remote.assert_awaited_once()


@pytest.mark.asyncio
async def test_held_cancelled_settlement_retries_worker_fence_cleanup() -> None:
    repo = _FakeJobRepo()
    repo.upsert_job = AsyncMock(side_effect=[RuntimeError("postgres is unavailable"), None])
    tsm = _task_state_manager(state="CANCELLED")
    tsm.get_details.remote.return_value = {
        "file_id": "file-1",
        "partition": "tenant-a",
        "metadata": {},
        "user_id": 42,
    }

    with patch("services.workers.task_completion.ray.get_actor", return_value=tsm):
        tracker = _tracker_with_repo(repo)
        await tracker._record_finished_at("task-1")

        assert list(tracker._pending_settlements) == ["task-1"]

        tracker._settlement_retry.cancel()
        await tracker._retry_pending_settlements(delay=0)

    assert tracker._pending_settlements == {}
    tsm.finish_cancellation.remote.assert_awaited_once_with("task-1")


@pytest.mark.asyncio
async def test_a_held_settlement_is_not_reconciled_as_an_orphan() -> None:
    from core.models.catalog import DocumentStatus, IndexationJob

    repo = _FakeJobRepo()
    tracker = _tracker_with_repo(repo)
    tracker._pending_settlements["task-1"] = (
        IndexationJob(id="task-1", status=DocumentStatus.COMPLETED, partition="tenant-a"),
        True,
    )

    await tracker.reconcile_jobs([])

    assert repo.failed_calls[0]["active_ids"] == ["task-1"]


class _OrphanCallbackRepo(_FakeJobRepo):
    """A job history whose orphans' failure callbacks are claimed once each, as in Postgres."""

    def __init__(self, due: list[Any]) -> None:
        super().__init__()
        self.due = list(due)
        self.events: list[str] = []
        self.claims: list[int] = []

    async def fail_orphaned_jobs(self, *, active_ids, error, before):
        self.events.append("fail")
        return await super().fail_orphaned_jobs(active_ids=active_ids, error=error, before=before)

    async def claim_ray_failure_callbacks(self, *, limit=32):
        self.events.append("claim")
        self.claims.append(limit)
        batch, self.due = self.due[:limit], self.due[limit:]
        from core.ports.job_repo import RayCallbackClaim

        return RayCallbackClaim(claimed=len(batch), callbacks=batch)


def _orphan_callback(job_id: str) -> Any:
    from core.ports.job_repo import QueueCallback
    from core.utils.failure_kind import UNEXPECTED, failure_for_code

    return QueueCallback(
        job_id=job_id,
        callback_url="https://client.example/cb",
        partition="tenant-a",
        file_id=f"file-{job_id}",
        status="error",
        metadata={"doc_rev": "7"},
        callback_token="client-secret",
        failure=failure_for_code(UNEXPECTED),
    )


@pytest.mark.asyncio
async def test_reconcile_sends_the_failure_callbacks_of_the_tasks_it_orphaned(monkeypatch) -> None:
    """#1535: the worker that would have sent them is gone with the restart."""
    import services.workers.indexing_callback as indexing_callback

    sent: list[tuple] = []

    async def sender(url, partition, file_id, status, **kwargs):
        sent.append((url, file_id, status, kwargs["callback_token"], kwargs["failure"].retryable, kwargs["metadata"]))

    monkeypatch.setattr(indexing_callback, "send_indexing_callback", sender)
    repo = _OrphanCallbackRepo([_orphan_callback("task-1"), _orphan_callback("task-2")])
    tracker = _tracker_with_repo(repo)

    await tracker.reconcile_jobs([])
    await tracker._failure_callbacks

    # Claimed once the pass has failed them.
    assert repo.events[:2] == ["fail", "claim"]
    assert sorted(sent) == [
        ("https://client.example/cb", "file-task-1", "error", "client-secret", False, {"doc_rev": "7"}),
        ("https://client.example/cb", "file-task-2", "error", "client-secret", False, {"doc_rev": "7"}),
    ]
    assert repo.due == []


@pytest.mark.asyncio
async def test_a_failed_send_is_logged_without_its_url_or_token_and_not_tried_again(monkeypatch) -> None:
    import services.workers.indexing_callback as indexing_callback
    import services.workers.ray_failure_callbacks  # noqa: F401 - its import resets loguru's sinks
    from loguru import logger

    async def sender(url, partition, file_id, status, **kwargs):
        raise RuntimeError(f"POST {url} with {kwargs['callback_token']} failed")

    monkeypatch.setattr(indexing_callback, "send_indexing_callback", sender)
    repo = _OrphanCallbackRepo([_orphan_callback("task-1")])
    tracker = _tracker_with_repo(repo)
    records: list[Any] = []
    sink = logger.add(lambda message: records.append(message.record), level="WARNING")
    try:
        await tracker.reconcile_jobs([])
        await tracker._failure_callbacks
        await tracker.reconcile_jobs([])
        await tracker._failure_callbacks
    finally:
        logger.remove(sink)

    failures = [record for record in records if "was not sent" in record["message"]]
    assert len(failures) == 1  # its claim dropped the token: the next pass has nothing to send
    assert failures[0]["extra"]["job_id"] == "task-1"
    logged = " ".join(f"{record['message']} {record['extra']}" for record in records)
    assert "client-secret" not in logged and "client.example" not in logged


@pytest.mark.asyncio
async def test_nothing_is_sent_when_no_failure_owes_a_callback(monkeypatch) -> None:
    import services.workers.indexing_callback as indexing_callback

    sender = AsyncMock()
    monkeypatch.setattr(indexing_callback, "send_indexing_callback", sender)
    repo = _OrphanCallbackRepo([])
    tracker = _tracker_with_repo(repo)

    await tracker.reconcile_jobs([])
    await tracker._failure_callbacks

    assert repo.claims == [32]
    sender.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_callbacks_are_claimed_in_bounded_batches(monkeypatch) -> None:
    from services.workers.ray_failure_callbacks import send_ray_failure_callbacks

    repo = _OrphanCallbackRepo([_orphan_callback(f"task-{index}") for index in range(7)])
    sender = AsyncMock()

    assert await send_ray_failure_callbacks(repo, sender, batch_size=2, max_batches=3) == 6

    assert repo.claims == [2, 2, 2]
    assert sender.await_count == 6
    assert len(repo.due) == 1  # left to the next pass


@pytest.mark.asyncio
async def test_a_batch_of_rows_dropped_without_a_send_does_not_stop_the_claims() -> None:
    """Stale or superseded rows are claimed but not returned: only a short claim means nothing is left."""
    from core.ports.job_repo import RayCallbackClaim
    from services.workers.ray_failure_callbacks import send_ray_failure_callbacks

    claims = [
        RayCallbackClaim(claimed=2, callbacks=[]),
        RayCallbackClaim(claimed=2, callbacks=[_orphan_callback("task-1")]),
        RayCallbackClaim(claimed=1, callbacks=[_orphan_callback("task-2")]),
    ]
    repo = SimpleNamespace(claim_ray_failure_callbacks=AsyncMock(side_effect=claims))
    sender = AsyncMock()

    assert await send_ray_failure_callbacks(repo, sender, batch_size=2, max_batches=5) == 5

    assert repo.claim_ray_failure_callbacks.await_count == 3
    assert sorted(call.args[2] for call in sender.await_args_list) == ["file-task-1", "file-task-2"]


@pytest.mark.asyncio
async def test_a_failing_claim_is_logged_and_left_to_the_next_pass(monkeypatch) -> None:
    from services.workers.ray_failure_callbacks import send_ray_failure_callbacks

    repo = _OrphanCallbackRepo([])
    repo.claim_ray_failure_callbacks = AsyncMock(side_effect=ConnectionResetError("postgres went away"))
    sender = AsyncMock()

    assert await send_ray_failure_callbacks(repo, sender) == 0
    sender.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_reconcile_pass_does_not_wait_for_a_slow_callback_target(monkeypatch) -> None:
    """Recovery awaits the pass before it watches the live tasks again."""
    import services.workers.indexing_callback as indexing_callback

    release = asyncio.Event()
    sending = asyncio.Event()
    started: list[str] = []

    async def sender(url, partition, file_id, status, **kwargs):
        started.append(file_id)
        sending.set()
        await release.wait()

    monkeypatch.setattr(indexing_callback, "send_indexing_callback", sender)
    repo = _OrphanCallbackRepo([_orphan_callback("task-1")])
    tracker = _tracker_with_repo(repo)

    await asyncio.wait_for(tracker.reconcile_jobs([]), timeout=1)
    await asyncio.wait_for(sending.wait(), timeout=1)
    # A second pass while the first send runs leaves it be: one sender at a time.
    await asyncio.wait_for(tracker.reconcile_jobs([]), timeout=1)

    assert started == ["file-task-1"]
    assert repo.claims == [32]
    release.set()
    await tracker._failure_callbacks


@pytest.mark.asyncio
async def test_recover_settles_jobs_a_restart_orphaned() -> None:
    repo = _FakeJobRepo()
    tsm = _task_state_manager(all_info={"task-live": {"state": "QUEUED", "details": {}}})
    tsm.get_object_ref.remote.return_value = {"ref": object()}

    with patch("services.workers.task_completion.ray.get_actor", return_value=tsm):
        tracker = _tracker_with_repo(repo)
        await tracker.recover()

    assert repo.failed_calls[0]["active_ids"] == ["task-live"]
    assert "restart" in repo.failed_calls[0]["error"]
    assert repo.failed_calls[0]["before"] is not None  # recent rows are spared


@pytest.mark.asyncio
async def test_recover_starts_the_periodic_reconcile_loop(monkeypatch) -> None:
    """recover() only runs once per process start, so without a periodic
    sweep a task orphaned inside the grace window it skipped would never be
    revisited until the next restart."""
    from services.workers import task_completion

    started = []
    release = asyncio.Event()

    async def fake_periodic_reconcile(self, interval=None):
        started.append(1)
        await release.wait()

    monkeypatch.setattr(task_completion.TaskCompletionTracker, "_periodic_reconcile", fake_periodic_reconcile)
    repo = _FakeJobRepo()
    tsm = _task_state_manager()

    with patch("services.workers.task_completion.ray.get_actor", return_value=tsm):
        tracker = _tracker_with_repo(repo)
        await tracker.recover()
        await tracker.recover()

    assert started == [1]  # second recover() found the loop still running

    release.set()
    await tracker._reconcile_loop


@pytest.mark.asyncio
async def test_periodic_reconcile_keeps_sweeping_until_cancelled() -> None:
    repo = _FakeJobRepo()
    tracker = _tracker_with_repo(repo)
    tracker._task_state_manager = MagicMock()
    tracker._call_task_state = AsyncMock(return_value={"task-live": {}})

    calls = []

    async def fake_reconcile_jobs(active_ids):
        calls.append(list(active_ids))
        if len(calls) >= 2:
            raise asyncio.CancelledError()

    tracker.reconcile_jobs = fake_reconcile_jobs

    with pytest.raises(asyncio.CancelledError):
        await tracker._periodic_reconcile(interval=0)

    assert len(calls) == 2
    assert calls[0] == ["task-live"]


@pytest.mark.asyncio
async def test_periodic_reconcile_retries_unrecorded_terminal_outcomes() -> None:
    repo = _FakeJobRepo()
    tracker = _tracker_with_repo(repo)
    tracker._task_state_manager = MagicMock()
    tracker._call_task_state = AsyncMock(
        return_value={
            "task-pending": {"state": "COMPLETED", "details": {"metadata": {}}},
            "task-recorded": {
                "state": "COMPLETED",
                "details": {"metadata": {"_openrag_job_finished_at": "2026-11-09T12:00:00+00:00"}},
            },
            "task-queued": {"state": "COMPLETED", "details": {"metadata": {}}},
        }
    )
    tracker._pending_settlements["task-queued"] = (MagicMock(), True)
    scheduled = []

    def schedule(task_id):
        scheduled.append(task_id)
        raise asyncio.CancelledError()

    tracker._schedule_terminal_settlement = schedule

    with pytest.raises(asyncio.CancelledError):
        await tracker._periodic_reconcile(interval=0)

    assert scheduled == ["task-pending"]


@pytest.mark.asyncio
async def test_periodic_reconcile_retries_cancelled_worker_fence_cleanup() -> None:
    tracker = _tracker_with_repo(_FakeJobRepo())
    tracker._task_state_manager = MagicMock()
    tracker._call_task_state = AsyncMock(
        return_value={
            "task-cancel-cleanup": {
                "state": "CANCELLED",
                "details": {"metadata": {"_openrag_job_finished_at": "2026-11-09T12:00:00+00:00"}},
                "worker_submitted": True,
            }
        }
    )
    scheduled = []

    def schedule(task_id):
        scheduled.append(task_id)
        raise asyncio.CancelledError()

    tracker._schedule_terminal_settlement = schedule

    with pytest.raises(asyncio.CancelledError):
        await tracker._periodic_reconcile(interval=0)

    assert scheduled == ["task-cancel-cleanup"]


@pytest.mark.asyncio
async def test_recovered_terminal_settlement_retries_cancellation_cleanup() -> None:
    from services.workers.task_completion import TaskCompletionTracker

    tracker = TaskCompletionTracker()
    tracker._record_finished_at = AsyncMock(return_value=True)
    tracker._finish_cancellation = AsyncMock()

    await tracker._recover_terminal_settlement("task-1")

    tracker._record_finished_at.assert_awaited_once_with("task-1")
    tracker._finish_cancellation.assert_awaited_once_with("task-1")


@pytest.mark.asyncio
async def test_settled_job_read_rides_out_the_cancel_state_write_race(monkeypatch) -> None:
    """A cancel writes CANCELLED right after the same worker ref this method
    is settling for also finishes. A read landing in that gap must not read
    the pre-cancel state and conclude there is nothing to persist yet."""
    from core.models.catalog import DocumentStatus
    from services.workers import task_completion

    monkeypatch.setattr(task_completion, "_SETTLED_STATE_POLL_INTERVAL_SECONDS", 0)
    repo = _FakeJobRepo()
    tsm = _task_state_manager()
    tsm.get_state.remote.side_effect = ["SERIALIZING", "SERIALIZING", "CANCELLED"]
    tsm.get_details.remote.return_value = {
        "file_id": "file-1",
        "partition": "tenant-a",
        "metadata": {},
        "user_id": 42,
    }

    with patch("services.workers.task_completion.ray.get_actor", return_value=tsm):
        tracker = _tracker_with_repo(repo)
        await tracker._record_finished_at("task-1")

    assert len(repo.saved) == 1
    assert repo.saved[0].status == DocumentStatus.CANCELLED


@pytest.mark.asyncio
async def test_settled_job_read_gives_up_after_bounded_polling(monkeypatch) -> None:
    """A task that is genuinely still active (no race, no cancel in flight)
    must still be treated as having nothing to persist yet, not hang."""
    from services.workers import task_completion

    monkeypatch.setattr(task_completion, "_SETTLED_STATE_POLL_INTERVAL_SECONDS", 0)
    repo = _FakeJobRepo()
    tsm = _task_state_manager(state="SERIALIZING")

    with patch("services.workers.task_completion.ray.get_actor", return_value=tsm):
        tracker = _tracker_with_repo(repo)
        result = await tracker._record_settled_job("task-1", {"partition": "tenant-a"})

    assert result is True
    assert repo.saved == []


@pytest.mark.asyncio
async def test_recover_refless_stops_once_the_actor_forgets_the_task() -> None:
    from services.workers.task_completion import TaskCompletionTracker

    # get_details, get_state and get_object_ref all return None for a task the
    # actor no longer knows about (evicted, or never admitted on this
    # generation), and expire_refless_task_if_stale returns False. None of
    # recover_refless's exit conditions can fire on those reads, so without an
    # explicit check it polled forever. asyncio.sleep raising here proves the
    # method returned on the first read instead of ever reaching the poll.
    tsm = _task_state_manager()
    tsm.get_details.remote.return_value = None

    async def _fail_if_it_polls(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("recover_refless polled instead of returning on a forgotten task")

    with (
        patch("services.workers.task_completion.ray.get_actor", return_value=tsm),
        patch("services.workers.task_completion.asyncio.sleep", _fail_if_it_polls),
    ):
        tracker = TaskCompletionTracker()
        await asyncio.wait_for(tracker.recover_refless("ghost-task", poll_interval=0), timeout=1)

    tsm.get_details.remote.assert_awaited_once_with("ghost-task")
    tsm.get_state.remote.assert_not_awaited()
    tsm.get_object_ref.remote.assert_not_awaited()
    tsm.expire_refless_task_if_stale.remote.assert_not_awaited()


def _owner_died_error() -> BaseException:
    from ray.exceptions import OwnerDiedError

    return OwnerDiedError("00" * 28, owner_address=None, call_site="")


def _settled_details() -> dict[str, Any]:
    return {"file_id": "file-1", "partition": "tenant-a", "metadata": {}, "user_id": 42}


async def _track_until_settled(tsm: MagicMock, outcome: BaseException) -> None:
    from services.workers.task_completion import TaskCompletionTracker

    ref = asyncio.get_running_loop().create_future()
    with patch("services.workers.task_completion.ray.get_actor", return_value=tsm):
        tracker = TaskCompletionTracker()
        watch = asyncio.create_task(tracker.track("task-1", {"ref": ref}))
        await asyncio.sleep(0)
        ref.set_exception(outcome)
        await watch


@pytest.mark.asyncio
async def test_tracker_holds_the_finished_stamp_while_an_orphaned_worker_runs(monkeypatch) -> None:
    """OwnerDiedError means the pool actor died, not the worker: the stamp would release its file."""
    from services.workers import task_completion

    monkeypatch.setattr(task_completion, "_ORPHANED_WORKER_POLL_SECONDS", 0)
    tsm = _task_state_manager()
    tsm.get_details.remote.return_value = _settled_details()
    stamped_after: list[int] = []
    tsm.has_worker_settled = _remote_mock()
    tsm.has_worker_settled.remote.side_effect = [False, False, True]
    tsm.set_details.remote.side_effect = lambda *_a, **_k: stamped_after.append(
        tsm.has_worker_settled.remote.await_count
    )

    await _track_until_settled(tsm, _owner_died_error())

    assert tsm.has_worker_settled.remote.await_count == 3
    tsm.has_worker_settled.remote.assert_awaited_with("task-1")
    assert stamped_after == [3]
    tsm.finish_cancellation.remote.assert_awaited_once_with("task-1")


@pytest.mark.asyncio
async def test_tracker_stamps_an_orphaned_task_once_its_dead_worker_lease_lapsed() -> None:
    tsm = _task_state_manager()
    tsm.get_details.remote.return_value = _settled_details()
    tsm.has_worker_settled = _remote_mock(True)

    await _track_until_settled(tsm, _owner_died_error())

    tsm.has_worker_settled.remote.assert_awaited_once_with("task-1")
    tsm.set_details.remote.assert_awaited_once()


@pytest.mark.asyncio
async def test_tracker_does_not_probe_the_lease_when_the_worker_itself_failed() -> None:
    from ray.exceptions import ActorDiedError

    tsm = _task_state_manager()
    tsm.get_details.remote.return_value = _settled_details()
    tsm.has_worker_settled = _remote_mock(False)

    await _track_until_settled(tsm, ActorDiedError())

    tsm.has_worker_settled.remote.assert_not_awaited()
    tsm.set_details.remote.assert_awaited_once()


@pytest.mark.asyncio
async def test_tracker_keeps_the_previous_behaviour_against_an_actor_without_the_lease_check() -> None:
    tsm = _task_state_manager()
    tsm.get_details.remote.return_value = _settled_details()
    del tsm.has_worker_settled

    await _track_until_settled(tsm, _owner_died_error())

    tsm.set_details.remote.assert_awaited_once()


@pytest.mark.asyncio
async def test_tracker_warns_while_an_orphaned_worker_holds_its_file(monkeypatch) -> None:
    """Once after five minutes, then every half hour: the file stays held, so it must not be silent."""
    from services.workers import task_completion
    from services.workers.task_completion import TaskCompletionTracker

    clock = [0.0]
    monkeypatch.setattr(task_completion, "_ORPHANED_WORKER_POLL_SECONDS", 0)
    monkeypatch.setattr(task_completion, "monotonic", lambda: clock[0])
    polls = iter([False] * 40 + [True])

    def has_worker_settled(_task_id: str) -> bool:
        clock[0] += 120.0
        return next(polls)

    tsm = _task_state_manager()
    tsm.has_worker_settled = _remote_mock()
    tsm.has_worker_settled.remote.side_effect = has_worker_settled
    with patch("services.workers.task_completion.ray.get_actor", return_value=tsm):
        tracker = TaskCompletionTracker()
        tracker._logger = MagicMock()
        await tracker._await_orphaned_worker("task-1", _owner_died_error())

    waits = [call.kwargs["waited_seconds"] for call in tracker._logger.warning.call_args_list]
    assert waits == [360, 2160, 3960]


@pytest.mark.asyncio
async def test_tracker_warns_that_an_actor_without_the_lease_check_needs_a_ray_restart() -> None:
    from services.workers.task_completion import TaskCompletionTracker

    tsm = _task_state_manager()
    del tsm.has_worker_settled
    with patch("services.workers.task_completion.ray.get_actor", return_value=tsm):
        tracker = TaskCompletionTracker()
        tracker._logger = MagicMock()
        await tracker._await_orphaned_worker("task-1", _owner_died_error())

    tracker._logger.warning.assert_called_once()
    assert "restart the Ray cluster" in tracker._logger.warning.call_args.args[0]


@pytest.mark.asyncio
async def test_tracker_keeps_polling_an_orphaned_worker_past_a_failed_read(monkeypatch) -> None:
    """One failed read must not end the wait and drop the finished stamp until the next restart."""
    from services.workers import task_completion

    monkeypatch.setattr(task_completion, "_ORPHANED_WORKER_POLL_SECONDS", 0)
    tsm = _task_state_manager()
    tsm.get_details.remote.return_value = _settled_details()
    tsm.has_worker_settled = _remote_mock()
    tsm.has_worker_settled.remote.side_effect = [False, TimeoutError("busy"), True]

    await _track_until_settled(tsm, _owner_died_error())

    assert tsm.has_worker_settled.remote.await_count == 3
    tsm.set_details.remote.assert_awaited_once()


# ── #664: the quota slot of a dispatched task ─────────────────────────


def _cancelled_before_start() -> BaseException:
    from ray.exceptions import TaskCancelledError

    return TaskCancelledError()


@pytest.mark.parametrize(
    "outcome",
    [None, RuntimeError("parser failed"), "cancelled", "actor-died"],
    ids=["completed", "worker-failed", "cancelled-before-start", "worker-died"],
)
@pytest.mark.asyncio
async def test_a_settled_task_gives_its_file_slot_back(user_repo, outcome) -> None:
    """Every outcome reaches the release; one that wrote its file consumed the slot, so it is a no-op there.

    ``cancelled`` is the case nothing inside the worker can cover: ``ray.cancel``
    retires a task that never started, so only the ref settling says so.
    """
    from ray.exceptions import ActorDiedError
    from services.workers.task_completion import TaskCompletionTracker

    ref = asyncio.get_running_loop().create_future()
    tsm = _task_state_manager()
    tsm.get_details.remote.return_value = _settled_details()
    with patch("services.workers.task_completion.ray.get_actor", return_value=tsm):
        tracker = TaskCompletionTracker()
        watch = asyncio.create_task(tracker.track("task-1", {"ref": ref}))
        await asyncio.sleep(0)
        assert user_repo.released == []
        if outcome is None:
            ref.set_result({"stored_count": 1})
        elif outcome == "cancelled":
            ref.set_exception(_cancelled_before_start())
        elif outcome == "actor-died":
            ref.set_exception(ActorDiedError())
        else:
            ref.set_exception(outcome)
        await watch

    assert user_repo.released == ["task-1"]
    tsm.finish_cancellation.remote.assert_awaited_once_with("task-1")


@pytest.mark.asyncio
async def test_an_orphaned_worker_keeps_its_slot_until_it_settles(user_repo, monkeypatch) -> None:
    """OwnerDiedError: the worker may still write its file, so the slot waits for its lease."""
    from services.workers import task_completion

    monkeypatch.setattr(task_completion, "_ORPHANED_WORKER_POLL_SECONDS", 0)
    tsm = _task_state_manager()
    tsm.get_details.remote.return_value = _settled_details()
    released_after: list[int] = []
    tsm.has_worker_settled = _remote_mock()
    tsm.has_worker_settled.remote.side_effect = [False, True]
    original = user_repo.release_file_slot

    async def release(reservation_id: str) -> bool:
        released_after.append(tsm.has_worker_settled.remote.await_count)
        return await original(reservation_id)

    user_repo.release_file_slot = release

    await _track_until_settled(tsm, _owner_died_error())

    assert released_after == [2]


@pytest.mark.asyncio
async def test_a_failed_slot_release_does_not_stop_the_settlement(user_repo) -> None:
    user_repo.release_file_slot = AsyncMock(side_effect=RuntimeError("postgres down"))
    tsm = _task_state_manager()
    tsm.get_details.remote.return_value = _settled_details()

    await _track_until_settled(tsm, RuntimeError("parser failed"))

    user_repo.release_file_slot.assert_awaited_once_with("task-1")
    tsm.set_details.remote.assert_awaited_once()
    tsm.finish_cancellation.remote.assert_awaited_once_with("task-1")


@pytest.mark.asyncio
async def test_the_slot_sweep_keeps_live_tasks_and_releases_settled_ones(user_repo) -> None:
    from services.workers import task_completion

    tracker = task_completion.TaskCompletionTracker()

    await tracker.reconcile_file_slots(
        {
            "queued": {"state": "QUEUED"},
            "running": {"state": "SERIALIZING"},
            "registering": {"state": None},
            "done": {"state": "COMPLETED"},
            "failed": {"state": "FAILED"},
            "cancelled": {"state": "CANCELLED"},
        }
    )

    (sweep,) = user_repo.sweeps
    assert sweep["live_ids"] == ["queued", "registering", "running"]
    assert sweep["settled_ids"] == ["cancelled", "done", "failed"]
    # Without a cutoff, slots the actor does not know are all spared: only
    # settled tasks give theirs back.
    assert sweep["created_before"] is None


@pytest.mark.asyncio
async def test_the_slot_sweep_keeps_a_cancelled_task_whose_worker_has_not_settled(user_repo) -> None:
    """A cancelled worker that was submitted may still insert its file (#664).

    Recovery treats it as running until ``finished_at`` is recorded, so its
    slot stays until then.
    """
    from services.workers.task_completion import TASK_FINISHED_AT_METADATA_KEY, TaskCompletionTracker

    finished = {"metadata": {TASK_FINISHED_AT_METADATA_KEY: "2026-01-01T00:00:00+00:00"}}
    await TaskCompletionTracker().reconcile_file_slots(
        {
            "unsettled": {"state": "CANCELLED", "worker_submitted": True, "details": {"metadata": {}}},
            "settled": {"state": "CANCELLED", "worker_submitted": True, "details": finished},
            "never-submitted": {"state": "CANCELLED", "worker_submitted": False},
        }
    )

    (sweep,) = user_repo.sweeps
    assert sweep["live_ids"] == ["unsettled"]
    assert sweep["settled_ids"] == ["never-submitted", "settled"]


@pytest.mark.asyncio
async def test_the_slot_sweep_releases_a_stamped_task_left_non_terminal(user_repo) -> None:
    """An orphaned worker's lost state writes leave it SERIALIZING after it settled.

    ``track`` stamps ``finished_at`` once the worker settles; if releasing its
    slot failed then, the stamp is what lets the sweep give the slot back.
    """
    from services.workers.task_completion import TASK_FINISHED_AT_METADATA_KEY, TaskCompletionTracker

    finished = {"metadata": {TASK_FINISHED_AT_METADATA_KEY: "2026-01-01T00:00:00+00:00"}}
    await TaskCompletionTracker().reconcile_file_slots(
        {
            "stamped": {"state": "SERIALIZING", "details": finished},
            "running": {"state": "SERIALIZING", "details": {"metadata": {}}},
        }
    )

    (sweep,) = user_repo.sweeps
    assert sweep["live_ids"] == ["running"]
    assert sweep["settled_ids"] == ["stamped"]


@pytest.mark.asyncio
async def test_a_failed_slot_sweep_is_swallowed(user_repo) -> None:
    from services.workers.task_completion import TaskCompletionTracker

    user_repo.release_stale_file_slots = AsyncMock(side_effect=RuntimeError("postgres down"))

    await TaskCompletionTracker().reconcile_file_slots({"task-1": {"state": "FAILED"}})

    user_repo.release_stale_file_slots.assert_awaited_once()


@pytest.mark.asyncio
async def test_recover_sweeps_the_slots_a_restart_left_behind(user_repo) -> None:
    repo = _FakeJobRepo()
    tsm = _task_state_manager(
        all_info={
            "task-live": {"state": "QUEUED", "details": {}},
            "task-done": {"state": "FAILED", "details": {"metadata": {"_openrag_job_finished_at": "x"}}},
        }
    )
    tsm.get_object_ref.remote.return_value = {"ref": object()}

    all_info = tsm.get_all_info.remote.return_value
    cutoff_reads_at_snapshot: list[int] = []

    async def snapshot(*_args, **_kwargs):
        cutoff_reads_at_snapshot.append(len(user_repo.cutoff_reads))
        return all_info

    tsm.get_all_info.remote.side_effect = snapshot

    with patch("services.workers.task_completion.ray.get_actor", return_value=tsm):
        tracker = _tracker_with_repo(repo)
        await tracker.recover()

    (sweep,) = user_repo.sweeps
    assert sweep["live_ids"] == ["task-live"]
    assert sweep["settled_ids"] == ["task-done"]
    # The cutoff was read before the snapshot, and is the one the sweep used:
    # a slot taken after the snapshot is newer than it, so it keeps its grace.
    assert cutoff_reads_at_snapshot == [1]
    assert sweep["created_before"] == user_repo.cutoff_reads[0]


@pytest.mark.asyncio
async def test_the_periodic_reconcile_sweeps_slots_too(user_repo) -> None:
    repo = _FakeJobRepo()
    tracker = _tracker_with_repo(repo)
    snapshot = {"task-live": {"state": "SERIALIZING"}}
    tracker._task_state_manager = MagicMock()
    # The second fetch stops the loop, so a loop that skips the sweep still ends.
    tracker._call_task_state = AsyncMock(side_effect=[snapshot, asyncio.CancelledError()])
    swept: list[dict] = []

    async def reconcile_file_slots(all_info, *, created_before):
        swept.append((all_info, created_before))

    tracker.reconcile_file_slots = reconcile_file_slots

    with pytest.raises(asyncio.CancelledError):
        await tracker._periodic_reconcile(interval=0)

    assert swept == [(snapshot, user_repo.cutoff_reads[0])]
    assert repo.failed_calls[0]["active_ids"] == ["task-live"]
