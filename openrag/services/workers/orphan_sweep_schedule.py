"""Run the orphan sweep on an interval, in one API process at a time (#1651).

Every API process tries to lead; one does, for as long as its Postgres session
lasts, and the others try again every minute. The leader keeps the lock between
rounds: taken per round, each replica would run its own round every interval,
and a round reads the chunks of every partition.

A new leader doesn't know when the last round ran, so it waits a few minutes
and runs one: a process that keeps restarting then never starts a scan, and a
deployment costs one extra round.
"""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING

from core.observability.monitoring import clear_orphan_sweep_stats, set_orphan_sweep_stats
from core.utils.logging import get_logger

if TYPE_CHECKING:
    from core.ports.leader_lock import LeaderLock
    from services.storage.orphan_sweep import OrphanSweeper

logger = get_logger()

#: Seconds from taking the lead, or from a failed round, to the next round.
FIRST_ROUND_DELAY_SECONDS = 300.0
#: Seconds between two tries to lead, and between two checks that the leader still does.
LEADER_CHECK_SECONDS = 60.0


class OrphanSweepSchedule:
    def __init__(
        self,
        sweeper: OrphanSweeper,
        lock: LeaderLock,
        *,
        interval_seconds: float,
        first_round_delay_seconds: float = FIRST_ROUND_DELAY_SECONDS,
        leader_check_seconds: float = LEADER_CHECK_SECONDS,
    ) -> None:
        self._sweeper = sweeper
        self._lock = lock
        self._interval_seconds = interval_seconds
        self._first_round_delay_seconds = first_round_delay_seconds
        self._leader_check_seconds = leader_check_seconds

    async def run_forever(self) -> None:
        while True:
            try:
                await self._lead()
            except Exception as exc:  # noqa: BLE001 - try again once Postgres is back
                logger.warning("Orphan sweep could not take its lock; will retry", error_type=type(exc).__name__)
            await asyncio.sleep(self._leader_check_seconds)

    async def _lead(self) -> None:
        """Run rounds until the lock is lost; return at once when another process holds it."""
        async with self._lock.try_hold() as session:
            if session is None:
                return
            logger.info("This process runs the orphan sweep", delete=self._sweeper.deletes)
            try:
                due = time.monotonic() + self._first_round_delay_seconds
                while await session.is_held():
                    left = due - time.monotonic()
                    if left > 0:
                        await asyncio.sleep(min(left, self._leader_check_seconds))
                        continue
                    due = await self._run_round() + time.monotonic()
            finally:
                # The next leader publishes its own; these would stay frozen beside them.
                clear_orphan_sweep_stats()

    async def _run_round(self) -> float:
        """One round, its counts published; returns the seconds to wait before the next."""
        started = time.monotonic()
        try:
            totals = await self._sweeper.run_once()
        except Exception as exc:  # noqa: BLE001 - e.g. the partitions could not be listed
            logger.warning("Orphan sweep round failed; will retry", error_type=type(exc).__name__)
            return self._first_round_delay_seconds
        set_orphan_sweep_stats(totals, delete=self._sweeper.deletes, duration_seconds=time.monotonic() - started)
        return self._interval_seconds


__all__ = ["OrphanSweepSchedule"]
