"""``RayTaskState`` makes the worker's former calls to ``TaskStateManager``, and its ``jobs`` row writes, unchanged."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from core.models.catalog import DocumentStatus
from core.ports.task_state import TaskRef, TaskStatePort
from core.utils.failure_kind import Failure
from services.workers.ray_task_state import RayTaskState

TASK = TaskRef(task_id="t1", partition="p", file_id="f1", user_id=42)
FAILURE = Failure("fatal", "unexpected", retryable=False)


def _actor(**methods: AsyncMock) -> SimpleNamespace:
    return SimpleNamespace(**{name: SimpleNamespace(remote=remote) for name, remote in methods.items()})


class _Jobs:
    def __init__(self, *, raises: bool = False, drop_raises: bool = False) -> None:
        self.saved: list[Any] = []
        self.dropped: list[str] = []
        self._raises = raises
        self._drop_raises = drop_raises

    async def upsert_job(self, job: Any) -> Any:
        if self._raises:
            raise RuntimeError("postgres is down")
        self.saved.append(job)
        return job

    async def drop_ray_callback(self, job_id: str) -> bool:
        if self._drop_raises:
            raise RuntimeError("postgres is down")
        self.dropped.append(job_id)
        return True


@pytest.fixture
def retried(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Each call goes through the actor-reconstruction retry, under its former description."""
    descriptions: list[str] = []

    async def retry(submit, task_description: str = ""):
        descriptions.append(task_description)
        return await submit()

    monkeypatch.setattr("services.workers.ray_task_state.retry_idempotent_ray_actor_method", retry)
    return descriptions


def test_it_is_a_task_state_port() -> None:
    assert isinstance(RayTaskState(object()), TaskStatePort)


@pytest.mark.asyncio
@pytest.mark.parametrize(("answer", "started"), [(True, True), (None, True), (False, False)])
async def test_start_sets_serializing_and_is_false_only_for_a_fenced_task(retried, answer, started) -> None:
    set_state = AsyncMock(return_value=answer)

    assert await RayTaskState(_actor(set_state=set_state)).start(TASK) is started

    set_state.assert_awaited_once_with("t1", "SERIALIZING")
    assert retried == ["set_state(t1, SERIALIZING)"]


@pytest.mark.asyncio
async def test_start_stamps_the_jobs_row_with_its_start(retried) -> None:
    jobs = _Jobs()

    assert await RayTaskState(_actor(set_state=AsyncMock(return_value=True)), job_repo=jobs).start(TASK)

    [job] = jobs.saved
    assert (job.id, job.status, job.partition, job.file_id, job.user_id) == (
        "t1",
        DocumentStatus.SERIALIZING,
        "p",
        "f1",
        42,
    )
    assert (job.stage_tracking_version, job.completed_at) == (1, None)
    assert job.started_at is not None


@pytest.mark.asyncio
async def test_a_task_fenced_before_it_started_gets_no_start_stamp(retried) -> None:
    jobs = _Jobs()

    assert not await RayTaskState(_actor(set_state=AsyncMock(return_value=False)), job_repo=jobs).start(TASK)

    assert jobs.saved == []


@pytest.mark.asyncio
async def test_a_failed_row_write_does_not_fail_the_start(retried) -> None:
    """History is best effort: a Postgres outage must not lose the document."""
    state = RayTaskState(_actor(set_state=AsyncMock(return_value=True)), job_repo=_Jobs(raises=True))

    assert await state.start(TASK)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answer", "outcome"),
    [
        ("completed", "completed"),
        ("cancelled", "cancelled"),
        ("rejected", "rejected"),
        (None, "rejected"),
        ({"unexpected": "shape"}, "rejected"),
    ],
)
async def test_complete_passes_the_degraded_stages_and_names_the_answer(retried, answer, outcome) -> None:
    complete = AsyncMock(return_value=answer)
    jobs = _Jobs()

    state = RayTaskState(_actor(complete_with_degraded_stages=complete), job_repo=jobs)
    assert await state.complete(TASK, ["topic_tags"]) == outcome

    complete.assert_awaited_once_with("t1", ["topic_tags"])
    assert retried == ["complete_with_degraded_stages(t1)"]
    assert jobs.saved == []


@pytest.mark.asyncio
async def test_a_completion_the_actor_no_longer_knows_repairs_the_jobs_row(retried) -> None:
    """The actor's receipt was evicted: the durable row is the record, and the task is complete."""
    jobs = _Jobs()
    state = RayTaskState(_actor(complete_with_degraded_stages=AsyncMock(return_value="missing")), job_repo=jobs)

    assert await state.complete(TASK, ["topic_tags"]) == "completed"

    [job] = jobs.saved
    assert (job.id, job.status, job.degraded_stages) == ("t1", DocumentStatus.COMPLETED, ["topic_tags"])
    assert job.completed_at is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("recorded", [True, False])
async def test_fail_uses_the_richest_transition_the_actor_offers(retried, recorded) -> None:
    with_reason = AsyncMock(return_value=recorded)
    without_reason = AsyncMock(return_value=True)
    actor = _actor(set_failed_with_reason_if_not_cancelled=with_reason, set_failed_if_not_cancelled=without_reason)
    actor._ray_actor_method_names = frozenset({"set_failed_with_reason_if_not_cancelled"})

    assert await RayTaskState(actor).fail(TASK, FAILURE, "Traceback ...", "ValueError: bad") is recorded

    with_reason.assert_awaited_once_with("t1", "Traceback ...", "ValueError: bad")
    without_reason.assert_not_awaited()
    assert retried == ["set_failed_if_not_cancelled(t1)"]


@pytest.mark.asyncio
async def test_fail_on_an_older_actor_records_the_traceback_only(retried) -> None:
    without_reason = AsyncMock(return_value=True)

    assert await RayTaskState(_actor(set_failed_if_not_cancelled=without_reason)).fail(
        TASK, FAILURE, "Traceback ...", "r"
    )

    without_reason.assert_awaited_once_with("t1", "Traceback ...")


@pytest.mark.asyncio
async def test_an_unreachable_actor_still_has_the_client_told_of_a_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """The Ray path has no other settler: the error callback is due even unrecorded. A start that can't
    reach the actor raises to the worker, which fails the run."""

    async def unreachable(submit, task_description: str = ""):
        raise RuntimeError("Worker service did not recover in time")

    monkeypatch.setattr("services.workers.ray_task_state.retry_idempotent_ray_actor_method", unreachable)
    state = RayTaskState(_actor(set_state=AsyncMock(), set_failed_if_not_cancelled=AsyncMock()))

    assert await state.fail(TASK, FAILURE, "tb", "reason") is True
    with pytest.raises(RuntimeError, match="did not recover"):
        await state.start(TASK)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answer", "dropped"),
    # Any other answer is "rejected": the worker fails the run, and that failure drops it if due.
    [("completed", ["t1"]), ("missing", ["t1"]), ("cancelled", []), ("rejected", []), (None, [])],
)
async def test_a_completion_that_sends_its_callback_drops_the_kept_one_first(retried, answer, dropped) -> None:
    """#1535: else a restart before the settle's write would send the client a second callback."""
    jobs = _Jobs()
    state = RayTaskState(_actor(complete_with_degraded_stages=AsyncMock(return_value=answer)), job_repo=jobs)

    await state.complete(TASK, [])

    assert jobs.dropped == dropped


@pytest.mark.asyncio
@pytest.mark.parametrize(("due", "dropped"), [(True, ["t1"]), (False, [])])
async def test_a_failure_whose_callback_is_due_drops_the_kept_one_first(retried, due, dropped) -> None:
    jobs = _Jobs()
    state = RayTaskState(_actor(set_failed_if_not_cancelled=AsyncMock(return_value=due)), job_repo=jobs)

    assert await state.fail(TASK, FAILURE, "tb", "reason") is due

    assert jobs.dropped == dropped


@pytest.mark.asyncio
async def test_a_failure_the_unreachable_actor_could_not_record_still_drops_the_kept_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its callback is due regardless, so the worker sends it: a restart must not send a second."""

    async def unreachable(submit, task_description: str = ""):
        raise RuntimeError("Worker service did not recover in time")

    monkeypatch.setattr("services.workers.ray_task_state.retry_idempotent_ray_actor_method", unreachable)
    jobs = _Jobs()
    state = RayTaskState(_actor(set_failed_if_not_cancelled=AsyncMock()), job_repo=jobs)

    assert await state.fail(TASK, FAILURE, "tb", "reason") is True
    assert jobs.dropped == ["t1"]


@pytest.mark.asyncio
async def test_a_failed_drop_does_not_stop_the_callback(retried) -> None:
    """It costs at most a duplicate callback after a restart."""
    jobs = _Jobs(drop_raises=True)
    complete = AsyncMock(return_value="completed")
    fail = AsyncMock(return_value=True)
    state = RayTaskState(
        _actor(complete_with_degraded_stages=complete, set_failed_if_not_cancelled=fail), job_repo=jobs
    )

    assert await state.complete(TASK, []) == "completed"
    assert await state.fail(TASK, FAILURE, "tb", "reason") is True
