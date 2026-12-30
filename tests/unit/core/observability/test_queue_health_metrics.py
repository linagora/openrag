"""The queue's health gauges (leases, outage waits, unfinished commits) and its event counters."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from core.models.catalog import QUEUE_LANES
from core.observability import monitoring, queue_metrics
from core.ports.job_repo import QueueLaneHealth, QueueLaneStats

_GAUGES = {
    monitoring.JOBS_EXPIRED_LEASES: 1.0,
    monitoring.JOB_HEARTBEAT_LAG_SECONDS: 2.0,
    monitoring.JOBS_WAITING_DEPENDENCY: 3.0,
    monitoring.JOBS_OLDEST_WAITING_DEPENDENCY_SECONDS: 4.0,
    monitoring.JOBS_COMMITTED_UNFINISHED: 5.0,
    monitoring.JOBS_OLDEST_COMMITTED_UNFINISHED_SECONDS: 6.0,
}
_HEALTH = QueueLaneHealth(
    expired_leases=1,
    heartbeat_lag_seconds=2.0,
    waiting_on_dependency=3,
    oldest_dependency_wait_seconds=4.0,
    committed_unfinished=5,
    oldest_committed_unfinished_seconds=6.0,
)


def _samples(metric: Any) -> dict[str, float]:
    return {s.labels["lane"]: s.value for m in metric.collect() for s in m.samples if not s.name.endswith("_created")}


@pytest.fixture(autouse=True)
def _clean() -> Any:
    monitoring.clear_queue_lane_health()
    monitoring.clear_queue_lane_stats()
    yield
    monitoring.clear_queue_lane_health()
    monitoring.clear_queue_lane_stats()


class _Request:
    class app:  # noqa: N801 - a stand-in attribute, not a class in its own right
        class state:
            container = None


class _Service:
    def __init__(self, health: Any) -> None:
        self._health = health

    async def get_queue_lane_stats(self) -> Any:
        return {"cpu": QueueLaneStats(queued=7, oldest_waiting_seconds=1.0)}

    async def get_queue_lane_health(self) -> Any:
        if isinstance(self._health, BaseException):
            raise self._health
        if self._health is None:
            await asyncio.sleep(5)
        return self._health


def test_each_figure_goes_to_its_own_gauge() -> None:
    monitoring.set_queue_lane_health({"cpu": _HEALTH, "remote": QueueLaneHealth()})

    assert {gauge: _samples(gauge) for gauge in _GAUGES} == {
        gauge: {"cpu": value, "remote": 0.0} for gauge, value in _GAUGES.items()
    }


@pytest.mark.asyncio
async def test_the_refresh_publishes_what_the_service_read(monkeypatch: pytest.MonkeyPatch) -> None:
    import api.routers.admin.monitoring as route

    monkeypatch.setattr(route, "get_job_service", lambda _request: _Service({"cpu": _HEALTH}))
    await route._refresh_queue_lane_health(_Request())

    assert {gauge: _samples(gauge) for gauge in _GAUGES} == {gauge: {"cpu": v} for gauge, v in _GAUGES.items()}


@pytest.mark.asyncio
@pytest.mark.parametrize("health", [RuntimeError("postgres unreachable"), None], ids=["failing", "hung"])
async def test_an_unreadable_health_withdraws_its_gauges_and_not_kedas(
    monkeypatch: pytest.MonkeyPatch, health: Any
) -> None:
    """KEDA scales on the depth and the age: a slow health query must not take them away."""
    import api.routers.admin.monitoring as route

    async def no_tasks(_request: Any) -> None:
        return None

    monkeypatch.setattr(route, "_QUEUE_INFO_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(route, "_refresh_ingest_tasks", no_tasks)
    monkeypatch.setattr(route, "get_job_service", lambda _request: _Service(health))
    monitoring.set_queue_lane_health({"cpu": _HEALTH})

    await route._render_metrics(_Request())

    assert all(_samples(gauge) == {} for gauge in _GAUGES)
    assert _samples(monitoring.JOBS_QUEUED) == {"cpu": 7.0}


@pytest.mark.parametrize(
    "counter",
    [
        queue_metrics.JOBS_CLAIMED_TOTAL,
        queue_metrics.JOBS_RECLAIMED_TOTAL,
        queue_metrics.JOBS_POISON_TOTAL,
        queue_metrics.JOB_LEASE_LOST_TOTAL,
    ],
    ids=lambda counter: counter._name,
)
def test_every_lane_has_a_series_before_its_first_event(counter: Any) -> None:
    """``increase()`` misses an event whose series is first scraped at 1, and these are rare."""
    assert set(_samples(counter)) == set(QUEUE_LANES)
