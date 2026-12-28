"""``openrag_jobs_queued`` and ``openrag_jobs_oldest_queued_seconds``, sampled at scrape time.

Like ``openrag_ingest_tasks`` they are read from Postgres during a scrape, not counted, so what
these tests pin is the same: every lane is published, including empty ones, and a scrape that
cannot read the queue withdraws the series instead of failing or reporting a stale backlog (a
stale age would hold KEDA's scale-out up, or hide a stuck lane).
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from core.models.catalog import QUEUE_LANES
from core.observability import monitoring
from core.ports.job_repo import QueueLaneStats


def _samples(gauge) -> dict[str, float]:
    return {sample.labels["lane"]: sample.value for metric in gauge.collect() for sample in metric.samples}


@pytest.fixture(autouse=True)
def _reset_gauges():
    monitoring.clear_queue_lane_stats()
    yield
    monitoring.clear_queue_lane_stats()


def test_both_gauges_are_published_for_every_lane_given() -> None:
    monitoring.set_queue_lane_stats(
        {
            "cpu": QueueLaneStats(queued=12, oldest_waiting_seconds=340.5),
            "gpu-marker": QueueLaneStats(queued=0, oldest_waiting_seconds=None),
        }
    )

    assert _samples(monitoring.JOBS_QUEUED) == {"cpu": 12.0, "gpu-marker": 0.0}
    assert _samples(monitoring.JOBS_OLDEST_QUEUED_SECONDS) == {"cpu": 340.5, "gpu-marker": 0.0}


def test_a_lane_with_nothing_waiting_reports_an_age_of_zero_not_a_missing_series() -> None:
    """A job in its retry delay is queued but not waiting for a worker: it counts in the depth, not the age."""
    monitoring.set_queue_lane_stats({"remote": QueueLaneStats(queued=3, oldest_waiting_seconds=None)})

    assert _samples(monitoring.JOBS_QUEUED) == {"remote": 3.0}
    assert _samples(monitoring.JOBS_OLDEST_QUEUED_SECONDS) == {"remote": 0.0}


def test_clear_withdraws_both_series() -> None:
    monitoring.set_queue_lane_stats({"cpu": QueueLaneStats(queued=5, oldest_waiting_seconds=9.0)})
    monitoring.clear_queue_lane_stats()

    assert _samples(monitoring.JOBS_QUEUED) == {}
    assert _samples(monitoring.JOBS_OLDEST_QUEUED_SECONDS) == {}


# ---------------------------------------------------------------------------
# The scrape must survive the queue being unreadable
# ---------------------------------------------------------------------------


class _Request:
    class app:  # noqa: N801 - a stand-in attribute, not a class in its own right
        class state:
            container = None


class _Service:
    def __init__(self, result: Any = None, exc: BaseException | None = None, delay: float = 0.0) -> None:
        self._result, self._exc, self._delay = result, exc, delay

    async def get_queue_lane_stats(self) -> Any:
        if self._delay:
            await asyncio.sleep(self._delay)
        if self._exc is not None:
            raise self._exc
        return self._result


async def _refresh(monkeypatch: pytest.MonkeyPatch, service: Any) -> None:
    import api.routers.admin.monitoring as route

    monkeypatch.setattr(route, "get_job_service", lambda _request: service)
    await route._refresh_queue_lane_stats(_Request())


@pytest.mark.asyncio
async def test_a_readable_queue_populates_the_gauges(monkeypatch: pytest.MonkeyPatch) -> None:
    await _refresh(monkeypatch, _Service({"cpu": QueueLaneStats(queued=2, oldest_waiting_seconds=7.0)}))

    assert _samples(monitoring.JOBS_QUEUED) == {"cpu": 2.0}
    assert _samples(monitoring.JOBS_OLDEST_QUEUED_SECONDS) == {"cpu": 7.0}


@pytest.mark.asyncio
async def test_an_unreadable_queue_withdraws_the_series_and_does_not_fail_the_scrape(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monitoring.set_queue_lane_stats({"cpu": QueueLaneStats(queued=99, oldest_waiting_seconds=1e6)})

    await _refresh(monkeypatch, _Service(exc=RuntimeError("postgres unreachable")))

    assert _samples(monitoring.JOBS_QUEUED) == {}
    assert _samples(monitoring.JOBS_OLDEST_QUEUED_SECONDS) == {}


@pytest.mark.asyncio
async def test_a_degraded_boot_does_not_fail_the_scrape(monkeypatch: pytest.MonkeyPatch) -> None:
    import api.routers.admin.monitoring as route
    from fastapi import HTTPException

    def _raises(_request: Any) -> Any:
        raise HTTPException(status_code=503)

    monkeypatch.setattr(route, "get_job_service", _raises)
    await route._refresh_queue_lane_stats(_Request())

    assert _samples(monitoring.JOBS_QUEUED) == {}


@pytest.mark.asyncio
async def test_a_hung_database_is_bounded_by_the_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    import api.routers.admin.monitoring as route

    monkeypatch.setattr(route, "_QUEUE_INFO_TIMEOUT_SECONDS", 0.05)

    started = asyncio.get_running_loop().time()
    await _refresh(monkeypatch, _Service(delay=5.0))

    assert asyncio.get_running_loop().time() - started < 1.0
    assert _samples(monitoring.JOBS_QUEUED) == {}


@pytest.mark.asyncio
async def test_the_scrape_samples_the_queue(monkeypatch: pytest.MonkeyPatch) -> None:
    """Deleting the call from ``_render_metrics`` leaves the gauges forever absent: KEDA would see no data."""
    import api.routers.admin.monitoring as route

    sampled: list[str] = []

    async def _noop(_request: Any) -> None:
        return None

    async def _queue(_request: Any) -> None:
        sampled.append("queue")

    monkeypatch.setattr(route, "_refresh_ingest_tasks", _noop)

    async def _health(_request: Any) -> None:
        sampled.append("health")

    monkeypatch.setattr(route, "_refresh_queue_lane_stats", _queue)
    monkeypatch.setattr(route, "_refresh_queue_lane_health", _health)
    monkeypatch.setattr(route, "get_metrics", lambda: "")

    await route._render_metrics(_Request())

    assert sorted(sampled) == ["health", "queue"]


@pytest.mark.asyncio
async def test_the_scrape_waits_for_the_slower_sample_only_not_both_in_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    """CodeRabbit on #1680: the queue read must not add its own wait to the scrape's budget, nor to the lock
    the next scrape waits on. The samples run at once, so the scrape waits for the slower one."""
    import api.routers.admin.monitoring as route

    running: list[str] = []
    overlapped: list[bool] = []

    async def _sample(name: str) -> None:
        running.append(name)
        await asyncio.sleep(0.05)
        overlapped.append(len(running) == 3)

    async def _ingest(_request: Any) -> None:
        await _sample("ingest")

    async def _queue(_request: Any) -> None:
        await _sample("queue")

    async def _health(_request: Any) -> None:
        await _sample("health")

    monkeypatch.setattr(route, "_refresh_queue_lane_health", _health)
    monkeypatch.setattr(route, "_refresh_ingest_tasks", _ingest)
    monkeypatch.setattr(route, "_refresh_queue_lane_stats", _queue)
    monkeypatch.setattr(route, "get_metrics", lambda: "")

    await route._render_metrics(_Request())

    # All had started before any finished: no sample waited for another one.
    assert sorted(running) == ["health", "ingest", "queue"]
    assert overlapped == [True, True, True]


@pytest.mark.asyncio
@pytest.mark.parametrize("slow", ["_refresh_ingest_tasks", "_refresh_queue_lane_stats", "_refresh_queue_lane_health"])
async def test_a_cancelled_scrape_keeps_the_lock_until_every_sample_stopped(
    monkeypatch: pytest.MonkeyPatch, slow: str
) -> None:
    """A sample still cleaning up must not clear a gauge the next scrape has just set."""
    import api.routers.admin.monitoring as route

    started = asyncio.Event()
    lock_held_at_the_end: list[bool] = []

    async def _quick(_request: Any) -> None:
        await asyncio.sleep(60)

    async def _slow_to_stop(_request: Any) -> None:
        started.set()
        try:
            await asyncio.sleep(60)
        finally:
            await asyncio.sleep(0.05)
            lock_held_at_the_end.append(route._scrape_lock.locked())

    for sample in ("_refresh_ingest_tasks", "_refresh_queue_lane_stats", "_refresh_queue_lane_health"):
        monkeypatch.setattr(route, sample, _slow_to_stop if sample == slow else _quick)

    scrape = asyncio.create_task(route._render_metrics(_Request()))
    await started.wait()
    scrape.cancel()
    with pytest.raises(asyncio.CancelledError):
        await scrape

    assert lock_held_at_the_end == [True]


def test_the_lanes_are_a_closed_set() -> None:
    """The ``lane`` label is bounded by the code, which is what makes it safe to export."""
    assert set(QUEUE_LANES) == {"cpu", "gpu-marker", "gpu-docling", "remote"}
