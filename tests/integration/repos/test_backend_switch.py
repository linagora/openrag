"""Switching a deployment between the Ray and queue backends (IDX_03, 3c).

Against Postgres. ray -> queue: the queue sweeper fails the Ray tasks left unfinished.
queue -> ray: the jobs still waiting in a lane are counted, then failed on request.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from core.models.catalog import DocumentStatus, FileFenceKind, IndexationJob
from cryptography.fernet import Fernet
from services.persistence.job_repo import PgJobRepository

from .test_file_quota_reservations import _create_user, _reservations
from .test_job_cancellation import _upload_cleanups
from .test_job_recovery import PARTITION, _claim, _commit, _enqueue, _expire, _fence_holder, _make_due, _row

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="session")]


def _five_minutes_ago() -> datetime:
    """The cutoff, read in each test: the rows' ages are counted from when they are written."""
    return datetime.now(UTC) - timedelta(minutes=5)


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

    failed = await postgres_store.job_repo.fail_abandoned_ray_jobs(error="switched", before=_five_minutes_ago())

    row = await _row(postgres_store, "ray-1")
    assert (failed, row["status"], row["error"]) == (1, "FAILED", "switched")
    # The message in ``error_reason``, as on the rest of the Ray path: the admin task list shows it.
    assert (row["error_code"], row["error_reason"]) == ("dependency_unavailable", "switched")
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

    assert await postgres_store.job_repo.fail_abandoned_ray_jobs(error="switched", before=_five_minutes_ago()) == 0

    assert (await _row(postgres_store, "ray-recent"))["status"] == "SERIALIZING"
    assert (await _row(postgres_store, "ray-done"))["status"] == "COMPLETED"
    assert (await _row(postgres_store, queued.id))["status"] == "QUEUED"


async def test_a_busy_abandoned_ray_task_does_not_hold_back_the_next_one(postgres_store):
    """A page full of locked tasks: the next round goes on past them, and comes back to them later."""
    await postgres_store.partition_repo.create_partition(PARTITION)
    await _ray_job(postgres_store, "ray-1")
    await _ray_job(postgres_store, "ray-2")

    async def one_round() -> int:
        return await postgres_store.job_repo.fail_abandoned_ray_jobs(
            error="switched", before=_five_minutes_ago(), limit=1
        )

    async with postgres_store.pool.acquire() as holder, holder.transaction():
        await holder.execute("SELECT 1 FROM jobs WHERE id = 'ray-1' FOR UPDATE")
        assert [await one_round(), await one_round()] == [0, 1]
        assert (await _row(postgres_store, "ray-1"))["status"] == "SERIALIZING"
        assert (await _row(postgres_store, "ray-2"))["status"] == "FAILED"

    # A full page kept the cursor past ray-2: the empty round that follows starts the scan again.
    assert [await one_round(), await one_round()] == [0, 1]
    assert (await _row(postgres_store, "ray-1"))["status"] == "FAILED"


async def _ray_fence(store, job_id: str, *, ttl_seconds: float = 120.0) -> None:
    """The fence a Ray task holds on its file, renewed by its worker while it runs."""
    fence = await store.file_fence_repo.acquire(
        partition=PARTITION,
        file_id=f"file-{job_id}",
        kind=FileFenceKind.INDEX,
        holder_id=job_id,
        ttl_seconds=ttl_seconds,
    )
    assert fence.holder_id == job_id


async def test_a_ray_task_whose_worker_still_renews_its_fence_is_left_running(postgres_store):
    """A parse of over 5 minutes: its row is as old as a dead task's, only its lease shows it runs."""
    await postgres_store.partition_repo.create_partition(PARTITION)
    user_id = await _ray_job(postgres_store, "ray-1")
    await postgres_store.user_repo.try_reserve_file_slot(user_id, "ray-1", default_quota=50)
    await _ray_fence(postgres_store, "ray-1")

    assert await postgres_store.job_repo.fail_abandoned_ray_jobs(error="switched", before=_five_minutes_ago()) == 0

    assert (await _row(postgres_store, "ray-1"))["status"] == "SERIALIZING"
    assert await _fence_holder(postgres_store, "file-ray-1") == "ray-1"
    assert await _reservations(postgres_store, user_id) == 1

    # Its worker dies: the lease lapses, and a later round fails it and gives the file back.
    await postgres_store.pool.execute("UPDATE file_fences SET expires_at = now() - interval '1 second'")
    assert await postgres_store.job_repo.fail_abandoned_ray_jobs(error="switched", before=_five_minutes_ago()) == 1

    assert (await _row(postgres_store, "ray-1"))["status"] == "FAILED"
    assert await _fence_holder(postgres_store, "file-ray-1") is None
    assert await _reservations(postgres_store, user_id) == 0


async def test_a_renewal_in_flight_keeps_the_ray_task_and_its_fence(postgres_store):
    """Andy on #1681: the lease just lapsed and the worker's renewal isn't committed yet. Read without the fence's
    lock, the old expiry would fail the task, and its release would delete the fence once renewed."""
    await postgres_store.partition_repo.create_partition(PARTITION)
    await _ray_job(postgres_store, "ray-1")
    await _ray_fence(postgres_store, "ray-1")
    await postgres_store.pool.execute("UPDATE file_fences SET expires_at = now() - interval '1 second'")

    async with postgres_store.pool.acquire() as worker:
        renewal = worker.transaction()
        await renewal.start()
        await worker.execute("UPDATE file_fences SET expires_at = now() + interval '120 seconds'")
        sweep = asyncio.create_task(
            postgres_store.job_repo.fail_abandoned_ray_jobs(error="switched", before=_five_minutes_ago())
        )
        # Skipped at once with the lock; without it, the sweep waits here to delete the fence.
        await asyncio.wait({sweep}, timeout=1)
        assert sweep.done()
        await renewal.commit()

    assert await asyncio.wait_for(sweep, timeout=10) == 0
    assert (await _row(postgres_store, "ray-1"))["status"] == "SERIALIZING"
    assert await _fence_holder(postgres_store, "file-ray-1") == "ray-1"


async def test_a_renewal_committed_just_before_the_fences_lock_keeps_the_ray_task(postgres_store, monkeypatch):
    """The expiry must be read after the lock: read before, it is the old one, and the lock then comes free."""
    await postgres_store.partition_repo.create_partition(PARTITION)
    await _ray_job(postgres_store, "ray-1")
    await _ray_fence(postgres_store, "ray-1")
    await postgres_store.pool.execute("UPDATE file_fences SET expires_at = now() - interval '1 second'")
    take_lock = PgJobRepository._try_lock_queue_file

    async def renewed_then_locked(connection, partition, file_id):
        await postgres_store.pool.execute("UPDATE file_fences SET expires_at = now() + interval '120 seconds'")
        return await take_lock(connection, partition, file_id)

    # On the class: undone on the shared repository, the patch would leave an attribute that hides later ones.
    monkeypatch.setattr(PgJobRepository, "_try_lock_queue_file", staticmethod(renewed_then_locked))

    failed = await postgres_store.job_repo.fail_abandoned_ray_jobs(error="switched", before=_five_minutes_ago())

    assert failed == 0
    assert (await _row(postgres_store, "ray-1"))["status"] == "SERIALIZING"
    assert await _fence_holder(postgres_store, "file-ray-1") == "ray-1"


async def test_another_writers_live_fence_does_not_keep_a_dead_ray_task(postgres_store):
    """The file was taken over since: the task is failed, and the other writer keeps the file."""
    await postgres_store.partition_repo.create_partition(PARTITION)
    await _ray_job(postgres_store, "ray-1")
    await postgres_store.file_fence_repo.acquire(
        partition=PARTITION,
        file_id="file-ray-1",
        kind=FileFenceKind.INDEX,
        holder_id="another-task",
        ttl_seconds=120.0,
    )

    assert await postgres_store.job_repo.fail_abandoned_ray_jobs(error="switched", before=_five_minutes_ago()) == 1

    assert (await _row(postgres_store, "ray-1"))["status"] == "FAILED"
    assert await _fence_holder(postgres_store, "file-ray-1") == "another-task"


async def _content_claims(store) -> list[str]:
    rows = await store.pool.fetch("SELECT claim_token FROM file_content_claims ORDER BY claim_token")
    return [row["claim_token"] for row in rows]


async def test_an_abandoned_ray_tasks_content_claim_is_released_so_its_content_can_be_uploaded_again(postgres_store):
    """A Ray claim is ``task:<id>`` with a day's lease: a queue release only knows ``job:``."""
    await postgres_store.partition_repo.create_partition(PARTITION)
    await _ray_job(postgres_store, "ray-1")
    await _ray_job(postgres_store, "ray-recent", age=timedelta(seconds=10))
    for task, digest in (("ray-1", "digest-1"), ("ray-recent", "digest-2")):
        assert (
            await postgres_store.document_repo.claim_content_sha256(
                file_id=f"file-{task}", partition=PARTITION, content_sha256=digest, claim_token=f"task:{task}"
            )
            is None
        )

    await postgres_store.job_repo.fail_abandoned_ray_jobs(error="switched", before=_five_minutes_ago())

    # Only the abandoned task's claim goes; a task still inside the grace keeps its own.
    assert await _content_claims(postgres_store) == ["task:ray-recent"]
    again = await postgres_store.document_repo.claim_content_sha256(
        file_id="file-again", partition=PARTITION, content_sha256="digest-1", claim_token="job:new"
    )
    assert again is None  # not refused as a duplicate of a file that never indexed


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

    failed = (await postgres_store.job_repo.fail_unserved_queue_jobs(error="back to ray")).failed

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


async def test_failing_a_job_whose_vector_write_may_still_land_keeps_its_file_until_then(postgres_store, waiting):
    """Its worker never learned the write's outcome, then stopped: the chunks may appear after the job has ended."""
    repo = postgres_store.job_repo
    [running] = await _claim(postgres_store)
    attempt = {"job_id": running.id, "attempt": running.attempt, "owner": running.lease_owner}
    async with repo.vector_write_guard(partition=PARTITION, file_id=running.file_id, timeout=60.0, **attempt):
        pass  # no answer from Milvus
    await repo.give_back_job(**attempt)

    assert running.id in (await repo.fail_unserved_queue_jobs(error="back to ray")).failed

    assert await _fence_holder(postgres_store, running.file_id) == running.id
    assert await repo.pending_vector_removals() == []

    await postgres_store.pool.execute("UPDATE queue_vector_writes SET expires_at = clock_timestamp()")
    assert await repo.pending_vector_removals() == [(running.id, PARTITION, running.file_id)]


async def test_a_running_queue_job_is_not_failed(postgres_store, waiting):
    claimed = await _claim(postgres_store)
    assert len(claimed) == 1

    failed = (await postgres_store.job_repo.fail_unserved_queue_jobs(error="back to ray")).failed

    assert claimed[0].id not in failed
    assert (await _row(postgres_store, claimed[0].id))["status"] == "SERIALIZING"


async def test_a_job_whose_worker_died_is_still_counted_before_the_sweeper_requeues_it(postgres_store, waiting):
    """Otherwise a check right after the lease expires says 0, then the next sweep queues the job again."""
    [running] = await _claim(postgres_store)
    assert await postgres_store.job_repo.count_unserved_queue_jobs() == 1  # the other job; this one has a worker

    await _expire(postgres_store, running.id)
    assert await postgres_store.job_repo.count_unserved_queue_jobs() == 2

    await postgres_store.job_repo.sweep_queue()
    assert await postgres_store.job_repo.count_unserved_queue_jobs() == 2


async def _committed_and_requeued(store, owner: str = "worker-a"):
    """A job whose catalog commit happened, then went back to QUEUED (an expired lease, I8)."""
    [job] = await _claim(store, owner=owner)
    assert await _commit(store, job)
    await _expire(store, job.id)
    await store.job_repo.sweep_queue()
    row = await _row(store, job.id)
    assert (row["status"], await store.document_repo.get_indexed_by_job(job.file_id, PARTITION)) == ("QUEUED", job.id)
    return job


async def test_a_committed_job_is_left_queued_not_failed_as_never_run(postgres_store, waiting):
    committed = await _committed_and_requeued(postgres_store)
    other = next(job for job in waiting if job.id != committed.id)

    result = await postgres_store.job_repo.fail_unserved_queue_jobs(error="back to ray")

    assert result.failed == (other.id,)
    row = await _row(postgres_store, committed.id)
    assert (row["status"], row["error_code"]) == ("QUEUED", None)
    # Its file stays indexed and is still tied to the job, and its fence is untouched.
    assert await postgres_store.document_repo.get_indexed_by_job(committed.file_id, PARTITION) == committed.id
    assert await _fence_holder(postgres_store, committed.file_id) == committed.id
    assert await postgres_store.job_repo.count_unserved_queue_jobs() == 1


async def test_a_job_a_last_worker_commits_during_the_check_is_not_failed(postgres_store, waiting, monkeypatch):
    """A replacement whose predecessor ended has no fence to lock: only its own row keeps a worker out."""
    replacement = waiting[1]
    await postgres_store.pool.execute("DELETE FROM file_fences WHERE file_id = $1", replacement.file_id)
    repo = postgres_store.job_repo
    committed_by = repo._committed_by

    async def then_a_worker_runs_it(connection, partition, file_id, job_id):
        committed = await committed_by(connection, partition, file_id, job_id)
        for job in await _claim(postgres_store, owner="last-worker"):
            assert await _commit(postgres_store, job)
            await repo.give_back_job(job_id=job.id, attempt=job.attempt, owner=job.lease_owner)
        return committed

    monkeypatch.setattr(repo, "_committed_by", then_a_worker_runs_it)
    # After job-1, so that only the replacement is examined; job-1 is held elsewhere.
    async with postgres_store.pool.acquire() as holder, holder.transaction():
        await holder.execute("SELECT 1 FROM jobs WHERE id = $1 FOR UPDATE", waiting[0].id)
        await repo.fail_unserved_queue_jobs(error="back to ray", after=waiting[0].id)

    status = (await _row(postgres_store, replacement.id))["status"]
    indexed_by = await postgres_store.document_repo.get_indexed_by_job(replacement.file_id, PARTITION)
    assert (status, indexed_by) == ("FAILED", None)


@pytest.fixture
def callbacks(monkeypatch):
    sent: list[str] = []

    async def fake_send(repo, job_id, sender):
        sent.append(job_id)

    monkeypatch.setattr("services.workers.queue_sweeper.send_queue_callback", fake_send)
    return sent


async def test_the_command_pages_past_a_skipped_first_job_and_reports_what_remains(postgres_store, waiting, callbacks):
    from services.orchestrators.job_service import JobService

    committed = await _committed_and_requeued(postgres_store)
    assert committed.id == "job-1"  # the head of the id order: a page of one is all skipped

    service = JobService(None, job_repo=postgres_store.job_repo)
    outcome = await service.fail_unserved_queue_jobs(batch_size=1)
    await service.drain()

    assert (outcome.failed, outcome.remaining) == (1, 1)
    assert callbacks == ["job-2"]
    assert (await _row(postgres_store, "job-2"))["status"] == "FAILED"
    assert (await _row(postgres_store, "job-1"))["status"] == "QUEUED"


async def test_a_busy_sweeper_lock_is_not_an_answer_of_zero(postgres_store, waiting, callbacks):
    from services.orchestrators.job_service import JobService
    from services.persistence.job_repo import _SWEEPER_LOCK_KEY

    async with postgres_store.pool.acquire() as holder:
        await holder.execute("SELECT pg_advisory_lock($1)", _SWEEPER_LOCK_KEY)
        try:
            result = await postgres_store.job_repo.fail_unserved_queue_jobs(error="back to ray")
            assert (result.lock_acquired, result.failed) == (False, ())

            async def release_soon():
                await asyncio.sleep(0.5)
                await holder.execute("SELECT pg_advisory_unlock($1)", _SWEEPER_LOCK_KEY)

            release = asyncio.create_task(release_soon())
            service = JobService(None, job_repo=postgres_store.job_repo)
            outcome = await service.fail_unserved_queue_jobs()
            await service.drain()
            await release
        finally:
            await holder.execute("SELECT pg_advisory_unlock_all()")

    # The command waited for the lock rather than answering "0 failed" with 2 queued.
    assert (outcome.failed, outcome.remaining) == (2, 0)
    assert sorted(callbacks) == ["job-1", "job-2"]


async def test_a_committed_job_left_queued_keeps_its_file_locked_until_a_worker_finishes_it(postgres_store, waiting):
    """What the route and env_vars.md tell the operator (review on #1681): the file refuses another writer, and a
    queue worker finishes the job and frees it."""
    committed = await _committed_and_requeued(postgres_store)
    await postgres_store.job_repo.fail_unserved_queue_jobs(error="back to ray")

    # A metadata update (or any non-delete writer) on the Ray backend is refused: the queued job holds the fence.
    fence = await postgres_store.file_fence_repo.acquire(
        partition=PARTITION,
        file_id=committed.file_id,
        kind=FileFenceKind.METADATA,
        holder_id="ray-update",
        ttl_seconds=60,
    )
    assert fence.holder_id == committed.id

    # A queue worker claims it, finds its commit, and completes it: the fence goes.
    await _make_due(postgres_store, committed.id)
    [attempt] = await _claim(postgres_store)
    assert attempt.id == committed.id
    assert (
        await postgres_store.job_repo.settle_job(
            job_id=attempt.id, attempt=attempt.attempt, owner=attempt.lease_owner, status=DocumentStatus.COMPLETED
        )
        == "settled"
    )
    assert (await _row(postgres_store, committed.id))["status"] == "COMPLETED"
    assert await _fence_holder(postgres_store, committed.file_id) is None


async def test_deleting_the_file_ends_a_committed_job_left_queued(postgres_store, waiting):
    """The other way out, through the statements a Ray delete runs: it takes the fence over, then removes the row."""
    committed = await _committed_and_requeued(postgres_store)
    await postgres_store.job_repo.fail_unserved_queue_jobs(error="back to ray")
    fences = postgres_store.file_fence_repo
    assert await fences.take_over(
        partition=PARTITION,
        file_id=committed.file_id,
        kind=FileFenceKind.DELETE,
        holder_id="ray-delete",
        expected_holder_id=committed.id,
        ttl_seconds=60,
    )

    assert await postgres_store.document_repo.remove_file_from_partition(file_id=committed.file_id, partition=PARTITION)
    assert await fences.release(partition=PARTITION, file_id=committed.file_id, holder_id="ray-delete")

    row = await _row(postgres_store, committed.id)
    assert (row["status"], row["error_code"]) == ("CANCELLED", "deleted")
    # The next writer gets the file: the job no longer takes the fence back.
    again = await fences.acquire(
        partition=PARTITION,
        file_id=committed.file_id,
        kind=FileFenceKind.METADATA,
        holder_id="ray-update",
        ttl_seconds=60,
    )
    assert again.holder_id == "ray-update"
