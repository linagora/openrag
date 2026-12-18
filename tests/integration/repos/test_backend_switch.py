"""Switching a deployment between the Ray and queue backends (IDX_03, 3c).

Against Postgres. ray -> queue: the queue sweeper fails the Ray tasks left unfinished.
queue -> ray: the jobs still waiting in a lane are counted, then failed on request.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from core.models.catalog import DocumentStatus, IndexationJob
from cryptography.fernet import Fernet

from .test_file_quota_reservations import _create_user, _reservations
from .test_job_cancellation import _upload_cleanups
from .test_job_recovery import PARTITION, _claim, _enqueue, _fence_holder, _row

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="session")]

JUST_NOW = datetime.now(UTC) - timedelta(minutes=5)


@pytest.fixture
def callback_key(monkeypatch):
    monkeypatch.setenv("INDEXING_SECRETS_KEY", Fernet.generate_key().decode())


async def _ray_job(store, job_id: str, *, status=DocumentStatus.SERIALIZING, age: timedelta = timedelta(hours=1)):
    user_id = await _create_user(store, file_quota=50)
    await store.job_repo.upsert_job(
        IndexationJob(id=job_id, partition=PARTITION, file_id=f"file-{job_id}", user_id=user_id, status=status)
    )
    await store.pool.execute("UPDATE jobs SET updated_at = now() - $2::interval WHERE id = $1", job_id, age)
    return user_id


async def test_a_ray_task_left_unfinished_is_failed_and_gives_back_its_slot(postgres_store):
    await postgres_store.partition_repo.create_partition(PARTITION)
    user_id = await _ray_job(postgres_store, "ray-1")
    await postgres_store.user_repo.try_reserve_file_slot(user_id, "ray-1", default_quota=50)
    assert await _reservations(postgres_store, user_id) == 1

    failed = await postgres_store.job_repo.fail_abandoned_ray_jobs(error="switched", before=JUST_NOW)

    row = await _row(postgres_store, "ray-1")
    assert (failed, row["status"], row["error"]) == (1, "FAILED", "switched")
    assert await _reservations(postgres_store, user_id) == 0


async def test_a_recent_or_finished_ray_task_and_every_queue_job_are_left_alone(postgres_store, callback_key):
    await postgres_store.partition_repo.create_partition(PARTITION)
    await _ray_job(postgres_store, "ray-recent", age=timedelta(seconds=10))
    await _ray_job(postgres_store, "ray-done", status=DocumentStatus.COMPLETED)
    user_id = await _create_user(postgres_store, file_quota=50)
    submission = IndexationJob(
        id="job-1", partition=PARTITION, file_id="file-1", user_id=user_id, lane="cpu", object_key="uploads/file-1"
    )
    queued = await _enqueue(postgres_store, submission)
    await postgres_store.pool.execute("UPDATE jobs SET updated_at = now() - interval '1 day' WHERE id = $1", queued.id)

    assert await postgres_store.job_repo.fail_abandoned_ray_jobs(error="switched", before=JUST_NOW) == 0

    assert (await _row(postgres_store, "ray-recent"))["status"] == "SERIALIZING"
    assert (await _row(postgres_store, "ray-done"))["status"] == "COMPLETED"
    assert (await _row(postgres_store, queued.id))["status"] == "QUEUED"


@pytest_asyncio.fixture(loop_scope="session")
async def waiting(postgres_store, callback_key):
    await postgres_store.partition_repo.create_partition(PARTITION)
    user_id = await _create_user(postgres_store, file_quota=50)
    submission = IndexationJob(
        id="job-1", partition=PARTITION, file_id="file-1", user_id=user_id, lane="cpu", object_key="uploads/file-1"
    )
    return [await _enqueue(postgres_store, submission, 1, callback=True), await _enqueue(postgres_store, submission, 2)]


async def test_waiting_queue_jobs_are_counted_and_failed_releasing_everything(postgres_store, waiting):
    first, second = waiting
    assert await postgres_store.job_repo.count_unserved_queue_jobs() == 2

    failed = await postgres_store.job_repo.fail_unserved_queue_jobs(error="back to ray")

    assert sorted(failed) == [first.id, second.id]
    row = await _row(postgres_store, first.id)
    assert (row["status"], row["error_code"], row["error"], row["has_token"]) == (
        "FAILED",
        "dependency_unavailable",
        "back to ray",
        True,
    )
    assert await _fence_holder(postgres_store, first.file_id) is None
    assert await _reservations(postgres_store, first.user_id) == 0
    assert await _upload_cleanups(postgres_store) == {first.id: first.object_key, second.id: second.object_key}
    assert await postgres_store.job_repo.count_unserved_queue_jobs() == 0
    assert await _claim(postgres_store) == []


async def test_the_failed_job_still_owes_its_callback_with_a_retryable_code(postgres_store, waiting):
    first = waiting[0]
    await postgres_store.job_repo.fail_unserved_queue_jobs(error="back to ray")

    callback = await postgres_store.job_repo.get_queue_callback(first.id)

    assert (callback.status, callback.failure.error_code, callback.failure.retryable) == (
        "error",
        "dependency_unavailable",
        True,
    )


async def test_a_running_queue_job_is_not_failed(postgres_store, waiting):
    claimed = await _claim(postgres_store)
    assert len(claimed) == 1

    failed = await postgres_store.job_repo.fail_unserved_queue_jobs(error="back to ray")

    assert claimed[0].id not in failed
    assert (await _row(postgres_store, claimed[0].id))["status"] == "SERIALIZING"
