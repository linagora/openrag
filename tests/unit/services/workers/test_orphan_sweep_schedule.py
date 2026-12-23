"""``OrphanSweepSchedule``: who runs the sweep's rounds, when, and what it publishes."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

import pytest
from core.observability import monitoring
from core.ports.leader_lock import LeaderLock, LeaderSession
from services.workers import orphan_sweep_schedule
from services.workers.orphan_sweep_schedule import OrphanSweepSchedule

INTERVAL = 6 * 3600.0
#: How far a test's clock goes before the schedule is stopped.
DAY = 24 * 3600.0


class _Clock:
    """Time that only passes when the schedule sleeps; stops it at ``until``."""

    def __init__(self, until: float) -> None:
        self.now = 0.0
        self.until = until

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        assert seconds > 0, "the schedule must not spin"
        self.now += seconds
        if self.now > self.until:
            raise asyncio.CancelledError


class _Lock(LeaderLock):
    def __init__(self, clock: _Clock, *, free_at: float = 0.0, lost_at: float = float("inf"), fails: int = 0) -> None:
        self.clock, self.free_at, self.lost_at, self.fails = clock, free_at, lost_at, fails
        self.holding = False

    @asynccontextmanager
    async def try_hold(self):
        if self.fails:
            self.fails -= 1
            raise ConnectionError("postgres down")
        if self.clock.now < self.free_at:
            yield None
            return
        lock = self

        class Session(LeaderSession):
            async def is_held(self) -> bool:
                if lock.clock.now >= lock.lost_at:
                    lock.lost_at = float("inf")
                    return False
                return True

        self.holding = True
        try:
            yield Session()
        finally:
            self.holding = False


class _Sweeper:
    deletes = False

    def __init__(self, clock: _Clock, lock: _Lock, *, takes: float = 0.0, fails: int = 0) -> None:
        self.clock, self.lock, self.takes, self.fails = clock, lock, takes, fails
        self.rounds: list[float] = []

    async def run_once(self) -> dict[str, int]:
        assert self.lock.holding, "a round ran without the lock"
        self.rounds.append(self.clock.now)
        self.clock.now += self.takes
        if self.fails:
            self.fails -= 1
            raise RuntimeError("postgres down")
        keys = ("orphan_chunks", "replaced_chunks", "provisional_chunks", "newer_chunks")
        return {**dict.fromkeys(keys, 1), "unverified_files": 0, "failed_partitions": 0}


async def _run(monkeypatch, clock: _Clock, sweeper: _Sweeper, lock: _Lock) -> None:
    monkeypatch.setattr(orphan_sweep_schedule.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(orphan_sweep_schedule.asyncio, "sleep", clock.sleep)
    with pytest.raises(asyncio.CancelledError):
        await OrphanSweepSchedule(sweeper, lock, interval_seconds=INTERVAL).run_forever()


async def test_rounds_run_five_minutes_in_then_an_interval_after_the_last_ended(monkeypatch):
    clock = _Clock(until=DAY / 2)
    lock = _Lock(clock)
    sweeper = _Sweeper(clock, lock, takes=600.0)

    await _run(monkeypatch, clock, sweeper, lock)

    assert sweeper.rounds == [300.0, 300.0 + 600.0 + INTERVAL]
    assert not lock.holding, "a stopped process gives the lock back"


async def test_a_process_without_the_lock_sweeps_nothing_until_it_gets_it(monkeypatch):
    clock = _Clock(until=3600.0)
    lock = _Lock(clock, free_at=1200.0)
    sweeper = _Sweeper(clock, lock)

    await _run(monkeypatch, clock, sweeper, lock)

    assert sweeper.rounds == [1200.0 + 300.0]


async def test_a_lost_lock_stops_the_rounds_and_withdraws_the_counts(monkeypatch):
    clock = _Clock(until=1000.0)
    lock = _Lock(clock, lost_at=360.0)
    sweeper = _Sweeper(clock, lock)
    cleared: list[float] = []
    monkeypatch.setattr(orphan_sweep_schedule, "clear_orphan_sweep_stats", lambda: cleared.append(clock.now))

    await _run(monkeypatch, clock, sweeper, lock)

    # Lost at 360 s, led again a minute later, and waited its five minutes again.
    assert sweeper.rounds == [300.0, 360.0 + 60.0 + 300.0]
    assert cleared[0] == 360.0


async def test_a_failed_round_is_tried_again_in_five_minutes_not_in_six_hours(monkeypatch):
    clock = _Clock(until=3600.0)
    lock = _Lock(clock)
    sweeper = _Sweeper(clock, lock, fails=1)

    await _run(monkeypatch, clock, sweeper, lock)

    assert sweeper.rounds == [300.0, 600.0]


async def test_postgres_down_doesnt_end_the_schedule(monkeypatch):
    clock = _Clock(until=3600.0)
    lock = _Lock(clock, fails=2)
    sweeper = _Sweeper(clock, lock)

    await _run(monkeypatch, clock, sweeper, lock)

    assert sweeper.rounds == [60.0 + 60.0 + 300.0]


async def test_a_round_publishes_its_counts_and_its_duration(monkeypatch):
    clock = _Clock(until=1000.0)
    lock = _Lock(clock)
    sweeper = _Sweeper(clock, lock, takes=42.0)
    published = []
    monkeypatch.setattr(
        orphan_sweep_schedule, "set_orphan_sweep_stats", lambda totals, **kwargs: published.append((totals, kwargs))
    )

    await _run(monkeypatch, clock, sweeper, lock)

    ((totals, kwargs),) = published
    assert totals["orphan_chunks"] == 1
    assert kwargs == {"delete": False, "duration_seconds": 42.0}
    assert "openrag_orphan_sweep_chunks{" not in monitoring.get_metrics().decode()
