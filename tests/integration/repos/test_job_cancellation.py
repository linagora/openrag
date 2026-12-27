"""Queue conformance for cancel, delete and supersede, and for what keeps a job's held resources alive.

Against Postgres, several connections, no mock of the database.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import asyncpg
import pytest
import pytest_asyncio
import services.persistence.document_repo as document_repo_module
import services.persistence.job_repo as job_repo_module
from core.models.catalog import DocumentStatus, FileFenceKind, IndexationJob
from core.utils.exceptions import ConflictError, FileFenceLostError
from core.utils.failure_kind import Failure
from cryptography.fernet import Fernet
from services.persistence.file_fence_repo import PgFileFenceRepository
from services.persistence.job_repo import PgJobRepository

from .test_file_fences import _wait_until_blocked_by
from .test_file_quota_reservations import _create_user, _reservations
from .test_job_recovery import (
    PARTITION,
    _claim,
    _commit,
    _enqueue,
    _expire,
    _fail,
    _fence_holder,
    _make_due,
    _row,
    _sweep,
)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="session")]


@pytest_asyncio.fixture(loop_scope="session")
async def submission(postgres_store):
    await postgres_store.partition_repo.create_partition(PARTITION)
    user_id = await _create_user(postgres_store, file_quota=50)
    return IndexationJob(
        id="job-1", partition=PARTITION, file_id="file-1", user_id=user_id, lane="cpu", object_key="uploads/file-1"
    )


@pytest.fixture
def callback_key(monkeypatch):
    monkeypatch.setenv("INDEXING_SECRETS_KEY", Fernet.generate_key().decode())


async def _abandon(*tasks) -> None:
    """A failed concurrency test's tasks, cancelled and awaited: none keeps a session past the test."""
    pending = [task for task in tasks if task is not None]
    for task in pending:
        if not task.done():
            task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)


async def _upload_cleanups(store) -> dict[str, str]:
    rows = await store.pool.fetch("SELECT job_id, object_key FROM queue_superseded_uploads")
    return {row["job_id"]: row["object_key"] for row in rows}


async def _content_claim(store, job_id: str, file_id: str, sha: str = "c" * 64, *, expired: bool = False) -> None:
    await store.pool.execute(
        """
        INSERT INTO file_content_claims (partition_name, content_sha256, file_id, claim_token, expires_at)
        VALUES ($1, $2, $3, $4, CASE WHEN $5 THEN now() - interval '1 hour' ELSE now() + interval '24 hours' END)
        """,
        PARTITION,
        sha,
        file_id,
        f"job:{job_id}",
        expired,
    )


# --- cancel (queued, running) ------------------------------------------------


async def test_cancel_a_queued_job_releases_everything_at_once(postgres_store, submission, callback_key):
    """Cancelling a queued job ends it at once, releasing its fence, quota slot, content claim and upload."""
    job = await _enqueue(postgres_store, submission, callback=True)
    await _content_claim(postgres_store, job.id, job.file_id)

    assert await postgres_store.job_repo.cancel_job(job.id) == "cancelled"

    row = await _row(postgres_store, job.id)
    assert (row["status"], row["error_code"]) == ("CANCELLED", "cancelled")
    assert not row["has_token"] and not row["has_url"]
    assert await _fence_holder(postgres_store, job.file_id) is None
    assert await _reservations(postgres_store, job.user_id) == 0
    assert await postgres_store.pool.fetchval("SELECT count(*) FROM file_content_claims") == 0
    assert await _upload_cleanups(postgres_store) == {job.id: job.object_key}
    assert await postgres_store.job_repo.get_queue_callback(job.id) is None
    assert await _claim(postgres_store) == []


async def test_cancel_a_running_job_asks_it_to_stop(postgres_store, submission):
    """A running job's cancel is seen at the heartbeat; the commit is refused; the worker settles CANCELLED."""
    job = await _enqueue(postgres_store, submission)
    [running] = await _claim(postgres_store)

    assert await postgres_store.job_repo.cancel_job(job.id) == "requested"
    assert await postgres_store.job_repo.cancel_job(job.id) == "requested"

    assert await postgres_store.job_repo.heartbeat_jobs(
        claims=[(job.id, running.attempt)], owner="worker-a", lease_seconds=90
    ) == {job.id: True}
    with pytest.raises(FileFenceLostError):
        await _commit(postgres_store, running)
    assert (
        await postgres_store.job_repo.settle_job(
            job_id=job.id, attempt=running.attempt, owner="worker-a", status=DocumentStatus.CANCELLED
        )
        == "settled"
    )
    row = await _row(postgres_store, job.id)
    assert (row["status"], row["error_code"]) == ("CANCELLED", "cancelled")
    assert await _fence_holder(postgres_store, job.file_id) is None


async def test_a_cancel_after_the_commit_is_a_no_op(postgres_store, submission):
    """A cancel after the commit is a no-op: the job completes, running or requeued after its commit."""
    job = await _enqueue(postgres_store, submission)
    [running] = await _claim(postgres_store)
    assert await _commit(postgres_store, running)

    assert await postgres_store.job_repo.cancel_job(job.id) == "committed"
    assert not (await postgres_store.pool.fetchval("SELECT cancel_requested FROM jobs WHERE id = $1", job.id))

    # Its worker dies before the settle: requeued, and still not cancellable.
    await _expire(postgres_store, job.id)
    await _sweep(postgres_store)
    assert (await _row(postgres_store, job.id))["status"] == "QUEUED"
    assert await postgres_store.job_repo.cancel_job(job.id) == "committed"
    [second] = await _claim(postgres_store)
    assert (
        await postgres_store.job_repo.settle_job(
            job_id=job.id, attempt=second.attempt, owner="worker-a", status=DocumentStatus.COMPLETED
        )
        == "settled"
    )
    assert (await _row(postgres_store, job.id))["status"] == "COMPLETED"
    assert await postgres_store.job_repo.cancel_job(job.id) == "already_terminal"


async def test_cancel_an_unknown_job(postgres_store):
    assert await postgres_store.job_repo.cancel_job("no-such-job") == "unknown"


async def test_a_cancel_racing_a_claim_never_completes(postgres_store, submission):
    """A cancel racing a claim ends the job CANCELLED, from QUEUED or through cancel_requested."""
    for round_ in range(12):
        job = await _enqueue(postgres_store, submission, f"claim-race-{round_}")
        claimed, outcome = await asyncio.gather(
            _claim(postgres_store, owner=f"worker-{round_}"), postgres_store.job_repo.cancel_job(job.id)
        )
        row = await _row(postgres_store, job.id)
        if outcome == "cancelled":
            assert claimed == [] and row["status"] == "CANCELLED"
            continue
        assert outcome == "requested" and [found.id for found in claimed] == [job.id]
        [running] = claimed
        with pytest.raises(FileFenceLostError):
            await _commit(postgres_store, running)
        assert await _fail(postgres_store, running, FileFenceLostError(job.file_id, PARTITION)) == "cancelled"
        assert (await _row(postgres_store, job.id))["status"] == "CANCELLED"


async def test_a_settle_and_a_cancel_at_the_same_moment(postgres_store, submission):
    """A settle and a cancel at the same moment: the first wins; the second changes nothing."""
    for round_ in range(8):
        job = await _enqueue(postgres_store, submission, f"settle-race-{round_}")
        [running] = await _claim(postgres_store)
        assert await _commit(postgres_store, running)
        settled, outcome = await asyncio.gather(
            postgres_store.job_repo.settle_job(
                job_id=job.id, attempt=running.attempt, owner="worker-a", status=DocumentStatus.COMPLETED
            ),
            postgres_store.job_repo.cancel_job(job.id),
        )
        assert settled == "settled" and outcome in {"committed", "already_terminal"}
        assert (await _row(postgres_store, job.id))["status"] == "COMPLETED"


# --- delete (file, partition) ------------------------------------------------


async def test_a_delete_cancels_a_queued_replace_and_keeps_the_file_gone(postgres_store, submission):
    """A delete cancels a queued replace of the file and takes its fence; the file stays gone."""
    first = await _enqueue(postgres_store, submission)
    [running] = await _claim(postgres_store)
    assert await _commit(postgres_store, running)
    assert (
        await postgres_store.job_repo.settle_job(
            job_id=first.id, attempt=running.attempt, owner="worker-a", status=DocumentStatus.COMPLETED
        )
        == "settled"
    )
    replace = submission.model_copy(update={"id": "replace", "file_id": first.file_id, "object_key": "uploads/r"})
    await postgres_store.job_repo.enqueue(replace, default_quota=50, replace=True)

    stopped = await postgres_store.job_repo.cancel_file_jobs(PARTITION, first.file_id, delete_holder_id="delete-1")
    await postgres_store.document_repo.remove_file_from_partition(first.file_id, PARTITION)

    assert stopped == 1
    row = await _row(postgres_store, "replace")
    assert (row["status"], row["error_code"]) == ("CANCELLED", "deleted")
    fence = await postgres_store.file_fence_repo.get(partition=PARTITION, file_id=first.file_id)
    assert (fence.kind, fence.holder_id) == (FileFenceKind.DELETE, "delete-1")
    assert await _claim(postgres_store) == []
    assert not await postgres_store.document_repo.file_exists_in_partition(first.file_id, PARTITION)
    assert "replace" in await _upload_cleanups(postgres_store)


async def test_a_delete_refuses_the_commit_of_a_running_replace(postgres_store, submission):
    """A delete refuses a running replace's commit; the job ends CANCELLED and the delete keeps the fence."""
    job = await _enqueue(postgres_store, submission)
    [running] = await _claim(postgres_store)

    assert await postgres_store.job_repo.cancel_file_jobs(PARTITION, job.file_id, delete_holder_id="delete-1") == 1

    with pytest.raises(FileFenceLostError):
        await _commit(postgres_store, running)
    assert await _fail(postgres_store, running, FileFenceLostError(job.file_id, PARTITION)) == "cancelled"
    assert (await _row(postgres_store, job.id))["status"] == "CANCELLED"
    # The settle released nothing it no longer held: the delete keeps its fence.
    assert await _fence_holder(postgres_store, job.file_id) == "delete-1"
    assert not await postgres_store.document_repo.file_exists_in_partition(job.file_id, PARTITION)


@pytest.mark.parametrize("path", ["fail", "sweep"])
async def test_a_delete_after_the_commit_is_not_lost_when_the_job_goes_back(postgres_store, submission, path):
    """The review of #1540: the deleted file is not indexed again.

    The job commits; the delete flags it and takes the fence; before the delete
    removes the catalog row, a post-commit step fails or the lease expires.
    Requeued with the flag cleared, the job would be claimed once the delete
    let go of the file, miss its commit and index the deleted file again.
    """
    job = await _enqueue(postgres_store, submission)
    [running] = await _claim(postgres_store)
    assert await _commit(postgres_store, running)
    assert await postgres_store.job_repo.cancel_file_jobs(PARTITION, job.file_id, delete_holder_id="delete-1") == 1

    if path == "fail":
        assert await _fail(postgres_store, running, ConnectionResetError("post-commit step")) == "cancelled"
    else:
        await _expire(postgres_store, job.id)
        assert (await _sweep(postgres_store)).cancelled == 1
    row = await _row(postgres_store, job.id)
    assert (row["status"], row["error_code"]) == ("CANCELLED", "deleted")
    assert await _fence_holder(postgres_store, job.file_id) == "delete-1"

    # Its chunks are the file's live revision until the catalog row goes: kept
    # if the delete stops here.
    assert job.id not in {removal[0] for removal in await postgres_store.job_repo.pending_vector_removals()}

    # The delete finishes: the catalog row goes, then its fence.
    await postgres_store.document_repo.remove_file_from_partition(job.file_id, PARTITION)
    await postgres_store.pool.execute("DELETE FROM file_fences WHERE holder_id = 'delete-1'")
    assert job.id in {removal[0] for removal in await postgres_store.job_repo.pending_vector_removals()}

    assert await _claim(postgres_store) == []
    assert not await postgres_store.document_repo.file_exists_in_partition(job.file_id, PARTITION)


async def test_a_partition_delete_cancels_every_unfinished_job(postgres_store, submission):
    """A partition delete cancels its queued jobs and asks its running ones to stop."""
    queued = await _enqueue(postgres_store, submission, 1)
    running = await _enqueue(postgres_store, submission, 2)
    [claimed] = await _claim(postgres_store)
    other = queued if claimed.id == running.id else running

    assert await postgres_store.job_repo.cancel_partition_jobs(PARTITION) == 2

    assert (await _row(postgres_store, other.id))["status"] == "CANCELLED"
    assert (await _row(postgres_store, claimed.id))["status"] == "SERIALIZING"
    assert await postgres_store.pool.fetchval("SELECT cancel_requested FROM jobs WHERE id = $1", claimed.id)


async def test_the_sweeper_cancels_queued_jobs_of_a_deleted_partition(postgres_store, submission):
    """The sweeper cancels them: the claim skips them, so nothing else would settle them."""
    job = await _enqueue(postgres_store, submission)
    await postgres_store.pool.execute("DELETE FROM partitions WHERE partition = $1", PARTITION)

    result = await _sweep(postgres_store)

    assert result.cancelled == 1
    row = await _row(postgres_store, job.id)
    assert (row["status"], row["error_code"]) == ("CANCELLED", "deleted")
    assert await _reservations(postgres_store, job.user_id) == 0


# --- supersede, and the content claim's liveness -----------------------------


async def test_a_replace_supersedes_older_queued_ones_with_their_codes(postgres_store, submission, callback_key):
    """A replace supersedes the file's older queued jobs: superseded, token gone, content claim released."""
    older = await _enqueue(postgres_store, submission, callback=True)
    await _content_claim(postgres_store, older.id, older.file_id)
    newer = submission.model_copy(update={"id": "newer", "file_id": older.file_id, "object_key": "uploads/newer"})

    await postgres_store.job_repo.enqueue(newer, default_quota=50, replace=True)

    row = await _row(postgres_store, older.id)
    assert (row["status"], row["error_code"], row["has_token"]) == ("CANCELLED", "superseded", False)
    assert await postgres_store.pool.fetchval("SELECT count(*) FROM file_content_claims") == 0
    assert await _fence_holder(postgres_store, older.file_id) == "newer"


async def test_a_queued_jobs_content_claim_outlives_its_24_hours(postgres_store, submission):
    """Past the claim's 24 hours, a duplicate upload is still refused while the job is unfinished."""
    job = await _enqueue(postgres_store, submission)
    await _content_claim(postgres_store, job.id, job.file_id, expired=True)

    duplicate = await postgres_store.document_repo.claim_content_sha256(
        file_id="duplicate", partition=PARTITION, content_sha256="c" * 64, claim_token="job:duplicate"
    )
    assert duplicate == job.file_id

    await postgres_store.pool.execute("UPDATE jobs SET status = 'FAILED' WHERE id = $1", job.id)
    assert (
        await postgres_store.document_repo.claim_content_sha256(
            file_id="duplicate", partition=PARTITION, content_sha256="c" * 64, claim_token="job:duplicate"
        )
        is None
    )


async def test_a_cancel_of_a_job_that_already_ran_records_its_chunk_removal(postgres_store, submission):
    """A requeued job cancelled, superseded or deleted has no later run to clean up."""
    ran = await _enqueue(postgres_store, submission, 1)
    never_ran = await _enqueue(postgres_store, submission, 2)
    [running] = await _claim(postgres_store)
    assert running.id == ran.id
    await _expire(postgres_store, ran.id)
    await _sweep(postgres_store)  # back to the queue, attempt 1

    assert await postgres_store.job_repo.cancel_job(ran.id) == "cancelled"
    assert await postgres_store.job_repo.cancel_job(never_ran.id) == "cancelled"

    pending = {
        row["id"]: row["vector_removal_pending"]
        for row in await postgres_store.pool.fetch("SELECT id, vector_removal_pending FROM jobs")
    }
    assert pending == {ran.id: True, never_ran.id: False}


async def test_a_superseded_job_that_already_ran_records_its_chunk_removal(postgres_store, submission):
    older = await _enqueue(postgres_store, submission)
    [running] = await _claim(postgres_store)
    await _expire(postgres_store, older.id)
    await _sweep(postgres_store)
    newer = submission.model_copy(update={"id": "newer", "file_id": older.file_id, "object_key": "uploads/newer"})

    await postgres_store.job_repo.enqueue(newer, default_quota=50, replace=True)

    row = await postgres_store.pool.fetchrow(
        "SELECT status, error_code, vector_removal_pending FROM jobs WHERE id = $1", older.id
    )
    assert tuple(row) == ("CANCELLED", "superseded", True)


# --- review of #1560 ---------------------------------------------------------


async def test_cancel_of_a_job_purged_between_its_reads_is_unknown(postgres_store, submission, monkeypatch):
    job = await _enqueue(postgres_store, submission)
    repository = postgres_store.job_repo
    lock = repository._lock_queue_file

    async def lock_then_purge(connection, job_id, **kwargs):
        located = await lock(connection, job_id, **kwargs)
        await postgres_store.pool.execute("DELETE FROM jobs WHERE id = $1", job_id)
        return located

    monkeypatch.setattr(repository, "_lock_queue_file", lock_then_purge)
    assert await repository.cancel_job(job.id) == "unknown"


async def test_cancel_of_a_job_whose_id_was_reused_meanwhile_leaves_the_new_upload(
    postgres_store, submission, monkeypatch
):
    """Purged between the two reads and its id reused for another file: that upload isn't the one cancelled."""
    job = await _enqueue(postgres_store, submission)
    repository = postgres_store.job_repo
    lock = repository._lock_queue_file

    async def lock_then_reuse(connection, job_id, **kwargs):
        located = await lock(connection, job_id, **kwargs)
        await postgres_store.pool.execute(
            "UPDATE jobs SET file_id = 'another-file', object_key = 'uploads/another' WHERE id = $1", job_id
        )
        return located

    monkeypatch.setattr(repository, "_lock_queue_file", lock_then_reuse)
    assert await repository.cancel_job(job.id) == "unknown"
    assert (await _row(postgres_store, job.id))["status"] == "QUEUED"


async def test_a_delete_cancels_a_replace_enqueued_while_it_starts(postgres_store, submission, monkeypatch):
    """A replace of an unfenced file, mid-enqueue, is cancelled with the file, not left queued."""
    first = await _enqueue(postgres_store, submission)
    [running] = await _claim(postgres_store)
    assert await _commit(postgres_store, running)
    assert (
        await postgres_store.job_repo.settle_job(
            job_id=first.id, attempt=running.attempt, owner="worker-a", status=DocumentStatus.COMPLETED
        )
        == "settled"
    )
    assert await _fence_holder(postgres_store, first.file_id) is None

    fences = postgres_store.job_repo._file_fence_repo
    acquire = fences.acquire
    acquired, resume = asyncio.Event(), asyncio.Event()

    enqueue_connection = None

    async def acquire_then_pause(**kwargs):
        nonlocal enqueue_connection
        fence = await acquire(**kwargs)
        enqueue_connection = kwargs["_connection"]
        acquired.set()
        await resume.wait()
        return fence

    monkeypatch.setattr(fences, "acquire", acquire_then_pause)
    replace = submission.model_copy(update={"id": "mid-enqueue", "file_id": first.file_id, "object_key": "uploads/m"})
    enqueue = asyncio.create_task(postgres_store.job_repo.enqueue(replace, default_quota=50, replace=True))
    delete = None
    try:
        await asyncio.wait_for(acquired.wait(), timeout=5)
        delete = asyncio.create_task(
            postgres_store.job_repo.cancel_file_jobs(PARTITION, first.file_id, delete_holder_id="delete-1")
        )
        # Waits in the database, on the enqueue's creation lock.
        await _wait_until_blocked_by(postgres_store, enqueue_connection)
    except BaseException:
        resume.set()
        await _abandon(enqueue, delete)
        raise
    finally:
        resume.set()
    try:
        await asyncio.wait_for(enqueue, timeout=5)
        cancelled = await asyncio.wait_for(delete, timeout=5)
    finally:
        await _abandon(enqueue, delete)

    assert cancelled == 1
    row = await _row(postgres_store, "mid-enqueue")
    assert (row["status"], row["error_code"]) == ("CANCELLED", "deleted")
    assert await _fence_holder(postgres_store, first.file_id) == "delete-1"


async def test_an_enqueue_into_the_partition_waits_for_its_cancel(postgres_store, submission, monkeypatch):
    """The partition's row, held FOR UPDATE: no enqueue adds a file between the cancel's read and its cancels."""
    first = await _enqueue(postgres_store, submission, 1)
    repository = postgres_store.job_repo
    cancel_jobs = job_repo_module.cancel_queue_jobs_on
    reading, resume = asyncio.Event(), asyncio.Event()
    batch_connection = None

    async def pause_in_the_batch(connection, *args, **kwargs):
        nonlocal batch_connection
        batch_connection = connection
        reading.set()
        await resume.wait()
        return await cancel_jobs(connection, *args, **kwargs)

    monkeypatch.setattr(job_repo_module, "cancel_queue_jobs_on", pause_in_the_batch)
    cancel = asyncio.create_task(repository.cancel_partition_jobs(PARTITION))
    enqueue = None
    try:
        await asyncio.wait_for(reading.wait(), timeout=5)
        # Another file: neither its creation lock nor its fence is the batch's.
        enqueue = asyncio.create_task(_enqueue(postgres_store, submission, 2))
        await _wait_until_blocked_by(postgres_store, batch_connection)
        assert not enqueue.done()
    except BaseException:
        resume.set()
        await _abandon(cancel, enqueue)
        raise
    finally:
        resume.set()
    try:
        cancelled = await asyncio.wait_for(cancel, timeout=5)
        late = await asyncio.wait_for(enqueue, timeout=5)
    finally:
        await _abandon(cancel, enqueue)

    assert cancelled == 1
    assert (await _row(postgres_store, first.id))["status"] == "CANCELLED"
    # Admitted after the cancel: the partition's delete cancels it in its own transaction.
    assert (await _row(postgres_store, late.id))["status"] == "QUEUED"


async def test_a_partition_cancel_is_all_or_nothing(postgres_store, submission, monkeypatch):
    first = await _enqueue(postgres_store, submission, 1)
    second = await _enqueue(postgres_store, submission, 2)
    cancel_jobs = job_repo_module.cancel_queue_jobs_on

    async def cancel_then_fail(*args, **kwargs):
        await cancel_jobs(*args, **kwargs)
        raise RuntimeError("failed after the cancel")

    monkeypatch.setattr(job_repo_module, "cancel_queue_jobs_on", cancel_then_fail)
    with pytest.raises(RuntimeError, match="failed after the cancel"):
        await postgres_store.job_repo.cancel_partition_jobs(PARTITION)

    for job in (first, second):
        assert (await _row(postgres_store, job.id))["status"] == "QUEUED"
    assert await _reservations(postgres_store, submission.user_id) == 2


async def test_a_partition_cancel_takes_the_same_locks_whatever_its_size(postgres_store, submission):
    """No lock per job or per file in Postgres's shared lock table: 30,000 queued files ran it out of
    memory when each took two advisory locks. Row locks live in the rows."""
    from services.persistence.queue_cancel import cancel_queue_jobs_on

    unlimited = await _create_user(postgres_store, file_quota=-1)

    async def locks_for(partition: str, files: int) -> tuple[int, int]:
        await postgres_store.partition_repo.create_partition(partition)
        for index in range(files):
            job = submission.model_copy(
                update={
                    "id": f"{partition}-{index}",
                    "user_id": unlimited,
                    "partition": partition,
                    "file_id": f"f{index}",
                    "object_key": f"uploads/{partition}-{index}",
                }
            )
            await postgres_store.job_repo.enqueue(job, default_quota=-1)
        async with postgres_store.pool.acquire() as connection, connection.transaction():
            await connection.execute("SELECT 1 FROM partitions WHERE partition = $1 FOR UPDATE", partition)
            assert await cancel_queue_jobs_on(connection, partition=partition) == files
            row = await connection.fetchrow(
                """
                SELECT count(*) FILTER (WHERE locktype = 'advisory') AS advisory, count(*) AS every
                  FROM pg_locks WHERE pid = pg_backend_pid()
                """
            )
            return row["advisory"], row["every"]

    small, large = await locks_for("few", 3), await locks_for("many", 120)

    assert small[0] == large[0] == 0
    # Relation locks only: the plan can add an index, not one lock per job.
    assert large[1] - small[1] < 10


async def test_a_cancel_waits_for_a_replace_enqueue_of_its_unfenced_file(postgres_store, submission, monkeypatch):
    """A replace waiting without the fence is left unfenced once the job it waited on ends. A newer
    replace's enqueue then holds the key and user locks a cancel takes, and waits on the job's row to
    supersede it: the cancel waits for that enqueue first, rather than deadlocking with it."""
    first = await _enqueue(postgres_store, submission)
    [running] = await _claim(postgres_store)
    waiting = submission.model_copy(update={"id": "waiting", "file_id": first.file_id, "object_key": "uploads/w"})
    await postgres_store.job_repo.enqueue(waiting, default_quota=50, replace=True)
    assert await _commit(postgres_store, running)
    assert (
        await postgres_store.job_repo.settle_job(
            job_id=first.id, attempt=running.attempt, owner="worker-a", status=DocumentStatus.COMPLETED
        )
        == "settled"
    )
    assert await _fence_holder(postgres_store, first.file_id) is None

    users = postgres_store.job_repo._user_repo
    lock_users = users.lock_replacement_quota_users
    locked, resume = asyncio.Event(), asyncio.Event()

    enqueue_connection = None

    async def lock_then_pause(connection, *args, **kwargs):
        nonlocal enqueue_connection
        result = await lock_users(connection, *args, **kwargs)
        enqueue_connection = connection
        locked.set()
        await resume.wait()
        return result

    monkeypatch.setattr(users, "lock_replacement_quota_users", lock_then_pause)
    newer = submission.model_copy(update={"id": "newer", "file_id": first.file_id, "object_key": "uploads/n"})
    enqueue = asyncio.create_task(postgres_store.job_repo.enqueue(newer, default_quota=50, replace=True))
    cancel = None
    try:
        await asyncio.wait_for(locked.wait(), timeout=5)
        cancel = asyncio.create_task(postgres_store.job_repo.cancel_job("waiting"))
        await _wait_until_blocked_by(postgres_store, enqueue_connection)
    except BaseException:
        resume.set()
        await _abandon(enqueue, cancel)
        raise
    finally:
        resume.set()
    try:
        await asyncio.wait_for(enqueue, timeout=5)
        outcome = await asyncio.wait_for(cancel, timeout=5)
    finally:
        await _abandon(enqueue, cancel)

    assert outcome == "already_terminal"
    row = await _row(postgres_store, "waiting")
    assert (row["status"], row["error_code"]) == ("CANCELLED", "superseded")
    assert (await _row(postgres_store, "newer"))["status"] == "QUEUED"


@pytest.mark.parametrize("held", ["fence", "partition", "creation"])
async def test_the_orphan_sweep_skips_a_job_whose_fence_is_held(postgres_store, submission, held):
    """It locks the file before the job row, without waiting: an enqueue holds the fence first, a
    partition delete the partition (and then the user the sweep's slot release would also take). An
    enqueue whose fence insert hasn't committed holds the creation lock, which the fence lock can't see."""
    job = await _enqueue(postgres_store, submission)
    await postgres_store.pool.execute("DELETE FROM partitions WHERE partition = $1", PARTITION)
    await postgres_store.partition_repo.create_partition(PARTITION)
    if held != "creation":
        await postgres_store.pool.execute(
            """
            INSERT INTO file_fences (partition_name, file_id, holder_kind, holder_id, expires_at)
            VALUES ($1, $2, 'index', 'a-new-enqueue', now() + interval '2 minutes')
            """,
            PARTITION,
            job.file_id,
        )

    async with postgres_store.pool.acquire() as connection, connection.transaction():
        if held == "creation":
            await postgres_store.job_repo._file_fence_repo.lock_creation(connection, PARTITION, job.file_id)
        elif held == "fence":
            await connection.execute(
                "SELECT 1 FROM file_fences WHERE partition_name = $1 AND file_id = $2 FOR UPDATE",
                PARTITION,
                job.file_id,
            )
        else:
            await connection.execute("SELECT 1 FROM partitions WHERE partition = $1 FOR UPDATE", PARTITION)
        result = await asyncio.wait_for(_sweep(postgres_store), timeout=5)
        assert result.cancelled == 0

    assert (await _sweep(postgres_store)).cancelled == 1
    assert (await _row(postgres_store, job.id))["status"] == "CANCELLED"


async def test_a_cancel_records_its_upload_under_the_key_lock_even_while_shared(postgres_store, submission):
    """The record is the cleanup's only target if the other job ends with no worker left; it waits on the key's lock."""
    shared = await _enqueue(postgres_store, submission, 1)
    other = await _enqueue(postgres_store, submission, 2, object_key=shared.object_key)

    cancel = None
    try:
        async with postgres_store.pool.acquire() as connection, connection.transaction():
            await connection.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", f"indexing-upload-key:{shared.object_key}"
            )
            cancel = asyncio.create_task(postgres_store.job_repo.cancel_job(shared.id))
            await _wait_until_blocked_by(postgres_store, connection)
            assert not cancel.done()
        outcome = await asyncio.wait_for(cancel, timeout=5)
    finally:
        await _abandon(cancel)

    assert outcome == "cancelled"
    assert await _upload_cleanups(postgres_store) == {shared.id: shared.object_key}
    # The cleanup waits while the other job still reads the key.
    assert await postgres_store.job_repo.claim_superseded_uploads(limit=10, source_prefix="/nowhere/") == []
    assert (await _row(postgres_store, other.id))["status"] == "QUEUED"


async def test_a_retried_enqueue_of_a_cancelled_queued_job_gets_its_record(postgres_store, submission, callback_key):
    job = await _enqueue(postgres_store, submission, callback=True)
    assert await postgres_store.job_repo.cancel_job(job.id) == "cancelled"

    retried = await _enqueue(postgres_store, submission, callback=True)

    assert retried.id == job.id and retried.status == DocumentStatus.CANCELLED


# --- Review of #1560 (CodeRabbit, 2026-12-10) ---------------------------------


async def test_a_cancel_clears_the_error_of_the_attempt_before_it(postgres_store, submission):
    """The row reads as cancelled, not as the earlier failure, whose traceback an admin view would show."""
    job = await _enqueue(postgres_store, submission)
    [running] = await _claim(postgres_store)
    assert await _fail(postgres_store, running, ConnectionResetError("lost")) == "requeued"
    assert (await _row(postgres_store, job.id))["error"] is not None

    assert await postgres_store.job_repo.cancel_job(job.id) == "cancelled"

    row = await _row(postgres_store, job.id)
    assert (row["status"], row["error_code"], row["error_reason"], row["error"]) == (
        "CANCELLED",
        "cancelled",
        "cancelled",
        None,
    )


async def test_a_job_id_with_an_upload_still_awaiting_cleanup_is_refused(postgres_store, submission):
    """The record keeps one key per job ID: a new job reusing the ID would have its own key dropped."""
    await postgres_store.pool.execute(
        "INSERT INTO queue_superseded_uploads (job_id, object_key) VALUES ('job-1', 'uploads/an-older-upload')"
    )

    with pytest.raises(ConflictError) as raised:
        await _enqueue(postgres_store, submission)

    assert raised.value.code == "INDEXING_JOB_ID_CONFLICT"
    assert await _row(postgres_store, "job-1") is None


async def test_a_content_claim_released_between_the_insert_and_the_read_is_taken(
    postgres_store, submission, monkeypatch
):
    """A release takes no advisory lock: the holder can be gone by the read, and "reserved" needs a row."""
    holder = await _enqueue(postgres_store, submission)
    await _content_claim(postgres_store, holder.id, holder.file_id)
    original = asyncpg.connection.Connection.fetchrow
    released = False

    async def release_before_the_read(self, query, *args, **kwargs):
        nonlocal released
        if "SELECT file_id, claim_token FROM file_content_claims" in query and not released:
            released = True
            await postgres_store.pool.execute("DELETE FROM file_content_claims")
        return await original(self, query, *args, **kwargs)

    monkeypatch.setattr(asyncpg.connection.Connection, "fetchrow", release_before_the_read)
    claim = await postgres_store.document_repo.claim_content_sha256(
        file_id="other-file", partition=PARTITION, content_sha256="c" * 64, claim_token="indexing:other"
    )

    assert released
    assert claim is None
    assert await postgres_store.pool.fetchval("SELECT claim_token FROM file_content_claims") == "indexing:other"


async def test_a_partition_recreated_while_a_job_joined_the_deleted_one_does_not_adopt_it(
    postgres_store, submission, monkeypatch
):
    """The recreation's transaction can start before that job's admission (waiting on its creator's lock,
    while another of their creations runs): its row is stamped at its insert, not at that start."""
    original = asyncpg.connection.Connection.execute
    counted, resume = asyncio.Event(), asyncio.Event()

    async def pause_on_the_creator_lock(self, query, *args, **kwargs):
        result = await original(self, query, *args, **kwargs)
        if "pg_advisory_xact_lock($1::bigint)" in query and not counted.is_set():
            counted.set()
            await resume.wait()
        return result

    monkeypatch.setattr(asyncpg.connection.Connection, "execute", pause_on_the_creator_lock)
    recreate = asyncio.create_task(
        postgres_store.partition_repo.create_partition(PARTITION, user_id=submission.user_id, max_owned=100)
    )
    try:
        await asyncio.wait_for(counted.wait(), timeout=5)
        stale = await _enqueue(postgres_store, submission)
        await postgres_store.pool.execute("DELETE FROM partitions WHERE partition = $1", PARTITION)
    except BaseException:
        resume.set()
        await _abandon(recreate)
        raise
    finally:
        resume.set()
    await asyncio.wait_for(recreate, timeout=5)

    assert await _claim(postgres_store) == []
    assert (await _sweep(postgres_store)).cancelled == 1
    assert (await _row(postgres_store, stale.id))["status"] == "CANCELLED"


# --- #1604: a delete cancels its queue jobs in its own transaction ---------------


async def test_a_recreated_partition_takes_a_new_upload_of_a_file_whose_job_its_delete_cancelled(
    postgres_store, submission
):
    """#1604's acceptance: no 409 for the new upload, and no sweep needed."""
    stale = await _enqueue(postgres_store, submission)
    await postgres_store.partition_repo.delete_partition(PARTITION)
    row = await _row(postgres_store, stale.id)
    assert (row["status"], row["error_code"]) == ("CANCELLED", "deleted")
    assert await _reservations(postgres_store, stale.user_id) == 0

    await postgres_store.partition_repo.create_partition(PARTITION)
    fresh = await _enqueue(postgres_store, submission, "new", file_id=stale.file_id)

    assert [job.id for job in await _claim(postgres_store)] == [fresh.id]


async def test_the_handoff_skips_a_stale_job_a_delete_left_behind(postgres_store, submission):
    """The safety net: a partition deleted without its jobs (a crash, a manual delete). Its stale job,
    even with the new partition's clock behind, must not take the fresh upload's fence."""
    stale = await _enqueue(postgres_store, submission)
    await postgres_store.pool.execute("DELETE FROM partitions WHERE partition = $1", PARTITION)
    await postgres_store.partition_repo.create_partition(PARTITION)

    await postgres_store.pool.execute(
        "UPDATE partitions SET created_at = clock_timestamp() - interval '1 hour' WHERE partition = $1", PARTITION
    )
    fresh = await _enqueue(postgres_store, submission, "new", file_id=stale.file_id)

    assert await _fence_holder(postgres_store, stale.file_id) == fresh.id
    assert [job.id for job in await _claim(postgres_store)] == [fresh.id]
    assert (await _sweep(postgres_store)).cancelled == 1
    assert (await _row(postgres_store, stale.id))["status"] == "CANCELLED"


async def test_a_partition_delete_cancels_its_queued_jobs_and_stops_its_running_ones(postgres_store, submission):
    queued = await _enqueue(postgres_store, submission, 1)
    await _enqueue(postgres_store, submission, 2)
    [running] = await _claim(postgres_store)
    queued = queued if running.id != queued.id else await postgres_store.job_repo.get_job("job-2")

    assert await postgres_store.partition_repo.delete_partition(PARTITION)

    row = await _row(postgres_store, queued.id)
    assert (row["status"], row["error_code"], row["has_token"]) == ("CANCELLED", "deleted", False)
    running_row = await _row(postgres_store, running.id)
    assert (running_row["status"], running_row["cancel_requested"]) == ("SERIALIZING", True)
    # The queued job's slot is back; the running one keeps its own until it ends.
    assert await _reservations(postgres_store, running.user_id) == 1
    assert await _upload_cleanups(postgres_store) == {queued.id: queued.object_key}


async def test_a_file_delete_cancels_that_files_queued_jobs_only(postgres_store, submission):
    deleted = await _enqueue(postgres_store, submission, 1)
    kept = await _enqueue(postgres_store, submission, 2)

    await postgres_store.document_repo.remove_file_from_partition(deleted.file_id, PARTITION)

    row = await _row(postgres_store, deleted.id)
    assert (row["status"], row["error_code"]) == ("CANCELLED", "deleted")
    assert await _fence_holder(postgres_store, deleted.file_id) is None
    assert (await _row(postgres_store, kept.id))["status"] == "QUEUED"


async def test_a_workspace_cleanup_that_deletes_a_file_cancels_its_queued_jobs(postgres_store, submission):
    first = await _enqueue(postgres_store, submission)
    [running] = await _claim(postgres_store)
    assert await _commit(postgres_store, running)
    assert (
        await postgres_store.job_repo.settle_job(
            job_id=first.id, attempt=running.attempt, owner="worker-a", status=DocumentStatus.COMPLETED
        )
        == "settled"
    )
    replace = submission.model_copy(update={"id": "replace", "file_id": first.file_id, "object_key": "uploads/r"})
    await postgres_store.job_repo.enqueue(replace, default_quota=50, replace=True)
    await postgres_store.pool.execute(
        "UPDATE files SET workspace_cleanup_state = 'CLEANUP_STARTED' WHERE file_id = $1", first.file_id
    )

    async with postgres_store.workspace_repo.cleanup_session(first.file_id, PARTITION) as owned:
        assert await owned.finalize_claimed_file_cleanup(first.file_id, PARTITION)

    row = await _row(postgres_store, "replace")
    assert (row["status"], row["error_code"]) == ("CANCELLED", "deleted")


async def test_the_upload_cleanup_skips_a_key_an_enqueue_holds(postgres_store, submission):
    """A cancel can record a key without its lock: the cleanup waits for the enqueue that holds it."""
    job = await _enqueue(postgres_store, submission)
    assert await postgres_store.job_repo.cancel_job(job.id) == "cancelled"

    async with postgres_store.pool.acquire() as connection, connection.transaction():
        await connection.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", f"indexing-upload-key:{job.object_key}"
        )
        assert await postgres_store.job_repo.claim_superseded_uploads(limit=10, source_prefix="/data/") == []

    # Put back a little, so a later pass reaches the records behind it; then it is taken.
    assert await postgres_store.pool.fetchval(
        "SELECT retry_at > clock_timestamp() FROM queue_superseded_uploads WHERE job_id = $1", job.id
    )
    await postgres_store.pool.execute("UPDATE queue_superseded_uploads SET retry_at = now() WHERE job_id = $1", job.id)
    claimed = await postgres_store.job_repo.claim_superseded_uploads(limit=10, source_prefix="/data/")
    assert [(job_id, key) for job_id, key, _ in claimed] == [(job.id, job.object_key)]


async def test_a_file_delete_cancels_a_replace_enqueued_while_it_starts(postgres_store, submission, monkeypatch):
    """The catalog's file delete waits for a replace of the unfenced file that is mid-enqueue, then cancels it."""
    first = await _enqueue(postgres_store, submission)
    [running] = await _claim(postgres_store)
    assert await _commit(postgres_store, running)
    assert (
        await postgres_store.job_repo.settle_job(
            job_id=first.id, attempt=running.attempt, owner="worker-a", status=DocumentStatus.COMPLETED
        )
        == "settled"
    )
    assert await _fence_holder(postgres_store, first.file_id) is None

    fences = postgres_store.job_repo._file_fence_repo
    acquire = fences.acquire
    acquired, resume = asyncio.Event(), asyncio.Event()
    enqueue_connection = None

    async def acquire_then_pause(**kwargs):
        nonlocal enqueue_connection
        fence = await acquire(**kwargs)
        enqueue_connection = kwargs["_connection"]
        acquired.set()
        await resume.wait()
        return fence

    monkeypatch.setattr(fences, "acquire", acquire_then_pause)
    replace = submission.model_copy(update={"id": "mid-enqueue", "file_id": first.file_id, "object_key": "uploads/m"})
    enqueue = asyncio.create_task(postgres_store.job_repo.enqueue(replace, default_quota=50, replace=True))
    delete = None
    try:
        await asyncio.wait_for(acquired.wait(), timeout=5)
        delete = asyncio.create_task(postgres_store.document_repo.remove_file_from_partition(first.file_id, PARTITION))
        await _wait_until_blocked_by(postgres_store, enqueue_connection)
    except BaseException:
        resume.set()
        await _abandon(enqueue, delete)
        raise
    finally:
        resume.set()
    try:
        await asyncio.wait_for(enqueue, timeout=5)
        deleted = await asyncio.wait_for(delete, timeout=5)
    finally:
        await _abandon(enqueue, delete)

    assert deleted
    row = await _row(postgres_store, "mid-enqueue")
    assert (row["status"], row["error_code"]) == ("CANCELLED", "deleted")


async def test_a_workspace_cleanup_that_declines_to_delete_leaves_the_files_jobs(postgres_store, submission):
    """Not claimed for its final delete: the file stays, so its queued replace stays, with what it holds."""
    first = await _enqueue(postgres_store, submission)
    [running] = await _claim(postgres_store)
    assert await _commit(postgres_store, running)
    assert (
        await postgres_store.job_repo.settle_job(
            job_id=first.id, attempt=running.attempt, owner="worker-a", status=DocumentStatus.COMPLETED
        )
        == "settled"
    )
    replace = submission.model_copy(update={"id": "replace", "file_id": first.file_id, "object_key": "uploads/r"})
    await postgres_store.job_repo.enqueue(replace, default_quota=50, replace=True)
    reserved = await _reservations(postgres_store, replace.user_id)

    async with postgres_store.workspace_repo.cleanup_session(first.file_id, PARTITION) as owned:
        assert not await owned.finalize_claimed_file_cleanup(first.file_id, PARTITION)

    assert await postgres_store.document_repo.file_exists_in_partition(first.file_id, PARTITION)
    row = await _row(postgres_store, "replace")
    assert (row["status"], row["error_code"]) == ("QUEUED", None)
    assert await _reservations(postgres_store, replace.user_id) == reserved
    assert await _upload_cleanups(postgres_store) == {}


async def test_the_upload_cleanup_reads_references_again_once_it_holds_the_keys(
    postgres_store, submission, monkeypatch
):
    """A job of the key committed after the claim began, before it took the key's lock: the claim's first
    snapshot can't see it, so the references are read again, under the lock."""
    job = await _enqueue(postgres_store, submission)
    assert await postgres_store.job_repo.cancel_job(job.id) == "cancelled"
    lock_due = PgJobRepository._lock_due_uploads

    async def lock_then_a_job_of_the_key_commits(connection, limit, source_prefix):
        locked = await lock_due(connection, limit, source_prefix)
        await postgres_store.pool.execute(
            """
            INSERT INTO jobs (id, status, partition, file_id, lane, object_key)
            VALUES ('reader', 'QUEUED', $1, 'other-file', 'cpu', $2)
            """,
            PARTITION,
            job.object_key,
        )
        return locked

    monkeypatch.setattr(PgJobRepository, "_lock_due_uploads", staticmethod(lock_then_a_job_of_the_key_commits))

    assert await postgres_store.job_repo.claim_superseded_uploads(limit=10, source_prefix="/data/") == []


async def test_a_file_delete_waits_for_an_account_delete_on_the_users_row_before_any_job_row(
    postgres_store, submission
):
    """The users of the slots before the job rows, as an enqueue: an account delete holds its user's row, then
    sets its jobs' user_id to NULL, and the file delete doesn't deadlock with it."""
    queued = await _enqueue(postgres_store, submission)
    assert await _reservations(postgres_store, queued.user_id) == 1

    async def null_the_users_jobs(account_delete) -> None:
        await account_delete.execute("UPDATE jobs SET user_id = NULL WHERE user_id = $1", queued.user_id)

    await _holding_user(
        postgres_store,
        queued.user_id,
        lambda: postgres_store.document_repo.remove_file_from_partition(queued.file_id, PARTITION),
        null_the_users_jobs,
    )
    row = await _row(postgres_store, queued.id)
    assert (row["status"], row["error_code"]) == ("CANCELLED", "deleted")


async def test_a_partition_cancel_gives_each_user_back_their_own_slots(postgres_store, submission):
    other_user = await _create_user(postgres_store, file_quota=50)
    for index in range(1, 3):
        await _enqueue(postgres_store, submission, index)
        await _enqueue(postgres_store, submission, f"other-{index}", user_id=other_user)
    counts = {
        user: await postgres_store.pool.fetchval("SELECT file_count FROM users WHERE id = $1", user)
        for user in (submission.user_id, other_user)
    }

    assert await postgres_store.job_repo.cancel_partition_jobs(PARTITION) == 4

    for user, before in counts.items():
        assert await _reservations(postgres_store, user) == 0
        assert await postgres_store.pool.fetchval("SELECT file_count FROM users WHERE id = $1", user) == before - 2


# --- Users before job rows: no deadlock with an account delete or a crossed delete ----


async def _holding_user(store, user_id: int, operation, then) -> None:
    """Hold ``user_id``'s row, start ``operation``, check it waits on that row, then run ``then`` and commit.

    ``then`` touches the rows an account delete, or another delete, takes after the user. If ``operation``
    had locked any of them before the user, ``then`` would wait on it while it waits on the user: Postgres
    aborts one of the two, or ``then`` times out.
    """
    return await _holding(store, ("SELECT 1 FROM users WHERE id = $1 FOR UPDATE", user_id), operation, then)


async def _holding(store, lock: tuple, operation, then):
    """``_holding_user`` for any first lock: ``lock`` is a statement and its arguments.

    The operation is joined on every path, a failed commit included: no session outlives the test.
    """
    task = None
    try:
        async with store.pool.acquire() as holder, holder.transaction():
            await holder.execute(*lock)
            task = asyncio.create_task(operation())
            await _wait_until_blocked_by(store, holder)
            await asyncio.wait_for(then(holder), timeout=5)
        return await asyncio.wait_for(task, timeout=5)
    finally:
        await _abandon(task)


async def _delete_account(holder, user_id: int) -> None:
    await holder.execute("DELETE FROM users WHERE id = $1", user_id)


async def test_a_partition_delete_waits_for_an_account_delete_of_a_member_whose_job_runs(postgres_store, submission):
    """The users of the running jobs too: the partition's delete cascades to the member's membership."""
    member = await _create_user(postgres_store, file_quota=50)
    await postgres_store.membership_repo.add_partition_member(PARTITION, member, "editor")
    await _enqueue(postgres_store, submission, "member", user_id=member)
    [running] = await _claim(postgres_store)
    assert running.user_id == member

    deleted = await _holding_user(
        postgres_store,
        member,
        lambda: postgres_store.partition_repo.delete_partition(PARTITION),
        lambda holder: _delete_account(holder, member),
    )

    assert deleted is True
    assert (await _row(postgres_store, running.id))["cancel_requested"]


async def test_a_file_delete_waits_for_an_account_delete_of_its_uploader_whose_job_runs(postgres_store, submission):
    """A committed job still running holds no slot, but its user is the file's uploader."""
    job = await _enqueue(postgres_store, submission)
    [running] = await _claim(postgres_store)
    assert await _commit(postgres_store, running)

    deleted = await _holding_user(
        postgres_store,
        job.user_id,
        lambda: postgres_store.document_repo.remove_file_from_partition(job.file_id, PARTITION),
        lambda holder: _delete_account(holder, job.user_id),
    )

    assert deleted is True


async def _crossed_file(store, submission, *, uploader: int, slot_owner: int) -> IndexationJob:
    """A file uploaded by ``uploader`` with a queued job holding ``slot_owner``'s slot."""
    job = await _enqueue(store, submission, f"crossed-{uploader}", user_id=slot_owner)
    assert await _reservations(store, slot_owner) == 1
    assert await store.document_repo.add_file_to_partition(
        job.file_id, PARTITION, file_metadata={"source": "x"}, user_id=uploader
    )
    return job


async def _lock_job(holder, job_id: str) -> None:
    await holder.execute("SELECT 1 FROM jobs WHERE id = $1 FOR UPDATE", job_id)


async def test_two_file_deletes_with_crossed_uploaders_and_slot_owners_take_their_users_in_one_order(
    postgres_store, submission
):
    """The other delete holds the uploader as its slot owner, then reaches for this file's job."""
    slot_owner = submission.user_id
    uploader = await _create_user(postgres_store, file_quota=50)
    job = await _crossed_file(postgres_store, submission, uploader=uploader, slot_owner=slot_owner)

    deleted = await _holding_user(
        postgres_store,
        uploader,
        lambda: postgres_store.document_repo.remove_file_from_partition(job.file_id, PARTITION),
        lambda holder: _lock_job(holder, job.id),
    )

    assert deleted is True
    assert await _reservations(postgres_store, slot_owner) == 0


async def test_a_file_delete_takes_a_slot_owner_other_than_its_jobs_user_before_any_job_row(postgres_store, submission):
    """A queued job's slot held under another user than the job's: the delete gives that slot back, so it
    locks that user too, before the job rows. The app reserves under the job's user today; the lock doesn't
    rely on it."""
    job = await _enqueue(postgres_store, submission, "slot-elsewhere")
    slot_owner = await _create_user(postgres_store, file_quota=50)
    await postgres_store.pool.execute(
        "UPDATE file_quota_reservations SET user_id = $1 WHERE id = $2", slot_owner, job.id
    )
    assert await postgres_store.document_repo.add_file_to_partition(
        job.file_id, PARTITION, file_metadata={"source": "x"}, user_id=submission.user_id
    )

    deleted = await _holding_user(
        postgres_store,
        slot_owner,
        lambda: postgres_store.document_repo.remove_file_from_partition(job.file_id, PARTITION),
        lambda holder: _lock_job(holder, job.id),
    )

    assert deleted is True
    assert await _reservations(postgres_store, slot_owner) == 0


async def test_a_workspace_cleanup_takes_its_uploader_and_slot_owners_before_any_file_or_job_row(
    postgres_store, submission
):
    slot_owner = submission.user_id
    uploader = await _create_user(postgres_store, file_quota=50)
    job = await _crossed_file(postgres_store, submission, uploader=uploader, slot_owner=slot_owner)
    await postgres_store.pool.execute(
        "UPDATE files SET workspace_cleanup_state = 'CLEANUP_STARTED' WHERE file_id = $1", job.file_id
    )

    async def finalize() -> bool:
        async with postgres_store.workspace_repo.cleanup_session(job.file_id, PARTITION) as owned:
            return await owned.finalize_claimed_file_cleanup(job.file_id, PARTITION)

    async def touch_the_file_and_its_job(holder) -> None:
        await holder.execute("SELECT 1 FROM files WHERE file_id = $1 FOR UPDATE", job.file_id)
        await _lock_job(holder, job.id)

    assert await _holding_user(postgres_store, uploader, finalize, touch_the_file_and_its_job) is True
    assert (await _row(postgres_store, job.id))["status"] == "CANCELLED"


async def test_a_cancel_waits_for_an_account_delete_on_the_users_row_before_the_jobs(postgres_store, submission):
    job = await _enqueue(postgres_store, submission)

    outcome = await _holding_user(
        postgres_store,
        job.user_id,
        lambda: postgres_store.job_repo.cancel_job(job.id),
        lambda holder: _delete_account(holder, job.user_id),
    )

    assert outcome == "cancelled"
    assert (await _row(postgres_store, job.id))["status"] == "CANCELLED"


_PARTITION_ROW = ("SELECT 1 FROM partitions WHERE partition = $1 FOR UPDATE", PARTITION)


def _fence_row(file_id: str) -> tuple:
    return ("SELECT 1 FROM file_fences WHERE partition_name = $1 AND file_id = $2 FOR UPDATE", PARTITION, file_id)


async def test_a_file_delete_takes_the_partitions_row_before_any_job_row(postgres_store, submission):
    """As an enqueue does: a partition delete in flight finishes first, or the file delete waits for it."""
    job = await _enqueue(postgres_store, submission)

    deleted = await _holding(
        postgres_store,
        _PARTITION_ROW,
        lambda: postgres_store.document_repo.remove_file_from_partition(job.file_id, PARTITION),
        lambda holder: _lock_job(holder, job.id),
    )

    assert deleted is False  # nothing in the catalog; its queued job is still cancelled
    assert (await _row(postgres_store, job.id))["status"] == "CANCELLED"


async def test_a_file_delete_takes_the_fence_before_any_job_row(postgres_store, submission):
    job = await _enqueue(postgres_store, submission)

    await _holding(
        postgres_store,
        _fence_row(job.file_id),
        lambda: postgres_store.document_repo.remove_file_from_partition(job.file_id, PARTITION),
        lambda holder: _lock_job(holder, job.id),
    )

    assert (await _row(postgres_store, job.id))["status"] == "CANCELLED"


async def test_a_workspace_cleanup_takes_the_files_locks_before_its_row_and_its_jobs(postgres_store, submission):
    job = await _crossed_file(postgres_store, submission, uploader=submission.user_id, slot_owner=submission.user_id)
    await postgres_store.pool.execute(
        "UPDATE files SET workspace_cleanup_state = 'CLEANUP_STARTED' WHERE file_id = $1", job.file_id
    )

    async def finalize() -> bool:
        async with postgres_store.workspace_repo.cleanup_session(job.file_id, PARTITION) as owned:
            return await owned.finalize_claimed_file_cleanup(job.file_id, PARTITION)

    async def touch_the_file_and_its_job(holder) -> None:
        await holder.execute("SELECT 1 FROM files WHERE file_id = $1 FOR UPDATE", job.file_id)
        await _lock_job(holder, job.id)

    assert await _holding(postgres_store, _fence_row(job.file_id), finalize, touch_the_file_and_its_job) is True


async def test_a_delete_ends_a_queued_job_that_ran_before_as_a_cancel_does(postgres_store, submission, callback_key):
    """The bulk cancel's end: chunk removal recorded, callback dropped, no stale error or solo run, claim gone."""
    job = await _enqueue(postgres_store, submission, callback=True)
    await _content_claim(postgres_store, job.id, job.file_id)
    [running] = await _claim(postgres_store)
    assert await _fail(postgres_store, running, ConnectionResetError("lost")) == "requeued"
    await postgres_store.pool.execute("UPDATE jobs SET run_alone = true WHERE id = $1", job.id)
    before = await _row(postgres_store, job.id)
    assert (before["status"], before["attempt"], before["has_token"]) == ("QUEUED", 1, True)
    assert before["error"] is not None

    await postgres_store.document_repo.remove_file_from_partition(job.file_id, PARTITION)

    row = await _row(postgres_store, job.id)
    assert (row["status"], row["error_code"], row["error"], row["run_alone"], row["has_token"]) == (
        "CANCELLED",
        "deleted",
        None,
        False,
        False,
    )
    assert before["has_url"] and not row["has_url"]
    assert await postgres_store.pool.fetchval(
        "SELECT vector_removal_pending AND (payload ->> 'callback_done')::boolean FROM jobs WHERE id = $1", job.id
    )
    assert await postgres_store.job_repo.get_queue_callback(job.id) is None
    assert await postgres_store.pool.fetchval("SELECT count(*) FROM file_content_claims") == 0


async def test_a_supersede_of_a_job_that_ran_before_clears_its_error_and_its_solo_run(postgres_store, submission):
    older = await _enqueue(postgres_store, submission)
    [running] = await _claim(postgres_store)
    assert await _fail(postgres_store, running, ConnectionResetError("lost")) == "requeued"
    await postgres_store.pool.execute("UPDATE jobs SET run_alone = true WHERE id = $1", older.id)
    newer = submission.model_copy(update={"id": "newer", "file_id": older.file_id, "object_key": "uploads/newer"})

    await postgres_store.job_repo.enqueue(newer, default_quota=50, replace=True)

    row = await _row(postgres_store, older.id)
    assert (row["status"], row["error_code"], row["error"], row["run_alone"]) == (
        "CANCELLED",
        "superseded",
        None,
        False,
    )


async def test_the_orphan_sweep_skips_a_repair_whose_partition_came_back_and_is_being_deleted(
    postgres_store, submission, monkeypatch
):
    """An earlier repair kept the user's row; a later one must not then wait for a partition behind it.

    The sweep repairs the first orphan (which locks its user to give the slot back), finds the second's
    partition gone, and before it gives that slot back the partition is recreated and a delete of it holds
    its row while it waits for the same user. Waiting for the partition would deadlock; the repair is
    skipped and rolled back, and the delete cancels the job itself.
    """
    from services.persistence.file_fence_repo import PgFileFenceRepository

    for name in ("orphans-a", "orphans-b"):
        await postgres_store.partition_repo.create_partition(name)
    first = await _enqueue(postgres_store, submission, "orphan-a", partition="orphans-a")
    second = await _enqueue(postgres_store, submission, "orphan-b", partition="orphans-b")
    await postgres_store.pool.execute("DELETE FROM partitions WHERE partition IN ('orphans-a', 'orphans-b')")
    reached, resume = asyncio.Event(), asyncio.Event()
    sweep_connection: list = []
    try_lock_creation = PgFileFenceRepository.try_lock_creation

    async def pause_before_the_second_repair(connection, partition, file_id):
        if partition == "orphans-b":
            sweep_connection.append(connection)
            reached.set()
            await resume.wait()
        return await try_lock_creation(connection, partition, file_id)

    monkeypatch.setattr(PgFileFenceRepository, "try_lock_creation", staticmethod(pause_before_the_second_repair))
    sweep = asyncio.create_task(_sweep(postgres_store))
    delete = None
    try:
        await asyncio.wait_for(reached.wait(), timeout=5)
        await postgres_store.partition_repo.create_partition("orphans-b")
        delete = asyncio.create_task(postgres_store.partition_repo.delete_partition("orphans-b"))
        await _wait_until_blocked_by(postgres_store, sweep_connection[0])
        resume.set()
        result = await asyncio.wait_for(sweep, timeout=10)
        deleted = await asyncio.wait_for(delete, timeout=10)
    finally:
        resume.set()
        await _abandon(sweep, delete)

    assert result.cancelled == 1
    assert deleted is True
    for job in (first, second):
        row = await _row(postgres_store, job.id)
        assert (row["status"], row["error_code"]) == ("CANCELLED", "deleted")
    assert await _reservations(postgres_store, submission.user_id) == 0


async def _sweep_while_holding_the_user(store, user_id: int):
    async with store.pool.acquire() as holder, holder.transaction():
        await holder.execute("SELECT 1 FROM users WHERE id = $1 FOR UPDATE", user_id)
        return await asyncio.wait_for(_sweep(store), timeout=5)


async def test_the_sweeper_leaves_a_leftover_whose_user_is_busy_for_the_next_round(postgres_store, submission):
    """The leftover repair waits on no user either: the whole repair is rolled back, its fence release included."""
    job = await _enqueue(postgres_store, submission)
    await _claim(postgres_store)
    await postgres_store.pool.execute("UPDATE jobs SET status = 'FAILED' WHERE id = $1", job.id)

    busy = await _sweep_while_holding_the_user(postgres_store, job.user_id)

    assert (busy.released_slots, busy.released_fences) == (0, 0)
    assert await _fence_holder(postgres_store, job.file_id) == job.id
    result = await _sweep(postgres_store)
    assert (result.released_slots, result.released_fences) == (1, 1)


async def test_the_sweeper_leaves_a_poison_whose_user_is_busy_for_the_next_round(postgres_store, submission):
    """A reclaim that ends the job waits on no user: the job stays expired, and the next round poisons it."""
    job = await _enqueue(postgres_store, submission)
    [running] = await _claim(postgres_store)
    await postgres_store.pool.execute("UPDATE jobs SET run_alone = true, failures = 2 WHERE id = $1", job.id)
    await _expire(postgres_store, job.id)

    busy = await _sweep_while_holding_the_user(postgres_store, job.user_id)

    assert busy.poisoned == ()
    row = await _row(postgres_store, job.id)
    assert (row["status"], row["failures"], row["lease_owner"]) == ("SERIALIZING", 2, running.lease_owner)
    assert (await _sweep(postgres_store)).poisoned == (job.id,)
    assert (await _row(postgres_store, job.id))["status"] == "FAILED"
    assert await _reservations(postgres_store, job.user_id) == 0


async def test_a_cancel_takes_the_upload_key_before_its_users(postgres_store, submission):
    """As an enqueue does: an enqueue of another file with the same key holds the key, then writes the user's row
    (its slot's reservation). Even with no slot to release, the cancel waits on the key first: had it locked the user
    before the key, that write would wait on it while it waits on the key."""
    unlimited = await _create_user(postgres_store, file_quota=-1)
    job = await _enqueue(postgres_store, submission, "keyed", user_id=unlimited)
    assert await _reservations(postgres_store, unlimited) == 0
    key_lock = ("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", f"indexing-upload-key:{job.object_key}")

    async def reserve_a_slot_of_that_user(enqueue) -> None:
        await enqueue.execute("UPDATE users SET file_count = file_count WHERE id = $1", unlimited)

    outcome = await _holding(
        postgres_store, key_lock, lambda: postgres_store.job_repo.cancel_job(job.id), reserve_a_slot_of_that_user
    )

    assert outcome == "cancelled"
    assert await _upload_cleanups(postgres_store) == {job.id: job.object_key}


async def test_cancel_of_a_job_whose_id_was_reused_by_a_ray_job_leaves_it(postgres_store, submission, monkeypatch):
    """Purged after the cancel's first read and its id reused by a Ray job's row (no lane) for the same file and
    key: not a queue job, so not the one cancelled (cancelling it would answer "cancelled" and change nothing)."""
    job = await _enqueue(postgres_store, submission)
    execute = asyncpg.connection.Connection.execute

    async def reuse_as_a_ray_job_once_the_key_is_locked(self, query, *args, **kwargs):
        if "SELECT user_id FROM file_quota_reservations WHERE id = $1" in query:
            await postgres_store.pool.execute("UPDATE jobs SET lane = NULL WHERE id = $1", job.id)
        return await execute(self, query, *args, **kwargs)

    monkeypatch.setattr(asyncpg.connection.Connection, "execute", reuse_as_a_ray_job_once_the_key_is_locked)
    assert await postgres_store.job_repo.cancel_job(job.id) == "unknown"
    monkeypatch.undo()
    assert (await _row(postgres_store, job.id))["status"] == "QUEUED"


async def test_cancel_of_a_job_whose_id_was_reused_for_another_upload_of_the_file_leaves_it(
    postgres_store, submission, monkeypatch
):
    """Same file, another upload key, after the cancel locked the first one: another task, whose key it doesn't
    hold, so it isn't the one cancelled."""
    job = await _enqueue(postgres_store, submission)
    execute = asyncpg.connection.Connection.execute

    async def reuse_once_the_key_is_locked(self, query, *args, **kwargs):
        if "SELECT user_id FROM file_quota_reservations WHERE id = $1" in query:
            await postgres_store.pool.execute("UPDATE jobs SET object_key = 'uploads/another' WHERE id = $1", job.id)
        return await execute(self, query, *args, **kwargs)

    monkeypatch.setattr(asyncpg.connection.Connection, "execute", reuse_once_the_key_is_locked)
    assert await postgres_store.job_repo.cancel_job(job.id) == "unknown"
    monkeypatch.undo()
    assert (await _row(postgres_store, job.id))["status"] == "QUEUED"


async def test_a_partition_delete_lets_a_file_take_one_of_its_users_as_uploader(postgres_store, submission):
    """The delete's users lock waits for an account delete and the counters, not for a foreign-key check on a
    user it locked: a file row that takes that user as its uploader while the delete waits on that row."""
    other = await _create_user(postgres_store, file_quota=50)
    for file_id, uploader in (("file-f", submission.user_id), ("file-g", other)):
        assert await postgres_store.document_repo.add_file_to_partition(
            file_id, PARTITION, file_metadata={"source": "x"}, user_id=uploader
        )
    file_row = ("SELECT 1 FROM files WHERE partition_name = $1 AND file_id = 'file-f' FOR UPDATE", PARTITION)

    async def take_the_other_uploader(update) -> None:
        await update.execute(
            "UPDATE files SET created_by = $2 WHERE partition_name = $1 AND file_id = 'file-f'", PARTITION, other
        )

    deleted = await _holding(
        postgres_store,
        file_row,
        lambda: postgres_store.partition_repo.delete_partition(PARTITION),
        take_the_other_uploader,
    )

    assert deleted is True
    assert await postgres_store.pool.fetchval("SELECT count(*) FROM files WHERE partition_name = $1", PARTITION) == 0


async def test_the_orphan_sweep_never_waits_for_a_user_an_account_delete_holds(postgres_store, submission):
    """The account delete holds the user, then clears the job's user_id: the repair that locked the job's row
    must not then wait for that user. It is rolled back, and the next round cancels the job."""
    await postgres_store.partition_repo.create_partition("orphans-c")
    job = await _enqueue(postgres_store, submission, "orphan-c", partition="orphans-c")
    await postgres_store.pool.execute("DELETE FROM partitions WHERE partition = 'orphans-c'")

    async with postgres_store.pool.acquire() as account_delete, account_delete.transaction():
        await account_delete.execute("SELECT 1 FROM users WHERE id = $1 FOR UPDATE", job.user_id)
        busy = await asyncio.wait_for(_sweep(postgres_store), timeout=5)
        await asyncio.wait_for(
            account_delete.execute("UPDATE jobs SET user_id = NULL WHERE user_id = $1", job.user_id), timeout=5
        )

    assert busy.cancelled == 0
    assert (await _sweep(postgres_store)).cancelled == 1
    row = await _row(postgres_store, job.id)
    assert (row["status"], row["error_code"]) == ("CANCELLED", "deleted")


# --- From the lock-order review: the sweep and the upload cleanup ---------------------


def _key_lock(object_key: str) -> tuple:
    return ("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", f"indexing-upload-key:{object_key}")


async def test_the_orphan_sweep_skips_a_job_whose_upload_key_an_enqueue_holds(postgres_store, submission):
    """The repair holds the user's row by the time it records the upload: an enqueue of another file with the same
    key holds the key, then waits on that user. The repair tries the key, and skips until the next round."""
    await postgres_store.partition_repo.create_partition("orphans-d")
    job = await _enqueue(postgres_store, submission, "orphan-d", partition="orphans-d")
    await postgres_store.pool.execute("DELETE FROM partitions WHERE partition = 'orphans-d'")

    async with postgres_store.pool.acquire() as enqueue, enqueue.transaction():
        await enqueue.execute(*_key_lock(job.object_key))
        busy = await asyncio.wait_for(_sweep(postgres_store), timeout=5)

    assert busy.cancelled == 0
    assert (await _row(postgres_store, job.id))["status"] == "QUEUED"
    assert await _reservations(postgres_store, job.user_id) == 1
    assert (await _sweep(postgres_store)).cancelled == 1
    assert await _upload_cleanups(postgres_store) == {job.id: job.object_key}


async def test_a_cancel_of_a_running_job_takes_its_upload_key_before_its_users(postgres_store, submission):
    """Whatever the status it reads first: a job requeued before its row is locked is cancelled as a queued one."""
    job = await _enqueue(postgres_store, submission)
    await _claim(postgres_store)

    async def reserve_a_slot_of_that_user(enqueue) -> None:
        # An enqueue's slot reservation writes the user's row, which the cancel's users lock conflicts with.
        await enqueue.execute("UPDATE users SET file_count = file_count WHERE id = $1", job.user_id)

    outcome = await _holding(
        postgres_store,
        _key_lock(job.object_key),
        lambda: postgres_store.job_repo.cancel_job(job.id),
        reserve_a_slot_of_that_user,
    )

    assert outcome == "requested"


async def _sweep_while_holding_the_job(store, job_id: str):
    async with store.pool.acquire() as account_delete, account_delete.transaction():
        await account_delete.execute("SELECT 1 FROM jobs WHERE id = $1 FOR UPDATE", job_id)
        return await asyncio.wait_for(_sweep(store), timeout=5)


async def test_the_sweep_clears_no_token_from_a_row_another_transaction_holds(postgres_store, submission, callback_key):
    """An account delete holds its user's jobs while it sets their user_id to NULL, and may wait on a row a repair
    of this round locked: the token clearing skips its rows instead of waiting on them."""
    job = await _enqueue(postgres_store, submission, callback=True)
    [running] = await _claim(postgres_store)
    assert await _fail(postgres_store, running, ValueError("corrupt")) == "failed"
    await postgres_store.pool.execute(
        "UPDATE jobs SET completed_at = clock_timestamp() - interval '2 hours' WHERE id = $1", job.id
    )

    busy = await _sweep_while_holding_the_job(postgres_store, job.id)

    assert busy.tokens_cleared == 0
    assert (await _row(postgres_store, job.id))["has_token"]
    assert (await _sweep(postgres_store)).tokens_cleared == 1


async def test_the_sweep_purges_no_row_another_transaction_holds(postgres_store, submission):
    job = await _enqueue(postgres_store, submission)
    assert await postgres_store.job_repo.cancel_job(job.id) == "cancelled"
    await postgres_store.pool.execute(
        "UPDATE jobs SET completed_at = clock_timestamp() - interval '40 days' WHERE id = $1", job.id
    )

    busy = await _sweep_while_holding_the_job(postgres_store, job.id)

    assert busy.purged == 0
    assert await _row(postgres_store, job.id) is not None
    assert (await _sweep(postgres_store)).purged == 1


async def test_the_upload_cleanup_locks_only_the_keys_of_the_records_it_picks(postgres_store, submission, monkeypatch):
    """Due records it passes over hold no key lock: ones whose key a queued job still reads, and ones another
    transaction holds. A lock function in the WHERE of the LIMIT query ran on them too, and kept each lock until
    commit: the backlog, not the limit, set how many it held."""
    in_use = []
    for index in range(3):
        in_use.append(
            await _enqueue(postgres_store, submission, f"in-use-{index}", object_key=f"uploads/in-use-{index}")
        )
    records = [(job.id, job.object_key, 10) for job in in_use]
    records += [(f"held-{index}", f"uploads/held-{index}", 8) for index in range(3)]
    records += [(f"free-{index}", f"uploads/free-{index}", 1) for index in range(2)]
    for job_id, object_key, minutes_ago in records:
        await postgres_store.pool.execute(
            "INSERT INTO queue_superseded_uploads (job_id, object_key, retry_at)"
            " VALUES ($1, $2, now() - make_interval(mins => $3))",
            job_id,
            object_key,
            minutes_ago,
        )
    held: list[int] = []
    lock_due = PgJobRepository._lock_due_uploads

    async def count_key_locks(connection, limit, source_prefix):
        locked = await lock_due(connection, limit, source_prefix)
        held.append(
            await connection.fetchval(
                "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND pid = pg_backend_pid()"
            )
        )
        return locked

    monkeypatch.setattr(PgJobRepository, "_lock_due_uploads", staticmethod(count_key_locks))
    async with postgres_store.pool.acquire() as other, other.transaction():
        await other.execute("SELECT 1 FROM queue_superseded_uploads WHERE job_id LIKE 'held-%' FOR UPDATE")
        claimed = await asyncio.wait_for(
            postgres_store.job_repo.claim_superseded_uploads(limit=2, source_prefix="/nowhere/"), timeout=5
        )

    assert sorted(job_id for job_id, _, _ in claimed) == ["free-0", "free-1"]
    assert held == [2]


# --- Second lock-order review (Andy, CodeRabbit): settle, cancel, sweep, cleanup ----------


async def test_a_completion_after_the_files_delete_ends_cancelled_without_a_success_callback(
    postgres_store, submission, callback_key
):
    """The job committed, then its file was deleted; its completion must not announce the file."""
    job = await _enqueue(postgres_store, submission, callback=True)
    [running] = await _claim(postgres_store)
    assert await _commit(postgres_store, running)
    assert await postgres_store.document_repo.remove_file_from_partition(job.file_id, PARTITION)

    outcome = await postgres_store.job_repo.settle_job(
        job_id=job.id, attempt=running.attempt, owner="worker-a", status=DocumentStatus.COMPLETED
    )

    assert outcome == "deleted"
    row = await _row(postgres_store, job.id)
    assert (row["status"], row["error_code"]) == ("CANCELLED", "deleted")
    assert await postgres_store.pool.fetchval("SELECT vector_removal_pending FROM jobs WHERE id = $1", job.id)
    assert await postgres_store.job_repo.get_queue_callback(job.id) is None


async def test_a_completion_while_a_delete_holds_the_fence_ends_cancelled(postgres_store, submission, callback_key):
    job = await _enqueue(postgres_store, submission, callback=True)
    [running] = await _claim(postgres_store)
    assert await _commit(postgres_store, running)
    await postgres_store.job_repo.cancel_file_jobs(PARTITION, job.file_id, delete_holder_id="delete-1")

    outcome = await postgres_store.job_repo.settle_job(
        job_id=job.id, attempt=running.attempt, owner="worker-a", status=DocumentStatus.COMPLETED
    )

    assert outcome == "deleted"
    assert (await _row(postgres_store, job.id))["status"] == "CANCELLED"
    assert await postgres_store.job_repo.get_queue_callback(job.id) is None


async def test_a_completion_with_its_catalog_row_still_there_completes(postgres_store, submission):
    """A cancel request alone doesn't mean a delete: with the job's row in the catalog and no delete's fence, the
    job completes."""
    job = await _enqueue(postgres_store, submission)
    [running] = await _claim(postgres_store)
    assert await _commit(postgres_store, running)
    await postgres_store.pool.execute("UPDATE jobs SET cancel_requested = true WHERE id = $1", job.id)

    outcome = await postgres_store.job_repo.settle_job(
        job_id=job.id, attempt=running.attempt, owner="worker-a", status=DocumentStatus.COMPLETED
    )

    assert outcome == "settled"
    assert (await _row(postgres_store, job.id))["status"] == "COMPLETED"


async def test_a_stale_attempts_completion_under_a_delete_leaves_the_live_attempt_its_job(
    postgres_store, submission, callback_key
):
    """An attempt whose job went to another attempt can't end it, even while a delete holds the file's fence:
    its completion is stale, and the live attempt's ends the job."""
    job = await _enqueue(postgres_store, submission, callback=True)
    [first] = await _claim(postgres_store)
    assert await _commit(postgres_store, first)
    await _expire(postgres_store, job.id)
    await _sweep(postgres_store)
    await _make_due(postgres_store, job.id)
    [second] = await _claim(postgres_store, owner="worker-b")
    assert second.attempt > first.attempt
    await postgres_store.job_repo.cancel_file_jobs(PARTITION, job.file_id, delete_holder_id="delete-1")

    outcome = await postgres_store.job_repo.settle_job(
        job_id=job.id, attempt=first.attempt, owner="worker-a", status=DocumentStatus.COMPLETED
    )

    assert outcome == "stale"
    row = await _row(postgres_store, job.id)
    assert (row["status"], row["attempt"], row["lease_owner"]) == ("SERIALIZING", second.attempt, "worker-b")
    assert await _fence_holder(postgres_store, job.file_id) == "delete-1"
    outcome = await postgres_store.job_repo.settle_job(
        job_id=job.id, attempt=second.attempt, owner="worker-b", status=DocumentStatus.COMPLETED
    )
    assert outcome == "deleted"
    assert (await _row(postgres_store, job.id))["status"] == "CANCELLED"


def _reuse_before_the_file_locks(store, job_id: str, *, object_key: str, monkeypatch) -> None:
    """Purge the job and admit another upload under its id, between the cancel's first read and its locks."""
    execute = asyncpg.connection.Connection.execute
    done: list[bool] = []

    async def reuse_on_the_first_lock(self, query, *args, **kwargs):
        if not done and query == "SELECT 1 FROM partitions WHERE partition = $1 FOR KEY SHARE":
            done.append(True)
            old = await store.pool.fetchrow("SELECT * FROM jobs WHERE id = $1", job_id)
            await store.pool.execute("DELETE FROM jobs WHERE id = $1", job_id)
            await store.pool.execute(
                """
                INSERT INTO jobs (id, status, partition, partition_id, file_id, lane, user_id, object_key, created_at)
                VALUES ($1, 'QUEUED', $2, $6, $3, 'cpu', $4, $5, clock_timestamp())
                """,
                job_id,
                old["partition"],
                old["file_id"],
                old["user_id"],
                object_key,
                old["partition_id"],
            )
        return await execute(self, query, *args, **kwargs)

    monkeypatch.setattr(asyncpg.connection.Connection, "execute", reuse_on_the_first_lock)


@pytest.mark.parametrize("same_key", [False, True], ids=["another-key", "same-key"])
async def test_cancel_of_a_job_reused_before_its_file_locks_leaves_the_new_upload(
    postgres_store, submission, monkeypatch, same_key
):
    """The upload's identity comes from the read that chose the locks: a later read would be the new upload's."""
    job = await _enqueue(postgres_store, submission)
    _reuse_before_the_file_locks(
        postgres_store, job.id, object_key=job.object_key if same_key else "uploads/new", monkeypatch=monkeypatch
    )

    outcome = await postgres_store.job_repo.cancel_job(job.id)
    monkeypatch.undo()

    assert outcome == "unknown"
    assert (await _row(postgres_store, job.id))["status"] == "QUEUED"


async def test_an_enqueue_stamps_its_insert_time_not_its_transactions_start(postgres_store, submission, monkeypatch):
    """A job reusing a purged job's id must be newer than it, even from a transaction begun before that job.

    ``cancel_job`` tells the two apart by creation time: stamped when the
    transaction began, both could carry the same one, with the same file and
    key, and the cancel would take the new upload for the old.
    """
    fetchrow = asyncpg.connection.Connection.fetchrow
    began: list = []

    async def wait_before_the_insert(self, query, *args, **kwargs):
        if "INSERT INTO jobs" in query and not began:
            began.append(await fetchrow(self, "SELECT now() AS began"))
            await self.execute("SELECT pg_sleep(0.2)")
        return await fetchrow(self, query, *args, **kwargs)

    monkeypatch.setattr(asyncpg.connection.Connection, "fetchrow", wait_before_the_insert)
    job = await _enqueue(postgres_store, submission)
    monkeypatch.undo()

    created_at = await postgres_store.pool.fetchval("SELECT created_at FROM jobs WHERE id = $1", job.id)
    assert (created_at - began[0]["began"]).total_seconds() >= 0.2


async def test_a_partition_cancel_of_a_missing_partition_cancels_nothing(postgres_store, submission):
    """Nothing locked: a partition recreated meanwhile and its jobs aren't this cancel's; an orphan is the sweep's."""
    job = await _enqueue(postgres_store, submission)
    await postgres_store.pool.execute("DELETE FROM partitions WHERE partition = $1", PARTITION)

    assert await postgres_store.job_repo.cancel_partition_jobs(PARTITION) == 0
    assert (await _row(postgres_store, job.id))["status"] == "QUEUED"


async def test_a_file_cancel_of_a_missing_partition_cancels_nothing(postgres_store, submission):
    """As a partition's: nothing locked keeps the partition from coming back before the file's locks, and a recreated
    partition's upload isn't this cancel's. No delete fence either, which needs the partition's row."""
    job = await _enqueue(postgres_store, submission)
    await postgres_store.pool.execute("DELETE FROM partitions WHERE partition = $1", PARTITION)

    assert await postgres_store.job_repo.cancel_file_jobs(PARTITION, job.file_id, delete_holder_id="delete-1") is None
    assert not await postgres_store.document_repo.remove_file_from_partition(job.file_id, PARTITION)

    assert (await _row(postgres_store, job.id))["status"] == "QUEUED"
    assert await _fence_holder(postgres_store, job.file_id) is None


async def test_a_file_delete_that_found_no_partition_leaves_a_recreated_partitions_file(
    postgres_store, submission, monkeypatch
):
    """Nothing locked once the partition was found missing: a partition recreated meanwhile, with a file of that id,
    is another one's, and the delete ends there instead of removing its row."""
    await postgres_store.pool.execute("DELETE FROM partitions WHERE partition = $1", PARTITION)
    lock = document_repo_module.lock_file_for_delete_on

    async def recreate_after_the_check(connection, *, partition, file_id):
        locked = await lock(connection, partition=partition, file_id=file_id)
        await postgres_store.partition_repo.create_partition(partition)
        await postgres_store.pool.execute(
            "INSERT INTO files (file_id, partition_name, file_metadata) VALUES ($1, $2, '{}'::json)", file_id, partition
        )
        return locked

    monkeypatch.setattr(document_repo_module, "lock_file_for_delete_on", recreate_after_the_check)
    assert not await postgres_store.document_repo.remove_file_from_partition("file-1", PARTITION)
    monkeypatch.undo()

    assert await postgres_store.document_repo.file_exists_in_partition("file-1", PARTITION)


@pytest.mark.parametrize(
    ("kind", "code"),
    [("delete", "DOCUMENT_DELETE_IN_PROGRESS"), ("metadata", "DOCUMENT_METADATA_UPDATE_IN_PROGRESS")],
)
async def test_a_delete_cancel_leaves_another_operations_live_fence(postgres_store, submission, kind, code):
    """A delete takes over indexing only: another delete or a metadata update keeps its fence while its lease runs,
    and the cancel changes nothing. Once that lease ran out it goes ahead, and the same delete can run it again."""
    job = await _enqueue(postgres_store, submission)

    async def hand_fence(expires: str, holder: str = "other") -> None:
        await postgres_store.pool.execute(
            f"""
            UPDATE file_fences SET holder_kind = $3, holder_id = $4, expires_at = clock_timestamp() + {expires}
             WHERE partition_name = $1 AND file_id = $2
            """,
            PARTITION,
            job.file_id,
            kind,
            holder,
        )

    if kind == "metadata":
        # Only the same delete again is let through: a metadata fence is refused whatever its holder id.
        await hand_fence("interval '1 minute'", holder="delete-1")
        with pytest.raises(ConflictError):
            await postgres_store.job_repo.cancel_file_jobs(PARTITION, job.file_id, delete_holder_id="delete-1")
        assert (await _row(postgres_store, job.id))["status"] == "QUEUED"

    await hand_fence("interval '1 minute'")
    with pytest.raises(ConflictError) as refused:
        await postgres_store.job_repo.cancel_file_jobs(PARTITION, job.file_id, delete_holder_id="delete-1")
    assert refused.value.code == code
    assert (await _row(postgres_store, job.id))["status"] == "QUEUED"
    assert await _fence_holder(postgres_store, job.file_id) == "other"

    await hand_fence("- interval '1 second'")
    assert await postgres_store.job_repo.cancel_file_jobs(PARTITION, job.file_id, delete_holder_id="delete-1") == 1
    assert await _fence_holder(postgres_store, job.file_id) == "delete-1"
    assert await postgres_store.job_repo.cancel_file_jobs(PARTITION, job.file_id, delete_holder_id="delete-1") == 0
    assert await _fence_holder(postgres_store, job.file_id) == "delete-1"


@pytest.mark.parametrize("operation", ["settle", "cancel"])
async def test_a_settle_or_cancel_of_a_job_whose_partition_is_gone_takes_the_files_creation_lock(
    postgres_store, submission, operation
):
    """With no partition or fence row left to lock, the creation lock is what a file's cancel shares with them: the
    cancel locks the slot's user, then the job's row; a settle holds the row, then releases the slot on that user."""
    job = await _enqueue(postgres_store, submission)
    [running] = await _claim(postgres_store)
    assert await postgres_store.partition_repo.delete_partition(PARTITION)
    assert await _fence_holder(postgres_store, job.file_id) is None

    async def run():
        if operation == "cancel":
            return await postgres_store.job_repo.cancel_job(job.id)
        return await postgres_store.job_repo.settle_job(
            job_id=job.id, attempt=running.attempt, owner="worker-a", status=DocumentStatus.CANCELLED
        )

    task = None
    try:
        async with postgres_store.pool.acquire() as holder, holder.transaction():
            await PgFileFenceRepository.lock_creation(holder, PARTITION, job.file_id)
            task = asyncio.create_task(run())
            await _wait_until_blocked_by(postgres_store, holder)
        outcome = await asyncio.wait_for(task, timeout=5)
    finally:
        await _abandon(task)

    assert outcome == ("requested" if operation == "cancel" else "settled")


async def test_a_repeated_file_cancel_counts_only_what_it_did(postgres_store, submission):
    job = await _enqueue(postgres_store, submission)
    await _claim(postgres_store)

    assert await postgres_store.job_repo.cancel_file_jobs(PARTITION, job.file_id) == 1
    assert await postgres_store.job_repo.cancel_file_jobs(PARTITION, job.file_id) == 0
    assert (await _row(postgres_store, job.id))["cancel_requested"]


async def _orphans(store, submission, *names: str) -> list[IndexationJob]:
    jobs = []
    for name in names:
        await store.partition_repo.create_partition(f"orphans-{name}")
        jobs.append(await _enqueue(store, submission, f"orphan-{name}", partition=f"orphans-{name}"))
    await store.pool.execute(
        "DELETE FROM partitions WHERE partition = ANY($1::text[])", [f"orphans-{name}" for name in names]
    )
    return jobs


async def test_the_orphan_sweep_moves_past_a_busy_orphan(postgres_store, submission):
    """One orphan whose key an enqueue holds must not hold back the next one, round after round."""
    busy, free = await _orphans(postgres_store, submission, "e1", "e2")
    assert busy.id < free.id

    async with postgres_store.pool.acquire() as enqueue, enqueue.transaction():
        await enqueue.execute(*_key_lock(busy.object_key))
        first = await postgres_store.job_repo.sweep_queue(batch_size=1)
        second = await postgres_store.job_repo.sweep_queue(batch_size=1)

    assert (first.cancelled, second.cancelled) == (0, 1)
    assert (await _row(postgres_store, free.id))["status"] == "CANCELLED"
    assert (await _row(postgres_store, busy.id))["status"] == "QUEUED"
    # Past the end, the scan starts over: the busy one is retried and, free now, cancelled.
    assert (await postgres_store.job_repo.sweep_queue(batch_size=1)).cancelled == 0
    assert (await postgres_store.job_repo.sweep_queue(batch_size=1)).cancelled == 1
    assert (await _row(postgres_store, busy.id))["status"] == "CANCELLED"


async def test_the_lease_sweep_moves_past_a_busy_reclaim(postgres_store, submission):
    """One expired lease whose repair waits on a busy user must not hold back the next one, round after round."""
    other_user = await _create_user(postgres_store, file_quota=50)
    busy = await _enqueue(postgres_store, submission, 1)
    free = await _enqueue(postgres_store, submission, 2, user_id=other_user)
    await _claim(postgres_store)
    await _claim(postgres_store)
    # Both poisoned once reclaimed, which gives their slot back on their user's row.
    await postgres_store.pool.execute(
        "UPDATE jobs SET run_alone = true, failures = 2 WHERE id = ANY($1::text[])", [busy.id, free.id]
    )
    await _expire(postgres_store, busy.id)
    await _expire(postgres_store, free.id)

    async with postgres_store.pool.acquire() as holder, holder.transaction():
        await holder.execute("SELECT 1 FROM users WHERE id = $1 FOR UPDATE", busy.user_id)
        first = await asyncio.wait_for(postgres_store.job_repo.sweep_queue(batch_size=1), timeout=5)
        second = await asyncio.wait_for(postgres_store.job_repo.sweep_queue(batch_size=1), timeout=5)

    assert (first.poisoned, second.poisoned) == ((), (free.id,))
    assert (await _row(postgres_store, busy.id))["status"] == "SERIALIZING"
    # Past the end, the scan starts over: the busy one is retried and, free now, poisoned.
    assert (await postgres_store.job_repo.sweep_queue(batch_size=1)).poisoned == ()
    assert (await postgres_store.job_repo.sweep_queue(batch_size=1)).poisoned == (busy.id,)


async def test_the_orphan_sweep_reaches_a_job_whose_id_is_empty(postgres_store, submission):
    """An id is any text: the scan's start has no lower bound, so the empty string isn't left out."""
    await postgres_store.pool.execute(
        """
        INSERT INTO jobs (id, status, partition, file_id, lane, user_id, payload, object_key, created_at)
        VALUES ('', 'QUEUED', 'gone', 'file-x', 'cpu', $1, '{}', 'uploads/empty-id', now())
        """,
        submission.user_id,
    )

    assert (await postgres_store.job_repo.sweep_queue(batch_size=1)).cancelled == 1
    assert (await _row(postgres_store, ""))["status"] == "CANCELLED"


async def test_retention_keeps_a_finished_job_that_still_holds_a_claim_or_a_fence(postgres_store, submission):
    """The leftover repair finds holds through their job's row: a job past retention that still holds one stays until
    it is released, even when the leftover scan is past it this round, and the general purge keeps it too."""
    claimed = await _enqueue(postgres_store, submission, 1)
    fenced = await _enqueue(postgres_store, submission, 2)
    await _content_claim(postgres_store, claimed.id, claimed.file_id)
    await postgres_store.pool.execute(
        "DELETE FROM file_quota_reservations WHERE id = ANY($1::text[])", [claimed.id, fenced.id]
    )
    await postgres_store.pool.execute(
        """
        UPDATE jobs SET status = 'FAILED', completed_at = clock_timestamp() - interval '60 days'
         WHERE id = ANY($1::text[])
        """,
        [claimed.id, fenced.id],
    )
    await postgres_store.pool.execute(
        "DELETE FROM file_fences WHERE partition_name = $1 AND file_id = $2", PARTITION, claimed.file_id
    )

    assert await postgres_store.job_repo.purge_terminal_jobs(older_than=datetime.now(UTC)) == 0
    # The leftover scan is past both jobs this round: retention must not remove them under it.
    postgres_store.job_repo._leftover_cursor = "zzz"
    first = await postgres_store.job_repo.sweep_queue(batch_size=1, retention_days=30)
    assert (first.released_claims, first.released_fences, first.purged) == (0, 0, 0)

    second = await postgres_store.job_repo.sweep_queue(batch_size=1, retention_days=30)
    third = await postgres_store.job_repo.sweep_queue(batch_size=1, retention_days=30)
    assert (second.released_claims, third.released_fences) == (1, 1)
    assert await postgres_store.pool.fetchval("SELECT count(*) FROM file_content_claims") == 0
    assert await _fence_holder(postgres_store, fenced.file_id) is None
    # Released, each goes with its round's retention.
    assert (second.purged, third.purged) == (1, 1)


async def test_a_held_job_does_not_take_a_purgeable_jobs_place_in_the_retention_batch(postgres_store, submission):
    """The hold checks apply before the batch's limit: an old job whose fence the leftover repair can't release yet
    must not fill the batch, round after round, ahead of a job that can go."""
    held = await _enqueue(postgres_store, submission, 1)
    purgeable = await _enqueue(postgres_store, submission, 2)
    await postgres_store.pool.execute("DELETE FROM file_quota_reservations")
    await postgres_store.pool.execute(
        "DELETE FROM file_fences WHERE partition_name = $1 AND file_id = $2", PARTITION, purgeable.file_id
    )
    for job, age in ((held, 60), (purgeable, 50)):
        await postgres_store.pool.execute(
            """
            UPDATE jobs SET status = 'FAILED', completed_at = clock_timestamp() - make_interval(days => $2)
             WHERE id = $1
            """,
            job.id,
            age,
        )

    async with postgres_store.pool.acquire() as holder, holder.transaction():
        await holder.execute(*_fence_row(held.file_id))
        result = await asyncio.wait_for(postgres_store.job_repo.sweep_queue(batch_size=1), timeout=5)

    assert (result.released_fences, result.purged) == (0, 1)
    assert await _row(postgres_store, purgeable.id) is None
    assert await _fence_holder(postgres_store, held.file_id) == held.id


async def test_the_purge_keeps_no_ray_task_for_its_expired_fence(postgres_store, submission):
    """No repair releases what a Ray task left: its expired fence stays until the file's next operation, and its
    history goes on age alone, as before. A queue job keeps its row while it holds one."""
    await postgres_store.pool.execute(
        """
        INSERT INTO jobs (id, status, partition, file_id, user_id, completed_at)
        VALUES ('ray-task', 'FAILED', $1, 'ray-file', $2, clock_timestamp() - interval '60 days')
        """,
        PARTITION,
        submission.user_id,
    )
    await postgres_store.pool.execute(
        """
        INSERT INTO file_fences (partition_name, file_id, holder_kind, holder_id, expires_at)
        VALUES ($1, 'ray-file', 'index', 'ray-task', clock_timestamp() - interval '59 days')
        """,
        PARTITION,
    )
    queued = await _enqueue(postgres_store, submission)
    await postgres_store.pool.execute("DELETE FROM file_quota_reservations")
    await postgres_store.pool.execute(
        "UPDATE jobs SET status = 'FAILED', completed_at = clock_timestamp() - interval '60 days' WHERE id = $1",
        queued.id,
    )

    assert await postgres_store.job_repo.purge_terminal_jobs(older_than=datetime.now(UTC)) == 1
    assert await postgres_store.pool.fetchval("SELECT id FROM jobs WHERE id = 'ray-task'") is None
    assert (await _row(postgres_store, queued.id))["status"] == "FAILED"


async def _locks_waiting(store, n: int, timeout: float = 5.0) -> None:
    """Return once ``n`` backends of this database wait on a lock."""
    deadline = asyncio.get_running_loop().time() + timeout
    while (
        await store.pool.fetchval(
            "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' AND datname = current_database()"
        )
        < n
    ):
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError(f"fewer than {n} sessions waiting on a lock within {timeout}s")
        await asyncio.sleep(0.02)


@pytest.mark.parametrize("delete", ["file_cancel", "file_delete", "partition_delete", "cancel_job"])
@pytest.mark.parametrize("finish", ["settle", "commit", "fail", "give_back"])
async def test_a_delete_and_a_workers_end_of_another_file_never_deadlock_through_its_heartbeat(
    postgres_store, submission, delete, finish
):
    """A heartbeat locks a worker's job rows across files. A delete takes the user before the job rows, so the
    worker's end of another file of that user (a settle giving its slot back, a commit counting a file with no slot)
    takes the user before its row too: otherwise delete, end and heartbeat wait on each other."""
    if finish == "commit":
        # No slot reserved: the commit counts the file on the user's row.
        unlimited = await _create_user(postgres_store, file_quota=-1)
        submission = submission.model_copy(update={"user_id": unlimited})
    a = await _enqueue(postgres_store, submission, "a")
    if delete == "partition_delete":
        await postgres_store.partition_repo.create_partition("other-part")
        b = await _enqueue(postgres_store, submission, "b", partition="other-part")
    else:
        b = await _enqueue(postgres_store, submission, "b")
    claimed = await _claim(postgres_store, limit=2)
    assert {job.id for job in claimed} == {a.id, b.id}
    running_b = next(job for job in claimed if job.id == b.id)
    if finish == "give_back":
        # A cancel asked first: the give-back ends the job and gives its slot back, instead of requeueing it.
        await postgres_store.pool.execute("UPDATE jobs SET cancel_requested = true WHERE id = $1", b.id)

    deleting = {
        "file_cancel": lambda: postgres_store.job_repo.cancel_file_jobs(PARTITION, a.file_id, delete_holder_id="d-1"),
        "file_delete": lambda: postgres_store.document_repo.remove_file_from_partition(a.file_id, PARTITION),
        "partition_delete": lambda: postgres_store.job_repo.cancel_partition_jobs(PARTITION),
        "cancel_job": lambda: postgres_store.job_repo.cancel_job(a.id),
    }[delete]

    def finishing():
        if finish == "commit":
            return _commit(postgres_store, running_b)
        if finish == "fail":
            return postgres_store.job_repo.fail_job(
                job_id=b.id,
                attempt=running_b.attempt,
                owner="worker-a",
                error="boom",
                error_reason="boom",
                failure=Failure("fatal", "unexpected", retryable=False),
            )
        if finish == "give_back":
            return postgres_store.job_repo.give_back_job(job_id=b.id, attempt=running_b.attempt, owner="worker-a")
        return postgres_store.job_repo.settle_job(
            job_id=b.id, attempt=running_b.attempt, owner="worker-a", status=DocumentStatus.CANCELLED
        )

    tasks: list[asyncio.Task] = []
    heartbeat_error = None
    try:
        async with postgres_store.pool.acquire() as heartbeat:
            transaction = heartbeat.transaction()
            await transaction.start()
            # The heartbeat's statement locks the worker's rows in id order: job-a, then job-b.
            await heartbeat.execute("SELECT 1 FROM jobs WHERE id = $1 FOR UPDATE", a.id)
            tasks.append(asyncio.create_task(deleting()))
            await _locks_waiting(postgres_store, 1)
            tasks.append(asyncio.create_task(finishing()))
            await _locks_waiting(postgres_store, 2)
            try:
                await heartbeat.execute("SELECT 1 FROM jobs WHERE id = $1 FOR UPDATE", b.id)
                await transaction.commit()
            except asyncpg.DeadlockDetectedError as exc:
                heartbeat_error = exc
                await transaction.rollback()
        results = await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=10)
    finally:
        await _abandon(*tasks)

    assert heartbeat_error is None
    assert not [result for result in results if isinstance(result, BaseException)], results


async def test_the_sweepers_repairs_end_jobs_while_a_commit_names_their_user(postgres_store, submission):
    """A foreign-key check on the user (a catalog commit's file row naming it, held until it commits) isn't a writer of
    the row: a reclaim that gives a slot back must not read it as busy and skip the job, round after round."""
    cancelled = await _enqueue(postgres_store, submission, 1)
    poisoned = await _enqueue(postgres_store, submission, 2)
    await _claim(postgres_store)
    await _claim(postgres_store)
    await postgres_store.pool.execute("UPDATE jobs SET cancel_requested = true WHERE id = $1", cancelled.id)
    await postgres_store.pool.execute("UPDATE jobs SET run_alone = true, failures = 2 WHERE id = $1", poisoned.id)
    await _expire(postgres_store, cancelled.id, poisoned.id)

    async with postgres_store.pool.acquire() as commit, commit.transaction():
        await commit.execute("SELECT 1 FROM users WHERE id = $1 FOR KEY SHARE", submission.user_id)
        result = await asyncio.wait_for(_sweep(postgres_store), timeout=5)

    assert (result.cancelled, result.poisoned) == (1, (poisoned.id,))
    assert (await _row(postgres_store, cancelled.id))["status"] == "CANCELLED"
    assert (await _row(postgres_store, poisoned.id))["status"] == "FAILED"
    assert await _reservations(postgres_store, submission.user_id) == 0


@pytest.mark.parametrize("end", ["settle", "fail", "give_back"])
async def test_a_jobs_end_does_not_wait_for_a_commit_naming_its_user(postgres_store, submission, end):
    """A job's end locks its users ``FOR NO KEY UPDATE``: it still waits for an account delete, but not for a
    foreign-key check on the user, such as another file's commit naming it, held until that commit ends."""
    job = await _enqueue(postgres_store, submission)
    [running] = await _claim(postgres_store)
    ends = {
        "settle": lambda: postgres_store.job_repo.settle_job(
            job_id=job.id, attempt=running.attempt, owner="worker-a", status=DocumentStatus.CANCELLED
        ),
        "fail": lambda: _fail(postgres_store, running, ValueError("broken file")),
        "give_back": lambda: postgres_store.job_repo.give_back_job(
            job_id=job.id, attempt=running.attempt, owner="worker-a"
        ),
    }

    async with postgres_store.pool.acquire() as commit, commit.transaction():
        await commit.execute("SELECT 1 FROM users WHERE id = $1 FOR KEY SHARE", submission.user_id)
        await asyncio.wait_for(ends[end](), timeout=5)

    assert (await _row(postgres_store, job.id))["status"] != "SERIALIZING"


async def test_the_leftover_sweep_moves_past_a_busy_hold(postgres_store, submission):
    """A finished job whose file is busy must not hold back the next one's leftover holds, round after round."""
    busy = await _enqueue(postgres_store, submission, 1)
    free = await _enqueue(postgres_store, submission, 2)
    assert busy.id < free.id
    await postgres_store.pool.execute(
        "UPDATE jobs SET status = 'FAILED' WHERE id = ANY($1::text[])", [busy.id, free.id]
    )

    async with postgres_store.pool.acquire() as holder, holder.transaction():
        await holder.execute(*_fence_row(busy.file_id))
        first = await asyncio.wait_for(postgres_store.job_repo.sweep_queue(batch_size=1), timeout=5)
        second = await asyncio.wait_for(postgres_store.job_repo.sweep_queue(batch_size=1), timeout=5)

    assert (first.released_fences, second.released_fences) == (0, 1)
    assert await _fence_holder(postgres_store, busy.file_id) == busy.id
    assert await _fence_holder(postgres_store, free.file_id) is None
    # Past the end, the scan starts over: the busy one is retried and, free now, released.
    assert (await postgres_store.job_repo.sweep_queue(batch_size=1)).released_fences == 0
    assert (await postgres_store.job_repo.sweep_queue(batch_size=1)).released_fences == 1
    assert await _fence_holder(postgres_store, busy.file_id) is None


@pytest.mark.parametrize("reuse", ["another_file", "same_file_of_the_recreated_partition"])
async def test_the_orphan_repair_leaves_a_job_its_id_now_names_in_a_live_partition(
    postgres_store, submission, monkeypatch, reuse
):
    """Found as an orphan, then purged and its id reused by a job of a live partition before the repair locks it.

    With the same partition name and file, only the orphan recheck tells the recreated partition's job apart.
    """
    [orphan] = await _orphans(postgres_store, submission, "f1")
    try_lock = PgJobRepository._try_lock_queue_file
    reused: list[bool] = []

    async def reuse_then_lock(connection, partition, file_id):
        if not reused:
            reused.append(True)
            if reuse == "another_file":
                await postgres_store.pool.execute(
                    """
                    UPDATE jobs SET partition = $2, partition_id = (SELECT id FROM partitions WHERE partition = $2::varchar),
                           file_id = 'reused-file', created_at = clock_timestamp()
                     WHERE id = $1
                    """,
                    orphan.id,
                    PARTITION,
                )
            else:
                await postgres_store.partition_repo.create_partition(orphan.partition)
                await postgres_store.pool.execute(
                    """UPDATE jobs SET created_at = clock_timestamp(),
                       partition_id = (SELECT id FROM partitions WHERE partition = jobs.partition)
                       WHERE id = $1""",
                    orphan.id,
                )
        return await try_lock(connection, partition, file_id)

    monkeypatch.setattr(PgJobRepository, "_try_lock_queue_file", staticmethod(reuse_then_lock))
    result = await _sweep(postgres_store)
    monkeypatch.undo()

    assert result.cancelled == 0
    row = await _row(postgres_store, orphan.id)
    assert row["status"] == "QUEUED"


async def test_an_orphans_slot_is_not_handed_to_another_orphan(postgres_store, submission):
    """A first upload and its waiting replace, both left by a deleted partition: the replace will never run, so the
    first one's slot is given back, not handed to it."""
    user_id = submission.user_id
    await postgres_store.user_repo.try_reserve_file_slot(user_id, "first", default_quota=-1)
    for job_id, payload, age in (("first", {}, 120.0), ("second", {"replace": True}, 60.0)):
        await postgres_store.pool.execute(
            """
            INSERT INTO jobs (id, status, partition, file_id, lane, user_id, payload, object_key, created_at)
            VALUES ($1, 'QUEUED', 'gone', 'file-x', 'cpu', $2, $3, $4, now() - make_interval(secs => $5))
            """,
            job_id,
            user_id,
            payload,
            f"uploads/{job_id}",
            age,
        )
    assert await _reservations(postgres_store, user_id) == 1

    result = await postgres_store.job_repo.sweep_queue(batch_size=1)

    assert result.cancelled == 1
    assert (await _row(postgres_store, "first"))["status"] == "CANCELLED"
    assert await _reservations(postgres_store, user_id) == 0


async def test_a_released_slot_is_not_handed_to_a_job_without_a_partition_id(postgres_store, submission):
    """#1622: a first upload's slot goes to its waiting replace only if that replace belongs to the partition by id.
    One without an id is an orphan the claim never takes, so the slot is given back, even with the partition's
    clock behind."""
    first = await _enqueue(postgres_store, submission)
    await postgres_store.pool.execute(
        """
        INSERT INTO jobs (id, status, partition, file_id, lane, user_id, payload, object_key, created_at)
        VALUES ('replace-no-id', 'QUEUED', $1, $2, 'cpu', $3, $4, 'uploads/replace-no-id', clock_timestamp())
        """,
        PARTITION,
        first.file_id,
        submission.user_id,
        {"replace": True},
    )
    await postgres_store.pool.execute(
        "UPDATE partitions SET created_at = clock_timestamp() - interval '1 hour' WHERE partition = $1", PARTITION
    )
    assert await _reservations(postgres_store, submission.user_id) == 1

    assert await postgres_store.job_repo.cancel_job(first.id) == "cancelled"

    assert await _reservations(postgres_store, submission.user_id) == 0


async def test_the_upload_cleanup_moves_past_records_whose_key_is_busy(postgres_store):
    """The oldest due record's key is held: it goes back a little, and the next pass takes the record behind it."""
    for job_id, minutes_ago in (("busy", 10), ("free", 5)):
        await postgres_store.pool.execute(
            "INSERT INTO queue_superseded_uploads (job_id, object_key, retry_at)"
            " VALUES ($1, $2, now() - make_interval(mins => $3))",
            job_id,
            f"uploads/{job_id}",
            minutes_ago,
        )

    async with postgres_store.pool.acquire() as enqueue, enqueue.transaction():
        await enqueue.execute(*_key_lock("uploads/busy"))
        first = await postgres_store.job_repo.claim_superseded_uploads(limit=1, source_prefix="/nowhere/")
        second = await postgres_store.job_repo.claim_superseded_uploads(limit=1, source_prefix="/nowhere/")

    assert first == []
    assert [job_id for job_id, _, _ in second] == ["free"]


# --- Why a running job was asked to stop, whichever way it ends ------------------


async def _end_by(store, job: IndexationJob, way: str):
    """End a claimed attempt one of the five ways a running job ends."""
    if way == "complete":
        return await store.job_repo.settle_job(
            job_id=job.id, attempt=job.attempt, owner=job.lease_owner, status=DocumentStatus.COMPLETED
        )
    if way == "cancelled-settle":
        return await store.job_repo.settle_job(
            job_id=job.id, attempt=job.attempt, owner=job.lease_owner, status=DocumentStatus.CANCELLED
        )
    if way == "fail":
        return await _fail(store, job, ValueError("broken file"))
    if way == "give-back":
        return await store.job_repo.give_back_job(job_id=job.id, attempt=job.attempt, owner=job.lease_owner)
    await _expire(store, job.id)
    return await _sweep(store)


_ENDS = ["complete", "cancelled-settle", "fail", "give-back", "reclaim"]


@pytest.mark.parametrize("way", _ENDS)
async def test_a_committed_job_whose_file_is_deleted_ends_deleted_whichever_way_it_ends(
    postgres_store, submission, way
):
    """The delete removed the row the job committed; only the job's row still says why it was asked to stop."""
    job = await _enqueue(postgres_store, submission)
    [running] = await _claim(postgres_store)
    assert await _commit(postgres_store, running)
    assert await postgres_store.document_repo.remove_file_from_partition(job.file_id, PARTITION)

    await _end_by(postgres_store, running, way)

    row = await _row(postgres_store, job.id)
    assert (row["status"], row["error_code"]) == ("CANCELLED", "deleted")


@pytest.mark.parametrize("way", _ENDS[1:])
async def test_a_job_a_delete_stops_before_its_commit_ends_deleted(postgres_store, submission, way):
    job = await _enqueue(postgres_store, submission)
    [running] = await _claim(postgres_store)
    assert await postgres_store.job_repo.cancel_file_jobs(PARTITION, job.file_id) == 1

    await _end_by(postgres_store, running, way)

    row = await _row(postgres_store, job.id)
    assert (row["status"], row["error_code"]) == ("CANCELLED", "deleted")


@pytest.mark.parametrize("deleted_after", [False, True], ids=["cancel-only", "then-deleted"])
async def test_a_users_cancel_of_a_running_job_ends_cancelled_unless_its_file_is_deleted(
    postgres_store, submission, deleted_after
):
    job = await _enqueue(postgres_store, submission)
    [running] = await _claim(postgres_store)
    assert await postgres_store.job_repo.cancel_job(job.id) == "requested"
    assert await postgres_store.pool.fetchval("SELECT cancel_reason FROM jobs WHERE id = $1", job.id) == "cancelled"
    if deleted_after:
        await postgres_store.job_repo.cancel_file_jobs(PARTITION, job.file_id)

    await _fail(postgres_store, running, ValueError("broken file"))

    expected = "deleted" if deleted_after else "cancelled"
    assert (await _row(postgres_store, job.id))["error_code"] == expected


async def test_a_completion_stopped_by_a_users_cancel_keeps_its_reason(postgres_store, submission):
    """A completion of a job a user asked to stop, with no catalog row naming it, ends CANCELLED as a delete's
    would, but labelled ``cancelled``: only a delete says ``deleted``."""
    job = await _enqueue(postgres_store, submission)
    [running] = await _claim(postgres_store)
    assert await postgres_store.job_repo.cancel_job(job.id) == "requested"

    outcome = await postgres_store.job_repo.settle_job(
        job_id=job.id, attempt=running.attempt, owner="worker-a", status=DocumentStatus.COMPLETED
    )

    assert outcome == "deleted"
    row = await _row(postgres_store, job.id)
    assert (row["status"], row["error_code"]) == ("CANCELLED", "cancelled")


async def test_a_users_cancel_after_a_delete_keeps_the_deletes_reason(postgres_store, submission):
    """The other order: a delete asked the running job to stop first, so its file is gone whatever the user asks."""
    job = await _enqueue(postgres_store, submission)
    [running] = await _claim(postgres_store)
    await postgres_store.job_repo.cancel_file_jobs(PARTITION, job.file_id)
    assert await postgres_store.pool.fetchval("SELECT cancel_reason FROM jobs WHERE id = $1", job.id) == "deleted"

    assert await postgres_store.job_repo.cancel_job(job.id) == "requested"

    assert await postgres_store.pool.fetchval("SELECT cancel_reason FROM jobs WHERE id = $1", job.id) == "deleted"
    await _fail(postgres_store, running, ValueError("broken file"))
    assert (await _row(postgres_store, job.id))["error_code"] == "deleted"


async def test_a_requeue_after_the_commit_clears_the_reason_with_the_request(postgres_store, submission):
    """A cancel after the commit is a no-op: neither the request nor its reason outlives it."""
    job = await _enqueue(postgres_store, submission)
    [running] = await _claim(postgres_store)
    assert await _commit(postgres_store, running)
    await postgres_store.job_repo.cancel_file_jobs(PARTITION, job.file_id)

    assert (
        await postgres_store.job_repo.give_back_job(job_id=job.id, attempt=running.attempt, owner="worker-a")
        == DocumentStatus.QUEUED
    )

    row = await postgres_store.pool.fetchrow(
        "SELECT status, cancel_requested, cancel_reason FROM jobs WHERE id = $1", job.id
    )
    assert tuple(row) == ("QUEUED", False, None)


@pytest.mark.parametrize("asked_by", ["cancel", "delete", "nobody"])
async def test_the_reclaim_of_a_job_it_ends_records_its_upload_for_cleanup(postgres_store, submission, asked_by):
    """Its worker, which would have settled the upload, is gone: a cancel, a delete, or a poisoning crash."""
    job = await _enqueue(postgres_store, submission)
    [running] = await _claim(postgres_store)
    if asked_by == "cancel":
        assert await postgres_store.job_repo.cancel_job(job.id) == "requested"
    elif asked_by == "delete":
        await postgres_store.job_repo.cancel_file_jobs(PARTITION, job.file_id)
    else:
        # The solo run's last crash: the reclaim poisons it.
        await postgres_store.pool.execute(
            "UPDATE jobs SET run_alone = true, failures = max_attempts - 1 WHERE id = $1", job.id
        )

    await _expire(postgres_store, job.id)
    await _sweep(postgres_store)

    assert (await _row(postgres_store, job.id))["status"] in ("CANCELLED", "FAILED")
    assert await _upload_cleanups(postgres_store) == {job.id: job.object_key}


@pytest.mark.parametrize("asked_by", ["cancel", "delete"])
async def test_a_give_back_that_ends_the_job_records_its_upload_for_cleanup(postgres_store, submission, asked_by):
    """An answer lost, or cut by the shutdown, must not leave the upload: a terminal job is never swept again (#1614)."""
    job = await _enqueue(postgres_store, submission)
    [running] = await _claim(postgres_store)
    if asked_by == "cancel":
        assert await postgres_store.job_repo.cancel_job(job.id) == "requested"
    else:
        await postgres_store.job_repo.cancel_file_jobs(PARTITION, job.file_id)

    assert (
        await postgres_store.job_repo.give_back_job(job_id=job.id, attempt=running.attempt, owner="worker-a")
        == DocumentStatus.CANCELLED
    )

    assert await _upload_cleanups(postgres_store) == {job.id: job.object_key}


async def test_a_give_back_that_requeues_the_job_records_no_upload(postgres_store, submission):
    job = await _enqueue(postgres_store, submission)
    [running] = await _claim(postgres_store)

    assert (
        await postgres_store.job_repo.give_back_job(job_id=job.id, attempt=running.attempt, owner="worker-a")
        == DocumentStatus.QUEUED
    )

    assert await _upload_cleanups(postgres_store) == {}


async def test_the_reclaim_of_a_job_it_requeues_records_no_upload(postgres_store, submission):
    job = await _enqueue(postgres_store, submission)
    await _claim(postgres_store)

    await _expire(postgres_store, job.id)
    await _sweep(postgres_store)

    assert (await _row(postgres_store, job.id))["status"] == "QUEUED"
    assert await _upload_cleanups(postgres_store) == {}


async def test_catalog_commit_blocks_reuse_of_purged_job_id(postgres_store, submission):
    repo = postgres_store.job_repo
    await _enqueue(postgres_store, submission)
    [job] = await _claim(postgres_store)
    assert await _commit(postgres_store, job)
    assert (
        await repo.settle_job(
            job_id=job.id, attempt=job.attempt, owner=job.lease_owner, status=DocumentStatus.COMPLETED
        )
        == "settled"
    )
    await postgres_store.pool.execute("UPDATE jobs SET completed_at=now()-interval '40 days' WHERE id=$1", job.id)
    assert (await _sweep(postgres_store)).purged == 1
    replacement = submission.model_copy(update={"object_key": "uploads/new"})
    with pytest.raises(ConflictError) as err:
        await repo.enqueue(replacement, default_quota=50, replace=True)
    assert err.value.code == "INDEXING_JOB_ID_CONFLICT"
    await repo.enqueue(replacement.model_copy(update={"id": "fresh"}), default_quota=50, replace=True)
    assert await repo.cancel_job("fresh") == "cancelled"


async def test_recreated_partition_with_earlier_clock_cannot_claim_old_job(postgres_store, submission):
    [old] = await _orphans(postgres_store, submission, "backwards")
    await postgres_store.partition_repo.create_partition(old.partition)
    await postgres_store.pool.execute(
        "UPDATE partitions SET created_at=clock_timestamp()-interval '10 minutes' WHERE partition=$1", old.partition
    )
    assert await _claim(postgres_store) == []
    assert (await _sweep(postgres_store)).cancelled == 1


def _session_in(store, time_zone: str):
    """A pool whose sessions run in ``time_zone``: a worker or a writer configured away from UTC."""
    from contextlib import asynccontextmanager

    class Pool:
        @asynccontextmanager
        async def acquire(self):
            async with store.pool.acquire() as conn:
                await conn.execute(f"SET TIME ZONE '{time_zone}'")
                yield conn

    return Pool


@pytest.mark.parametrize("time_zone", ["UTC", "America/New_York", "Asia/Tokyo"])
async def test_a_job_keeps_its_partition_whatever_the_sessions_time_zone(postgres_store, submission, time_zone):
    """#1622: which jobs belong to a partition never depends on a clock. A live job is claimed and not swept from
    any session's time zone."""
    job = await _enqueue(postgres_store, submission)
    worker = PgJobRepository(_session_in(postgres_store, time_zone))

    assert (await worker.sweep_queue()).cancelled == 0
    [claimed] = await worker.claim_jobs(lanes=["cpu"], limit=1, owner="worker", lease_seconds=90)
    assert claimed.id == job.id


@pytest.mark.parametrize("time_zone", ["UTC", "America/New_York", "Asia/Tokyo"])
async def test_a_job_without_a_partition_id_is_an_orphan_whatever_the_time_zone(postgres_store, submission, time_zone):
    """#1622: no queue job is written without its partition's id (only ``enqueue`` writes them, and it always
    records it), so a job without one is never matched by time, which a session's time zone could shift by hours.
    It is never claimed, handed the file's fence or a quota slot, and the sweeper cancels it."""
    orphan = await _enqueue(postgres_store, submission)
    await postgres_store.pool.execute("UPDATE jobs SET partition_id = NULL WHERE id = $1", orphan.id)
    worker = PgJobRepository(_session_in(postgres_store, time_zone))

    assert await worker.claim_jobs(lanes=["cpu"], limit=1, owner="worker", lease_seconds=90) == []
    assert (await worker.sweep_queue()).cancelled == 1
    assert (await _row(postgres_store, orphan.id))["status"] == "CANCELLED"


async def test_sweeping_a_committed_legacy_job_keeps_its_catalog_row(postgres_store, submission, callback_key):
    """A missing partition ID prevents recovery even if the original partition still exists."""
    job = await _enqueue(postgres_store, submission, callback=True)
    [running] = await _claim(postgres_store)
    assert await _commit(postgres_store, running)

    # The worker died after commit. Its retry predates the partition ID migration.
    await _expire(postgres_store, job.id)
    await _sweep(postgres_store)
    before = await _row(postgres_store, job.id)
    assert (before["status"], before["has_token"]) == ("QUEUED", True)
    await _make_due(postgres_store, job.id)
    await postgres_store.pool.execute("UPDATE jobs SET partition_id = NULL WHERE id = $1", job.id)

    assert await _claim(postgres_store) == []
    assert (await _sweep(postgres_store)).cancelled == 1
    row = await _row(postgres_store, job.id)
    assert (row["status"], row["error_code"], row["has_token"]) == ("CANCELLED", "deleted", False)
    assert await postgres_store.pool.fetchval(
        "SELECT (payload ->> 'callback_done')::boolean FROM jobs WHERE id = $1", job.id
    )
    assert await postgres_store.job_repo.get_queue_callback(job.id) is None
    assert await postgres_store.document_repo.get_indexed_by_job(job.file_id, PARTITION) == job.id
    assert await postgres_store.job_repo.pending_vector_removals() == []


async def test_a_job_without_a_partition_id_takes_no_fence_from_a_new_upload(postgres_store, submission):
    """#1622: the fence handoff skips it as it skips a deleted partition's job, even with the partition's clock
    behind."""
    stale = await _enqueue(postgres_store, submission)
    await postgres_store.pool.execute("UPDATE jobs SET partition_id = NULL WHERE id = $1", stale.id)
    # Its fence gone (a crash, a manual cleanup): the next upload's enqueue hands the fence to the file's oldest
    # queued job of the partition, which this one must not be.
    await postgres_store.pool.execute("DELETE FROM file_fences WHERE holder_id = $1", stale.id)
    await postgres_store.pool.execute(
        "UPDATE partitions SET created_at = clock_timestamp() - interval '1 hour' WHERE partition = $1", PARTITION
    )
    fresh = await _enqueue(postgres_store, submission, "new", file_id=stale.file_id)

    assert await _fence_holder(postgres_store, stale.file_id) == fresh.id
    assert [job.id for job in await _claim(postgres_store)] == [fresh.id]


async def test_the_purge_keeps_a_queue_job_that_holds_only_its_slot(postgres_store, submission):
    """A finished queue job whose slot is still reserved (no fence, no claim) keeps its row: the sweeper gives the
    slot back through it."""
    job = await _enqueue(postgres_store, submission)
    await postgres_store.pool.execute("DELETE FROM file_fences WHERE holder_id = $1", job.id)
    await postgres_store.pool.execute("DELETE FROM file_content_claims")
    await postgres_store.pool.execute(
        "UPDATE jobs SET status = 'FAILED', completed_at = clock_timestamp() - interval '60 days' WHERE id = $1",
        job.id,
    )
    assert await _reservations(postgres_store, submission.user_id) == 1

    assert await postgres_store.job_repo.purge_terminal_jobs(older_than=datetime.now(UTC)) == 0
    assert (await _row(postgres_store, job.id))["status"] == "FAILED"

    await postgres_store.pool.execute("DELETE FROM file_quota_reservations WHERE id = $1", job.id)
    assert await postgres_store.job_repo.purge_terminal_jobs(older_than=datetime.now(UTC)) == 1


async def test_a_completion_after_a_dead_deletes_fence_expired_completes(postgres_store, submission):
    """A delete that died after taking the fence over leaves the file in the catalog and its fence to expire: the
    job that committed the file completes, with its success callback, and its chunks stay."""
    job = await _enqueue(postgres_store, submission)
    [running] = await _claim(postgres_store)
    assert await _commit(postgres_store, running)
    await postgres_store.job_repo.cancel_file_jobs(PARTITION, job.file_id, delete_holder_id="dead-delete")
    await postgres_store.pool.execute(
        "UPDATE file_fences SET expires_at = clock_timestamp() - interval '1 second' WHERE holder_id = 'dead-delete'"
    )

    outcome = await postgres_store.job_repo.settle_job(
        job_id=job.id, attempt=running.attempt, owner="worker-a", status=DocumentStatus.COMPLETED
    )

    assert outcome == "settled"
    row = await _row(postgres_store, job.id)
    assert (row["status"], row["error_code"]) == ("COMPLETED", None)
    assert not await postgres_store.pool.fetchval("SELECT vector_removal_pending FROM jobs WHERE id = $1", job.id)


@pytest.mark.parametrize("ending", ["settle", "fail", "give_back", "cancel_job"])
async def test_an_end_whose_partition_came_back_meanwhile_does_not_deadlock_with_its_delete(
    postgres_store, submission, monkeypatch, ending
):
    """A job's partition is deleted while it runs (the job is asked to stop, its slot still held). Its end finds no
    partition row to lock, takes its user, and only then locks the partition again to give the slot back. If the
    partition was recreated meanwhile and is being deleted again, that delete holds it FOR UPDATE and waits for the
    job's user (the job is unfinished and of that partition by name): each waits on the other."""
    job = await _enqueue(postgres_store, submission)
    [running] = await _claim(postgres_store)
    assert await postgres_store.partition_repo.delete_partition(PARTITION)
    if ending == "cancel_job":
        # An orphan left queued (a crash between the delete and the job's end, as the sweep's orphan repair assumes):
        # its cancel takes the same locks, then gives its slot back as a queued end.
        await postgres_store.pool.execute(
            "UPDATE jobs SET status = 'QUEUED', lease_owner = NULL, cancel_requested = false WHERE id = $1", job.id
        )

    users_held = asyncio.Event()
    go_on = asyncio.Event()
    holder_pid: list[int] = []
    original = job_repo_module.lock_job_users_on

    async def pausing(connection, job_id):
        await original(connection, job_id)
        if job_id == job.id and not holder_pid:
            holder_pid.append(await connection.fetchval("SELECT pg_backend_pid()"))
            users_held.set()
            await go_on.wait()

    monkeypatch.setattr(job_repo_module, "lock_job_users_on", pausing)

    def ending_call():
        if ending == "settle":
            return postgres_store.job_repo.settle_job(
                job_id=job.id, attempt=running.attempt, owner="worker-a", status=DocumentStatus.CANCELLED
            )
        if ending == "fail":
            return postgres_store.job_repo.fail_job(
                job_id=job.id,
                attempt=running.attempt,
                owner="worker-a",
                error="boom",
                error_reason="boom",
                failure=Failure("fatal", "unexpected", retryable=False),
            )
        if ending == "give_back":
            return postgres_store.job_repo.give_back_job(job_id=job.id, attempt=running.attempt, owner="worker-a")
        return postgres_store.job_repo.cancel_job(job.id)

    end_task = delete_task = None
    try:
        end_task = asyncio.create_task(ending_call())
        await asyncio.wait_for(users_held.wait(), timeout=5)
        # The partition comes back, and is deleted again while the job's end holds its user.
        await postgres_store.partition_repo.create_partition(PARTITION)
        delete_task = asyncio.create_task(postgres_store.partition_repo.delete_partition(PARTITION))
        await _locks_waiting(postgres_store, 1)
        go_on.set()
        results = await asyncio.wait_for(asyncio.gather(end_task, delete_task, return_exceptions=True), timeout=10)
    finally:
        go_on.set()
        await _abandon(end_task, delete_task)

    assert not [r for r in results if isinstance(r, BaseException)], results
    row = await _row(postgres_store, job.id)
    assert row["status"] == "CANCELLED"
    assert await postgres_store.pool.fetchval("SELECT count(*) FROM file_quota_reservations WHERE id = $1", job.id) == 0


async def test_a_cancelled_settle_records_its_upload_in_its_own_transaction(postgres_store, submission):
    """#1637: a job ended at its start (cancelled while it waited) records its upload for cleanup as it ends, so an
    answer lost after the commit can't leave the upload behind; the worker's own removal of it is then a no-op."""
    job = await _enqueue(postgres_store, submission)
    [running] = await _claim(postgres_store)
    await postgres_store.pool.execute("UPDATE jobs SET cancel_requested = true WHERE id = $1", job.id)

    outcome = await postgres_store.job_repo.settle_job(
        job_id=job.id, attempt=running.attempt, owner="worker-a", status=DocumentStatus.CANCELLED
    )

    assert outcome == "settled"
    assert (await _row(postgres_store, job.id))["status"] == "CANCELLED"
    assert (await _upload_cleanups(postgres_store)) == {job.id: job.object_key}


@pytest.mark.parametrize("ending", ["completed", "stale", "committed"])
async def test_a_settle_that_doesnt_cancel_records_no_upload(postgres_store, submission, ending):
    """A completion's upload is the worker's to settle (it may become the file's original), and a settle that ends
    nothing (another attempt's, or a committed job's cancel) records nothing."""
    job = await _enqueue(postgres_store, submission)
    [running] = await _claim(postgres_store)
    if ending == "committed":
        assert await _commit(postgres_store, running)
    status = DocumentStatus.COMPLETED if ending == "completed" else DocumentStatus.CANCELLED
    owner = "another-worker" if ending == "stale" else "worker-a"

    outcome = await postgres_store.job_repo.settle_job(
        job_id=job.id, attempt=running.attempt, owner=owner, status=status
    )

    assert outcome == {"completed": "settled", "stale": "stale", "committed": "committed"}[ending]
    assert await _upload_cleanups(postgres_store) == {}


async def test_a_cancelled_settle_takes_its_upload_key_before_its_users(postgres_store, submission):
    """Recording the upload takes its key's lock, before the users, in an enqueue's and a cancel's order: an
    enqueue of the same key, holding it while it reserves a slot of that user, doesn't deadlock with it."""
    job = await _enqueue(postgres_store, submission)
    [running] = await _claim(postgres_store)

    async def reserve_a_slot_of_that_user(enqueue) -> None:
        await enqueue.execute("UPDATE users SET file_count = file_count WHERE id = $1", job.user_id)

    outcome = await _holding(
        postgres_store,
        _key_lock(job.object_key),
        lambda: postgres_store.job_repo.settle_job(
            job_id=job.id, attempt=running.attempt, owner="worker-a", status=DocumentStatus.CANCELLED
        ),
        reserve_a_slot_of_that_user,
    )

    assert outcome == "settled"


async def test_a_replace_commit_and_an_account_delete_of_its_user_never_deadlock(
    postgres_store, submission, monkeypatch
):
    """Review of #1560: the replace commit (``update_file_in_partition``) takes the job's users before its row, as
    the insert commit does. Paused right after its check of the job's row, an account delete of the file's owner then
    waits on the users instead of locking the file's row first, and both go through."""
    job = await _enqueue(postgres_store, submission)
    [running] = await _claim(postgres_store)
    assert await _commit(postgres_store, running)
    checked, release = asyncio.Event(), asyncio.Event()
    require = document_repo_module._require_live_queue_attempt

    async def require_then_pause(*args, **kwargs):
        await require(*args, **kwargs)
        checked.set()
        await release.wait()

    monkeypatch.setattr(document_repo_module, "_require_live_queue_attempt", require_then_pause)
    replace = asyncio.create_task(
        postgres_store.document_repo.update_file_in_partition(
            job.file_id,
            PARTITION,
            file_metadata={"source": job.object_key, "replaced": True},
            fence_holder_id=job.id,
            queue_attempt=running.attempt,
            queue_owner=running.lease_owner,
        )
    )
    account_delete = None
    try:
        await asyncio.wait_for(checked.wait(), timeout=5)
        account_delete = asyncio.create_task(
            postgres_store.pool.execute("DELETE FROM users WHERE id = $1", job.user_id)
        )
        await asyncio.sleep(0.3)  # the delete gets as far as it can
        release.set()
        assert await asyncio.wait_for(replace, timeout=10) is True
        await asyncio.wait_for(account_delete, timeout=10)
    finally:
        release.set()
        await _abandon(replace, account_delete)

    assert await postgres_store.pool.fetchval("SELECT count(*) FROM users WHERE id = $1", job.user_id) == 0


async def test_a_completion_while_a_delete_only_holds_the_fence_ends_deleted(postgres_store, submission, callback_key):
    """Review of #1560: a delete takes the file's fence first and runs its transaction later. A completion in between
    finds no stop asked and no reason stored: the delete's fence alone says the file is being deleted, so the job ends
    ``deleted``, not ``cancelled``, with no success callback."""
    job = await _enqueue(postgres_store, submission, callback=True)
    [running] = await _claim(postgres_store)
    assert await _commit(postgres_store, running)
    # As acquire_for_delete does: a delete takes the fence over from the indexing job.
    assert await postgres_store.file_fence_repo.take_over(
        partition=PARTITION,
        file_id=job.file_id,
        kind=FileFenceKind.DELETE,
        holder_id="delete-1",
        expected_holder_id=job.id,
        ttl_seconds=60,
    )
    assert not (await _row(postgres_store, job.id))["cancel_requested"]

    outcome = await postgres_store.job_repo.settle_job(
        job_id=job.id, attempt=running.attempt, owner="worker-a", status=DocumentStatus.COMPLETED
    )

    assert outcome == "deleted"
    row = await _row(postgres_store, job.id)
    assert (row["status"], row["error_code"]) == ("CANCELLED", "deleted")
    assert await postgres_store.job_repo.get_queue_callback(job.id) is None
