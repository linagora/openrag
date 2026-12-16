"""T2's guards and priority (IDX_03B_SPEC section 3): what a claim never takes, what it takes first,
and the enqueue and heartbeat edges a claim depends on."""

import asyncio
from contextlib import asynccontextmanager

import asyncpg
import pytest
from core.models.catalog import FileFenceKind, IndexationJob
from core.utils.exceptions import OpenRAGError
from services.persistence.connection import _init_connection
from services.persistence.job_repo import PgJobRepository

from .test_file_fences import _wait_until_blocked_by
from .test_file_quota_reservations import _create_user

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="session")]


async def _enqueue(store, *, partition: str, file_id: str, user_id: int, priority: int = 0) -> IndexationJob:
    if await store.pool.fetchval("SELECT NOT EXISTS (SELECT 1 FROM partitions WHERE partition = $1)", partition):
        await store.partition_repo.create_partition(partition)
    job = IndexationJob(
        partition=partition,
        file_id=file_id,
        user_id=user_id,
        lane="cpu",
        object_key=f"uploads/{file_id}",
        priority=priority,
    )
    return await store.job_repo.enqueue(job, default_quota=-1)


@asynccontextmanager
async def _repeatable_read_repository(config):
    """A job repository on a pool whose server default isolation is REPEATABLE READ."""
    pool = await asyncpg.create_pool(
        host=config.host,
        port=config.port,
        user=config.user,
        password=config.password,
        database=config.database,
        min_size=1,
        max_size=1,
        init=_init_connection,
        server_settings={"default_transaction_isolation": "repeatable read"},
    )
    try:
        yield PgJobRepository(lambda: pool)
    finally:
        await pool.close()


async def _claim(store, limit: int = 1) -> list[str]:
    claimed = await store.job_repo.claim_jobs(lanes=["cpu"], limit=limit, owner="guard-worker", lease_seconds=90)
    return [job.id for job in claimed]


async def test_claim_waits_for_available_at(postgres_store):
    # A retry's backoff (T6, T8) is its available_at: the job isn't due before it.
    user_id = await _create_user(postgres_store, file_quota=-1)
    job = await _enqueue(postgres_store, partition="guard-backoff", file_id="backing-off", user_id=user_id)
    await postgres_store.pool.execute(
        "UPDATE jobs SET available_at = clock_timestamp() + interval '1 hour' WHERE id = $1", job.id
    )

    assert await _claim(postgres_store) == []

    await postgres_store.pool.execute(
        "UPDATE jobs SET available_at = clock_timestamp() - interval '1 second' WHERE id = $1", job.id
    )
    assert await _claim(postgres_store) == [job.id]


async def test_claim_never_takes_a_queued_job_with_a_cancel_requested(postgres_store):
    # T2 guards on NOT cancel_requested: a cancel that marked a queued job
    # (one that raced its claim, T9 and T10) must not start it.
    user_id = await _create_user(postgres_store, file_quota=-1)
    cancelled = await _enqueue(postgres_store, partition="guard-cancel", file_id="cancelled", user_id=user_id)
    other = await _enqueue(postgres_store, partition="guard-cancel", file_id="other", user_id=user_id)
    await postgres_store.pool.execute("UPDATE jobs SET cancel_requested = true WHERE id = $1", cancelled.id)

    assert await _claim(postgres_store, limit=2) == [other.id]
    assert await postgres_store.pool.fetchval("SELECT status FROM jobs WHERE id = $1", cancelled.id) == "QUEUED"


@pytest.mark.parametrize("same_partition", [True, False])
async def test_claim_takes_the_higher_priority_job_first(postgres_store, same_partition):
    # I7 orders by priority first, whoever uploaded and whichever partition:
    # the older job of lower priority waits.
    first_user = await _create_user(postgres_store, file_quota=-1)
    second_user = first_user if same_partition else await _create_user(postgres_store, file_quota=-1)
    low = await _enqueue(postgres_store, partition="guard-low", file_id="low", user_id=first_user, priority=0)
    high = await _enqueue(
        postgres_store,
        partition="guard-low" if same_partition else "guard-high",
        file_id="high",
        user_id=second_user,
        priority=5,
    )

    assert await _claim(postgres_store) == [high.id]
    assert await _claim(postgres_store) == [low.id]


async def test_an_enqueue_that_waited_behind_a_partition_delete_is_refused(postgres_store):
    # The enqueue waits on the partition row behind its delete, then on the
    # user's lock while the client recreates the partition. Carrying on, it
    # would insert a job older than the new partition, which the claim skips
    # as one of the deleted partition: never claimed, holding the file.
    pool = postgres_store.pool
    user_id = await _create_user(postgres_store, file_quota=-1)
    partition = "guard-reset"
    await postgres_store.partition_repo.create_partition(partition)
    job = IndexationJob(partition=partition, file_id="reset-file", user_id=user_id, lane="cpu", object_key="uploads/r")
    async with pool.acquire() as user_lock, pool.acquire() as deleter:
        held_user = user_lock.transaction()
        await held_user.start()
        await user_lock.execute(
            "SELECT pg_advisory_xact_lock(hashtext('openrag.indexing.enqueue.user'), $1::integer)", user_id
        )
        deletion = deleter.transaction()
        await deletion.start()
        await deleter.execute("SELECT 1 FROM partitions WHERE partition = $1 FOR UPDATE", partition)
        enqueue = asyncio.create_task(
            postgres_store.job_repo.enqueue(job, default_quota=-1, max_unfinished_per_user=100)
        )
        try:
            await _wait_until_blocked_by(postgres_store, deleter)
            await deleter.execute("DELETE FROM partitions WHERE partition = $1", partition)
            await deletion.commit()
            await postgres_store.partition_repo.create_partition(partition)
        finally:
            await held_user.commit()
            with pytest.raises(OpenRAGError, match="PARTITION_NOT_FOUND") as refusal:
                await asyncio.wait_for(enqueue, timeout=10)

    assert refusal.value.status_code == 404
    assert await postgres_store.job_repo.get_job(job.id) is None
    retried = await postgres_store.job_repo.enqueue(job.model_copy(update={"id": "after-reset"}), default_quota=-1)
    assert await _claim(postgres_store) == [retried.id]


async def test_a_job_is_never_dated_before_its_partition(postgres_store):
    # The enqueue's transaction starts, then waits; meanwhile the partition is
    # deleted and recreated. The job finds the new partition, and must be
    # claimable there: its created_at is not before the partition's.
    pool = postgres_store.pool
    user_id = await _create_user(postgres_store, file_quota=-1)
    partition = "guard-dated"
    await postgres_store.partition_repo.create_partition(partition)
    job = IndexationJob(partition=partition, file_id="dated-file", user_id=user_id, lane="cpu", object_key="uploads/d")
    async with pool.acquire() as retry_lock:
        held = retry_lock.transaction()
        await held.start()
        # The lock a retry of the same job id would hold: taken first in the enqueue.
        await retry_lock.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", f"indexing-enqueue:{job.id}")
        enqueue = asyncio.create_task(postgres_store.job_repo.enqueue(job, default_quota=-1))
        try:
            await _wait_until_blocked_by(postgres_store, retry_lock)
            await pool.execute("DELETE FROM partitions WHERE partition = $1", partition)
            await postgres_store.partition_repo.create_partition(partition)
        finally:
            await held.commit()
            await asyncio.wait_for(enqueue, timeout=10)

    assert await pool.fetchval(
        """
        SELECT p.created_at <= j.created_at FROM jobs j JOIN partitions p ON p.partition = j.partition
         WHERE j.id = $1
        """,
        job.id,
    )
    assert await _claim(postgres_store) == [job.id]


async def test_heartbeat_renews_a_cancelled_job_under_a_repeatable_read_default(postgres_store, test_rdb_config):
    # A server or role whose default isolation is REPEATABLE READ: the
    # heartbeat's FOR UPDATE then waits on a concurrent cancel, and must
    # re-read the row instead of failing with a serialization error.
    user_id = await _create_user(postgres_store, file_quota=-1)
    queued = await _enqueue(postgres_store, partition="guard-rr", file_id="rr-file", user_id=user_id)
    [claimed] = await postgres_store.job_repo.claim_jobs(lanes=["cpu"], limit=1, owner="rr-worker", lease_seconds=90)
    assert claimed.id == queued.id
    async with _repeatable_read_repository(test_rdb_config) as rr_repo:
        async with postgres_store.pool.acquire() as canceller:
            cancel = canceller.transaction()
            await cancel.start()
            await canceller.execute("UPDATE jobs SET cancel_requested = true WHERE id = $1", claimed.id)
            heartbeat = asyncio.create_task(
                rr_repo.heartbeat_jobs(claims=[(claimed.id, claimed.attempt)], owner="rr-worker", lease_seconds=90)
            )
            try:
                await _wait_until_blocked_by(postgres_store, canceller)
            finally:
                await cancel.commit()
            assert await asyncio.wait_for(heartbeat, timeout=10) == {claimed.id: True}


@pytest.mark.parametrize("lease_seconds", [0, -1])
async def test_heartbeat_refuses_a_lease_that_is_not_positive(postgres_store, lease_seconds):
    with pytest.raises(ValueError, match="lease_seconds must be positive"):
        await postgres_store.job_repo.heartbeat_jobs(claims=[("any", 1)], owner="w", lease_seconds=lease_seconds)


async def test_claim_sees_a_fence_taken_after_it_started_under_a_repeatable_read_default(
    postgres_store, test_rdb_config, monkeypatch
):
    # The claim reads its candidates first, then, for a job whose fence is
    # gone, takes the creation lock and checks again before inserting one.
    # A delete that took the fence in between must make it skip the job.
    # Under a REPEATABLE READ default the check reads the claim's first
    # snapshot, misses the delete's fence, and the insert that follows
    # fails with a serialization error.
    user_id = await _create_user(postgres_store, file_quota=-1)
    queued = await _enqueue(postgres_store, partition="guard-rr-claim", file_id="rr-claim-file", user_id=user_id)
    # Its fence was released (a replacement waiting behind a finished job has none).
    await postgres_store.pool.execute(
        "DELETE FROM file_fences WHERE partition_name = $1 AND file_id = $2", queued.partition, queued.file_id
    )

    async with _repeatable_read_repository(test_rdb_config) as rr_repo:
        fence_repo = rr_repo._file_fence_repo
        try_lock_creation = fence_repo.try_lock_creation
        paused, resume = asyncio.Event(), asyncio.Event()

        async def try_lock_after_a_delete(connection, partition, file_id):
            paused.set()
            await resume.wait()
            return await try_lock_creation(connection, partition, file_id)

        monkeypatch.setattr(fence_repo, "try_lock_creation", try_lock_after_a_delete)
        claim = asyncio.create_task(rr_repo.claim_jobs(lanes=["cpu"], limit=1, owner="rr-claimer", lease_seconds=90))
        try:
            await asyncio.wait_for(paused.wait(), timeout=5)
            delete_fence = await postgres_store.file_fence_repo.acquire(
                partition=queued.partition,
                file_id=queued.file_id,
                kind=FileFenceKind.DELETE,
                holder_id="file-delete",
                ttl_seconds=120,
            )
            assert delete_fence.holder_id == "file-delete"
        finally:
            resume.set()
        assert await asyncio.wait_for(claim, timeout=10) == []

    fence = await postgres_store.file_fence_repo.get(partition=queued.partition, file_id=queued.file_id)
    assert (fence.kind, fence.holder_id) == (FileFenceKind.DELETE, "file-delete")
    assert await postgres_store.pool.fetchval("SELECT status FROM jobs WHERE id = $1", queued.id) == "QUEUED"


async def test_a_claim_returns_what_the_worker_needs_to_run_the_job(postgres_store):
    # The port (IDX_03B_SPEC section 8): a claim returns the job's id, attempt,
    # partition, file id, user, payload and object key. Unlike enqueue's
    # return, the payload is the job's arguments a worker runs it with.
    user_id = await _create_user(postgres_store, file_quota=-1)
    await postgres_store.partition_repo.create_partition("guard-payload")
    submitted = IndexationJob(
        partition="guard-payload",
        file_id="payload-file",
        filename="report.pdf",
        user_id=user_id,
        lane="cpu",
        object_key="uploads/payload-file",
        payload={"metadata": {"title": "Q3 report"}, "workspace_ids": ["w1"]},
    )
    queued = await postgres_store.job_repo.enqueue(submitted, default_quota=-1)

    [claimed] = await postgres_store.job_repo.claim_jobs(
        lanes=["cpu"], limit=1, owner="payload-worker", lease_seconds=90
    )

    assert (claimed.id, claimed.attempt) == (queued.id, 1)
    assert (claimed.partition, claimed.file_id, claimed.user_id) == ("guard-payload", "payload-file", user_id)
    assert (claimed.filename, claimed.object_key, claimed.lane) == ("report.pdf", "uploads/payload-file", "cpu")
    assert claimed.payload == {"metadata": {"title": "Q3 report"}, "workspace_ids": ["w1"], "replace": False}
    assert claimed.lease_owner == "payload-worker"
