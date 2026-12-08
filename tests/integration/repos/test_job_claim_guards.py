"""T2's guards and priority (IDX_03B_SPEC section 3): what a claim never takes, and what it takes first."""

import pytest
from core.models.catalog import IndexationJob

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
