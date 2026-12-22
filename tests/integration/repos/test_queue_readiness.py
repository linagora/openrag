"""The queue backend's readiness check reads the jobs table (#1600)."""

from __future__ import annotations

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
