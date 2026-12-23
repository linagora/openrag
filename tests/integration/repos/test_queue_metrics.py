"""The queue's metrics against a real ``jobs`` table."""

from __future__ import annotations

import pytest
from services.persistence.job_repo import _TERMINAL_STATUSES

from .test_job_recovery import (
    _enqueue,
    submission,  # noqa: F401 - a fixture
)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="session")]


async def _age(store, job_id: str, seconds: int) -> None:
    await store.pool.execute(
        "UPDATE jobs SET available_at = clock_timestamp() - make_interval(secs => $2) WHERE id = $1",
        job_id,
        float(seconds),
    )


# --- The age, walked in order (#1703) -------------------------------------------


async def test_the_age_is_the_oldest_across_priorities_and_lanes(postgres_store, submission):  # noqa: F811
    """The walk goes one priority at a time: the oldest job may have any of them."""
    for index, (priority, lane, age) in enumerate(
        [(5, "cpu", 10), (0, "cpu", 300), (-3, "cpu", 200), (0, "remote", 50), (2, "remote", 70)]
    ):
        job = await _enqueue(postgres_store, submission, index, priority=priority, lane=lane)
        await _age(postgres_store, job.id, age)

    stats = await postgres_store.job_repo.queue_lane_stats()

    assert {lane: s.queued for lane, s in stats.items()} == {"cpu": 3, "remote": 2}
    assert 299 <= stats["cpu"].oldest_waiting_seconds < 330
    assert 69 <= stats["remote"].oldest_waiting_seconds < 100


async def test_the_age_does_not_read_the_queue_behind_the_oldest_claimable_job(postgres_store, submission):  # noqa: F811
    """#1703: the fence and payload conditions, on every queued job, took seconds on a deep queue."""
    first = await _enqueue(postgres_store, submission, "first")
    await postgres_store.pool.execute(
        """
        INSERT INTO jobs (id, partition, file_id, status, lane, payload, partition_id, available_at)
        SELECT 'deep-' || g, partition, 'deep-' || g, 'QUEUED', 'cpu', '{"replace": true}', partition_id,
               clock_timestamp() - interval '1 minute'
          FROM jobs, generate_series(1, 5000) g WHERE id = $1
        """,
        first.id,
    )
    await _age(postgres_store, first.id, 600)
    await postgres_store.pool.execute("ANALYZE jobs")
    queries: list[tuple[str, tuple]] = []

    class _Pool:
        async def fetch(self, query, *args):
            queries.append((query, args))
            return []

    repo = postgres_store.job_repo
    real, repo._pool_getter = repo._pool_getter, lambda: _Pool()
    try:
        await repo.queue_lane_stats()
    finally:
        repo._pool_getter = real
    [(query, args)] = queries
    assert args[0] == _TERMINAL_STATUSES
    plan = "\n".join(
        row[0] for row in await postgres_store.pool.fetch(f"EXPLAIN (ANALYZE, TIMING OFF, COSTS OFF) {query}", *args)
    )

    # One fence probe at most: the walk stopped at the first claimable job.
    probes = [line for line in plan.splitlines() if "file_fences" in line]
    assert probes and all("loops=1)" in line or "never executed" in line for line in probes), plan
