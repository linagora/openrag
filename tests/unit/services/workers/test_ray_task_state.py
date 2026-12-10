"""``RayTaskState`` makes the worker's former calls to ``TaskStateManager``, unchanged."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from core.ports.task_state import TaskStatePort
from services.workers.ray_task_state import RayTaskState


def _actor(**methods: AsyncMock) -> SimpleNamespace:
    return SimpleNamespace(**{name: SimpleNamespace(remote=remote) for name, remote in methods.items()})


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

    assert await RayTaskState(_actor(set_state=set_state)).start("t1") is started

    set_state.assert_awaited_once_with("t1", "SERIALIZING")
    assert retried == ["set_state(t1, SERIALIZING)"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answer", "outcome"),
    [
        ("completed", "completed"),
        ("cancelled", "cancelled"),
        ("missing", "missing"),
        ("rejected", "rejected"),
        (None, "rejected"),
        ({"unexpected": "shape"}, "rejected"),
    ],
)
async def test_complete_passes_the_degraded_stages_and_names_the_answer(retried, answer, outcome) -> None:
    complete = AsyncMock(return_value=answer)

    assert await RayTaskState(_actor(complete_with_degraded_stages=complete)).complete("t1", ["topic_tags"]) == outcome

    complete.assert_awaited_once_with("t1", ["topic_tags"])
    assert retried == ["complete_with_degraded_stages(t1)"]


@pytest.mark.asyncio
@pytest.mark.parametrize("recorded", [True, False])
async def test_fail_uses_the_richest_transition_the_actor_offers(retried, recorded) -> None:
    with_reason = AsyncMock(return_value=recorded)
    without_reason = AsyncMock(return_value=True)
    actor = _actor(set_failed_with_reason_if_not_cancelled=with_reason, set_failed_if_not_cancelled=without_reason)
    actor._ray_actor_method_names = frozenset({"set_failed_with_reason_if_not_cancelled"})

    assert await RayTaskState(actor).fail("t1", "Traceback ...", "ValueError: bad") is recorded

    with_reason.assert_awaited_once_with("t1", "Traceback ...", "ValueError: bad")
    without_reason.assert_not_awaited()
    assert retried == ["set_failed_if_not_cancelled(t1)"]


@pytest.mark.asyncio
async def test_fail_on_an_older_actor_records_the_traceback_only(retried) -> None:
    without_reason = AsyncMock(return_value=True)

    assert await RayTaskState(_actor(set_failed_if_not_cancelled=without_reason)).fail("t1", "Traceback ...", "r")

    without_reason.assert_awaited_once_with("t1", "Traceback ...")


@pytest.mark.asyncio
async def test_an_unreachable_actor_raises_to_the_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    """The worker decides what an outage means (it still sends the error callback)."""

    async def unreachable(submit, task_description: str = ""):
        raise RuntimeError("Worker service did not recover in time")

    monkeypatch.setattr("services.workers.ray_task_state.retry_idempotent_ray_actor_method", unreachable)
    state = RayTaskState(_actor(set_state=AsyncMock(), set_failed_if_not_cancelled=AsyncMock()))

    with pytest.raises(RuntimeError, match="did not recover"):
        await state.start("t1")
    with pytest.raises(RuntimeError, match="did not recover"):
        await state.fail("t1", "tb", "reason")
