"""3b's adapter audit against Postgres: a session dropped mid-call is a dependency outage (IDX_03B_SPEC section 6)."""

from __future__ import annotations

import asyncio
import urllib.parse

import asyncpg
import pytest
from core.models.catalog import DocumentStatus, IndexationJob
from core.utils.exceptions import PostgresUnavailableError
from core.utils.failure_kind import classify_failure
from services.persistence.job_repo import PgJobRepository

from .conftest import _TEST_DB_NAME, _admin_dsn
from .test_file_quota_reservations import _create_user

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="session")]


async def test_a_session_killed_under_a_settle_is_an_outage(postgres_store):
    await postgres_store.partition_repo.create_partition("audit")
    user_id = await _create_user(postgres_store, file_quota=5)
    job = IndexationJob(
        id="audit-job", partition="audit", file_id="f", user_id=user_id, lane="cpu", object_key="uploads/f"
    )
    await postgres_store.job_repo.enqueue(job, default_quota=5)
    [running] = await postgres_store.job_repo.claim_jobs(lanes=["cpu"], limit=1, owner="w", lease_seconds=90)

    dsn = urllib.parse.urlparse(_admin_dsn())._replace(path=f"/{_TEST_DB_NAME}").geturl()
    pool = await asyncpg.create_pool(dsn, min_size=1, max_size=1)
    holder = await asyncpg.connect(dsn)
    try:
        async with pool.acquire() as connection:
            backend = connection.get_server_pid()
        repository = PgJobRepository(lambda: pool)
        locked = holder.transaction()
        await locked.start()
        await holder.execute("SELECT 1 FROM file_fences WHERE holder_id = $1 FOR UPDATE", job.id)

        settle = asyncio.create_task(
            repository.settle_job(job_id=job.id, attempt=running.attempt, owner="w", status=DocumentStatus.COMPLETED)
        )
        async with asyncio.timeout(10):  # the settle waits on the fence lock
            while not await holder.fetchval(
                "SELECT wait_event_type = 'Lock' FROM pg_stat_activity WHERE pid = $1", backend
            ):
                await asyncio.sleep(0.05)
        await postgres_store.pool.execute("SELECT pg_terminate_backend($1)", backend)

        with pytest.raises(PostgresUnavailableError) as raised:
            await asyncio.wait_for(settle, timeout=10)
        await locked.rollback()

        driver = raised.value.__cause__  # the transaction's exit error, the dropped session behind it
        assert isinstance(driver.__cause__ or driver.__context__ or driver, asyncpg.exceptions.PostgresConnectionError)
        assert classify_failure(raised.value).error_code == "dependency_unavailable"
        # Nothing was settled: the job is still running for its worker to retry.
        assert (await postgres_store.job_repo.get_job(job.id)).status is DocumentStatus.SERIALIZING
    finally:
        await holder.close()
        await asyncio.wait_for(pool.close(), timeout=10)
