"""Queue conformance for 3b-3: cancel, delete, supersede (IDX_03B_SPEC T9 to T13, section 5).

Against Postgres, several connections, no mock of the database.
"""

from __future__ import annotations

import asyncio

import pytest
import pytest_asyncio
from core.models.catalog import DocumentStatus, FileFenceKind, IndexationJob
from core.utils.exceptions import FileFenceLostError
from cryptography.fernet import Fernet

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


# --- cancel (T9, T10) --------------------------------------------------------


async def test_cancel_a_queued_job_releases_everything_at_once(postgres_store, submission, callback_key):
    """T9 (I5)."""
    job = await _enqueue(postgres_store, submission, callback=True)
    await _content_claim(postgres_store, job.id, job.file_id)

    assert await postgres_store.job_repo.cancel_job(job.id) == "cancelled"

    row = await _row(postgres_store, job.id)
    assert (row["status"], row["error_code"], row["has_token"]) == ("CANCELLED", "cancelled", False)
    assert await _fence_holder(postgres_store, job.file_id) is None
    assert await _reservations(postgres_store, job.user_id) == 0
    assert await postgres_store.pool.fetchval("SELECT count(*) FROM file_content_claims") == 0
    assert await _upload_cleanups(postgres_store) == {job.id: job.object_key}
    assert await postgres_store.job_repo.get_queue_callback(job.id) is None
    assert await _claim(postgres_store) == []


async def test_cancel_a_running_job_asks_it_to_stop(postgres_store, submission):
    """T10: seen at the heartbeat; the commit is refused; the worker settles CANCELLED (I6)."""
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


async def test_r4_a_cancel_after_the_commit_is_a_no_op(postgres_store, submission):
    """R4 (I6): the job completes, running or requeued after its commit."""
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


async def test_r3_a_cancel_racing_a_claim_never_completes(postgres_store, submission):
    """R3 (I2, I6): CANCELLED, from QUEUED or through cancel_requested."""
    for round_ in range(12):
        job = await _enqueue(postgres_store, submission, f"r3-{round_}")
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


async def test_r11_a_settle_and_a_cancel_at_the_same_moment(postgres_store, submission):
    """R11 (I2): the first wins; the second changes nothing."""
    for round_ in range(8):
        job = await _enqueue(postgres_store, submission, f"r11-{round_}")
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


# --- delete (T12, T13) -------------------------------------------------------


async def test_r5_a_delete_cancels_a_queued_replace_and_keeps_the_file_gone(postgres_store, submission):
    """R5 (I4)."""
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


async def test_r6_a_delete_refuses_the_commit_of_a_running_replace(postgres_store, submission):
    """R6 (I4, I6)."""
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
    """D20, the review of #1540: the deleted file is not indexed again.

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

    # The delete finishes: the catalog row goes, then its fence.
    await postgres_store.document_repo.remove_file_from_partition(job.file_id, PARTITION)
    await postgres_store.pool.execute("DELETE FROM file_fences WHERE holder_id = 'delete-1'")

    assert await _claim(postgres_store) == []
    assert not await postgres_store.document_repo.file_exists_in_partition(job.file_id, PARTITION)


async def test_a_partition_delete_cancels_every_unfinished_job(postgres_store, submission):
    """T13."""
    queued = await _enqueue(postgres_store, submission, 1)
    running = await _enqueue(postgres_store, submission, 2)
    [claimed] = await _claim(postgres_store)
    other = queued if claimed.id == running.id else running

    assert await postgres_store.job_repo.cancel_partition_jobs(PARTITION) == 2

    assert (await _row(postgres_store, other.id))["status"] == "CANCELLED"
    assert (await _row(postgres_store, claimed.id))["status"] == "SERIALIZING"
    assert await postgres_store.pool.fetchval("SELECT cancel_requested FROM jobs WHERE id = $1", claimed.id)


async def test_the_sweeper_cancels_queued_jobs_of_a_deleted_partition(postgres_store, submission):
    """T13's repair: the claim skips them, so nothing else would settle them."""
    job = await _enqueue(postgres_store, submission)
    await postgres_store.pool.execute("DELETE FROM partitions WHERE partition = $1", PARTITION)

    result = await _sweep(postgres_store)

    assert result.cancelled == 1
    row = await _row(postgres_store, job.id)
    assert (row["status"], row["error_code"]) == ("CANCELLED", "deleted")
    assert await _reservations(postgres_store, job.user_id) == 0


# --- supersede (T11) and the content claim's liveness (section 5) ------------


async def test_a_replace_supersedes_older_queued_ones_with_their_codes(postgres_store, submission, callback_key):
    """T11 (R7's queued half): superseded, token gone, content claim released."""
    older = await _enqueue(postgres_store, submission, callback=True)
    await _content_claim(postgres_store, older.id, older.file_id)
    newer = submission.model_copy(update={"id": "newer", "file_id": older.file_id, "object_key": "uploads/newer"})

    await postgres_store.job_repo.enqueue(newer, default_quota=50, replace=True)

    row = await _row(postgres_store, older.id)
    assert (row["status"], row["error_code"], row["has_token"]) == ("CANCELLED", "superseded", False)
    assert await postgres_store.pool.fetchval("SELECT count(*) FROM file_content_claims") == 0
    assert await _fence_holder(postgres_store, older.file_id) == "newer"


async def test_r16_a_queued_jobs_content_claim_outlives_its_24_hours(postgres_store, submission):
    """R16: a duplicate upload is still refused while the job is unfinished."""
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
    """Section 4: a requeued job cancelled, superseded or deleted has no later run to clean up."""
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

    async def lock_then_purge(connection, job_id):
        located = await lock(connection, job_id)
        await postgres_store.pool.execute("DELETE FROM jobs WHERE id = $1", job_id)
        return located

    monkeypatch.setattr(repository, "_lock_queue_file", lock_then_purge)
    assert await repository.cancel_job(job.id) == "unknown"


async def test_a_delete_cancels_a_replace_enqueued_while_it_starts(postgres_store, submission, monkeypatch):
    """R5, R18: a replace of an unfenced file, mid-enqueue, is cancelled with the file, not left queued."""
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

    async def acquire_then_pause(**kwargs):
        fence = await acquire(**kwargs)
        acquired.set()
        await resume.wait()
        return fence

    monkeypatch.setattr(fences, "acquire", acquire_then_pause)
    replace = submission.model_copy(update={"id": "mid-enqueue", "file_id": first.file_id, "object_key": "uploads/m"})
    enqueue = asyncio.create_task(postgres_store.job_repo.enqueue(replace, default_quota=50, replace=True))
    await asyncio.wait_for(acquired.wait(), timeout=5)
    delete = asyncio.create_task(
        postgres_store.job_repo.cancel_file_jobs(PARTITION, first.file_id, delete_holder_id="delete-1")
    )
    await asyncio.sleep(0.3)
    assert not delete.done()  # waits for the enqueue's creation lock
    resume.set()
    await asyncio.wait_for(enqueue, timeout=5)

    assert await asyncio.wait_for(delete, timeout=5) == 1
    row = await _row(postgres_store, "mid-enqueue")
    assert (row["status"], row["error_code"]) == ("CANCELLED", "deleted")
    assert await _fence_holder(postgres_store, first.file_id) == "delete-1"


async def test_a_partition_cancel_is_all_or_nothing(postgres_store, submission, monkeypatch):
    first = await _enqueue(postgres_store, submission, 1)
    second = await _enqueue(postgres_store, submission, 2)
    repository = postgres_store.job_repo
    cancel_file = repository._cancel_file_jobs_on
    calls = 0

    async def fail_on_the_second_file(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("second file")
        return await cancel_file(*args, **kwargs)

    monkeypatch.setattr(repository, "_cancel_file_jobs_on", fail_on_the_second_file)
    with pytest.raises(RuntimeError, match="second file"):
        await repository.cancel_partition_jobs(PARTITION)

    for job in (first, second):
        assert (await _row(postgres_store, job.id))["status"] == "QUEUED"


@pytest.mark.parametrize("held", ["fence", "partition"])
async def test_the_orphan_sweep_skips_a_job_whose_fence_is_held(postgres_store, submission, held):
    """It locks the file before the job row, without waiting: an enqueue holds the fence first, a
    partition delete the partition (and then the user the sweep's slot release would also take)."""
    job = await _enqueue(postgres_store, submission)
    await postgres_store.pool.execute("DELETE FROM partitions WHERE partition = $1", PARTITION)
    await postgres_store.partition_repo.create_partition(PARTITION)
    await postgres_store.pool.execute(
        """
        INSERT INTO file_fences (partition_name, file_id, holder_kind, holder_id, expires_at)
        VALUES ($1, $2, 'index', 'a-new-enqueue', now() + interval '2 minutes')
        """,
        PARTITION,
        job.file_id,
    )

    async with postgres_store.pool.acquire() as connection, connection.transaction():
        if held == "fence":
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

    async with postgres_store.pool.acquire() as connection, connection.transaction():
        await connection.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", f"indexing-upload-key:{shared.object_key}"
        )
        cancel = asyncio.create_task(postgres_store.job_repo.cancel_job(shared.id))
        await _wait_until_blocked_by(postgres_store, connection)
        assert not cancel.done()

    assert await asyncio.wait_for(cancel, timeout=5) == "cancelled"
    assert await _upload_cleanups(postgres_store) == {shared.id: shared.object_key}
    # The cleanup waits while the other job still reads the key.
    assert await postgres_store.job_repo.claim_superseded_uploads(limit=10, source_prefix="/nowhere/") == []
    assert (await _row(postgres_store, other.id))["status"] == "QUEUED"


async def test_a_retried_enqueue_of_a_cancelled_queued_job_gets_its_record(postgres_store, submission, callback_key):
    job = await _enqueue(postgres_store, submission, callback=True)
    assert await postgres_store.job_repo.cancel_job(job.id) == "cancelled"

    retried = await _enqueue(postgres_store, submission, callback=True)

    assert retried.id == job.id and retried.status == DocumentStatus.CANCELLED
