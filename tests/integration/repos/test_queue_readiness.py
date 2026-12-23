"""The queue backend's readiness check reads the jobs table (#1600)."""

from __future__ import annotations

import re

import asyncpg
import pytest
from services.persistence.job_repo import PgJobRepository

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="session")]


class _Rollback(Exception):
    pass


async def test_the_queue_is_readable_on_a_migrated_database(postgres_store):
    await postgres_store.job_repo.check_queue_readable()


async def test_a_missing_jobs_table_fails_the_check(postgres_store):
    async with postgres_store.pool.acquire() as conn:
        with pytest.raises(_Rollback):
            async with conn.transaction():
                await conn.execute("ALTER TABLE jobs RENAME TO jobs_hidden")
                with pytest.raises(asyncpg.UndefinedTableError):
                    await PgJobRepository(lambda: conn).check_queue_readable()
                raise _Rollback  # puts the table back


async def test_the_check_reads_one_entry_of_the_queues_index(postgres_store):
    """Readiness is probed all the time: the check may not scan the table, however many jobs it holds."""
    ran: list[str] = []

    class _Pool:
        async def fetchval(self, query, *args):
            ran.append(query)

    await PgJobRepository(lambda: _Pool()).check_queue_readable()

    [query] = ran
    async with postgres_store.pool.acquire() as conn:
        with pytest.raises(_Rollback):
            async with conn.transaction():
                # The planner picks by cost, from the statistics other tests left: on a
                # nearly empty table every index costs the same. So give it a table where
                # queued jobs are few among running and settled ones, and count it.
                await conn.execute("""
                    INSERT INTO jobs (id, partition, status, lane, file_id)
                    SELECT 'plan-' || n, 'planned', CASE WHEN n <= 5 THEN 'QUEUED' WHEN n <= 1000 THEN 'SERIALIZING'
                           ELSE 'COMPLETED' END, 'cpu', 'f' || n
                      FROM generate_series(1, 2000) AS n
                """)
                await conn.execute("ANALYZE jobs")
                plan = "\n".join(row[0] for row in await conn.fetch(f"EXPLAIN {query}"))
                raise _Rollback
    assert plan.startswith("Limit"), plan
    # Either index that holds only the queued jobs serves it; the planner picks by cost.
    assert re.search(r"Scan using ix_jobs_queue_(partition_)?claim on jobs", plan), plan


async def test_unfinished_partition_jobs_are_the_queues_queued_and_running_ones(postgres_store):
    """The 409 before an embedder change counts them: a running job as much as a queued one, and no Ray row."""
    async with postgres_store.pool.acquire() as conn:
        with pytest.raises(_Rollback):
            async with conn.transaction():
                await conn.execute("""
                    INSERT INTO jobs (id, partition, status, lane, file_id) VALUES
                        ('count-queued', 'counted', 'QUEUED', 'cpu', 'a'),
                        ('count-running', 'counted', 'SERIALIZING', 'cpu', 'b'),
                        ('count-completed', 'counted', 'COMPLETED', 'cpu', 'c'),
                        ('count-failed', 'counted', 'FAILED', 'cpu', 'd'),
                        ('count-cancelled', 'counted', 'CANCELLED', 'cpu', 'e'),
                        ('count-ray', 'counted', 'QUEUED', NULL, 'f'),
                        ('count-elsewhere', 'other', 'QUEUED', 'cpu', 'a')
                """)
                assert await PgJobRepository(lambda: conn).count_unfinished_partition_jobs("counted") == 2
                raise _Rollback
