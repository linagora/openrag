"""3b's adapter audit against Postgres: a session dropped mid-call is a dependency outage (IDX_03B_SPEC section 6)."""

from __future__ import annotations

import asyncio
import urllib.parse

import asyncpg
import pytest
from core.models.catalog import DocumentStatus, IndexationJob
from core.utils.exceptions import PostgresError, PostgresUnavailableError
from core.utils.failure_kind import classify_failure
from services.persistence.errors import _translating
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


async def test_a_command_timeout_is_transient_and_a_pool_timeout_is_not_translated(postgres_store):
    """Review of #1574: asyncpg's own limit on a query is the server's ``statement_timeout`` seen from the
    client, so transient as that one is; a ``TimeoutError`` raised anywhere else is left as it is."""
    dsn = urllib.parse.urlparse(_admin_dsn())._replace(path=f"/{_TEST_DB_NAME}").geturl()
    pool = await asyncpg.create_pool(dsn, min_size=1, max_size=1)
    try:

        @_translating
        async def slow_query():
            return await pool.fetchval("SELECT pg_sleep(5)", timeout=0.2)

        with pytest.raises(PostgresError) as raised:
            await slow_query()
        assert type(raised.value) is PostgresError
        assert isinstance(raised.value.__cause__, TimeoutError)
        assert classify_failure(raised.value).error_code == "transient"

        @_translating
        async def no_free_connection():
            async with pool.acquire():
                await pool.acquire(timeout=0.2)

        with pytest.raises(TimeoutError):
            await no_free_connection()
    finally:
        await asyncio.wait_for(pool.close(), timeout=10)


async def test_a_database_that_refuses_on_every_address_requeues_the_job_uncharged(postgres_store, monkeypatch):
    """Review of #1574: a host resolving to ::1 and 127.0.0.1, both refusing. asyncio raises one OSError with
    no errno; it is a dependency outage, so the job goes back to the queue without a failure charged."""
    loop = asyncio.get_running_loop()
    resolve = loop.getaddrinfo

    async def both_addresses(host, port, *args, **kwargs):
        return await resolve("::1", port, *args, **kwargs) + await resolve("127.0.0.1", port, *args, **kwargs)

    @_translating
    async def connect():
        await asyncpg.connect("postgresql://user:secret@dual-stack-host:1/db", timeout=5)

    monkeypatch.setattr(loop, "getaddrinfo", both_addresses)
    with pytest.raises(PostgresUnavailableError) as raised:
        await connect()
    monkeypatch.undo()
    assert type(raised.value.__cause__) is OSError and raised.value.__cause__.errno is None

    await postgres_store.partition_repo.create_partition("refused")
    user_id = await _create_user(postgres_store, file_quota=5)
    job = IndexationJob(
        id="refused-job", partition="refused", file_id="f", user_id=user_id, lane="cpu", object_key="uploads/f"
    )
    await postgres_store.job_repo.enqueue(job, default_quota=5)
    [running] = await postgres_store.job_repo.claim_jobs(lanes=["cpu"], limit=1, owner="w", lease_seconds=90)
    outcome = await postgres_store.job_repo.fail_job(
        job_id=job.id,
        attempt=running.attempt,
        owner="w",
        error="Traceback ...",
        error_reason="PostgresUnavailableError",
        failure=classify_failure(raised.value),
    )

    assert outcome == "requeued"
    row = await postgres_store.pool.fetchrow("SELECT status, failures, error_code FROM jobs WHERE id = $1", job.id)
    assert (row["status"], row["failures"], row["error_code"]) == ("QUEUED", 0, "dependency_unavailable")


async def test_a_session_dropped_while_idle_between_two_commands_is_an_outage(postgres_store):
    """Review of #1574: a held session (a cleanup's, say) the server dropped between two commands."""
    dsn = urllib.parse.urlparse(_admin_dsn())._replace(path=f"/{_TEST_DB_NAME}").geturl()
    held = await asyncpg.connect(dsn)
    try:
        await held.fetchval("SELECT 1")
        await postgres_store.pool.execute("SELECT pg_terminate_backend($1)", held.get_server_pid())
        await asyncio.sleep(0.3)

        @_translating
        async def next_command():
            async with held.transaction():
                return await held.fetchval("SELECT 1")

        with pytest.raises(PostgresUnavailableError) as raised:
            await next_command()
        assert isinstance(raised.value.__cause__, asyncpg.exceptions.InterfaceError)
        assert classify_failure(raised.value).error_code == "dependency_unavailable"
    finally:
        await held.close()


async def test_dropped_pooled_cleanup_session_is_an_outage(postgres_store):
    from services.persistence.file_fence_repo import PgFileFenceRepository

    async with postgres_store.workspace_repo.cleanup_session("f", "p") as owned:
        held = owned._cleanup_conn
        closed = asyncio.Event()
        held.add_termination_listener(lambda _: closed.set())
        await postgres_store.pool.execute("SELECT pg_terminate_backend($1)", held.get_server_pid())
        await asyncio.wait_for(closed.wait(), timeout=5)
        with pytest.raises(PostgresUnavailableError):
            await owned.finalize_claimed_file_cleanup("f", "p")
        for lock in (PgFileFenceRepository.try_lock_creation, PgFileFenceRepository.lock_creation):
            with pytest.raises(PostgresUnavailableError):
                await lock(held, "p", "f")
