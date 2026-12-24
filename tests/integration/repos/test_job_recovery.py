"""Queue conformance for 3b-2: settle, retry, give back, reclaim, poison (IDX_03B_SPEC).

Against Postgres, several connections, no mock of the database. Each test
names the races of section 9 it covers (R…) and the invariants it checks (I…).
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import httpx
import pytest
import pytest_asyncio
from core.models.catalog import DocumentStatus, IndexationJob
from core.utils.exceptions import (
    ChunkTimeoutError,
    EmbeddingAPIError,
    FileFenceLostError,
    ObjectNotFoundError,
    ObjectStoreError,
    ParseTimeoutError,
    PostgresError,
    PostgresUnavailableError,
    VDBUnavailableError,
)
from core.utils.failure_kind import Failure, classify_failure
from cryptography.fernet import Fernet
from pymilvus import MilvusException
from services.persistence.job_repo import PgJobRepository
from services.workers.queue_sweeper import QueueSweeper, send_queue_callback

from .test_file_quota_reservations import _create_user, _file_count, _reservations

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="session")]

# Section 6's ``retryable`` kind: a PostgresError other than a lost connection.
# The classifier holds it back as ``unexpected`` until 3b's adapter audit makes
# the repositories raise it (P4, ``transient``), so the tests pass it directly.
_RETRYABLE = Failure("retryable", "transient", retryable=True)

PARTITION = "queue-recovery"
CALLBACK_URL = "https://client.example/callback"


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


class _Sender:
    """Stands in for send_indexing_callback: records every send."""

    def __init__(self, *, block: asyncio.Event | None = None) -> None:
        self.calls: list[dict] = []
        self._block = block

    async def __call__(self, callback_url, partition, file_id, status, **kwargs) -> None:
        self.calls.append({"url": callback_url, "partition": partition, "file_id": file_id, "status": status, **kwargs})
        if self._block is not None:
            await self._block.wait()


async def _enqueue(store, submission, index: int | str = 1, *, callback: bool = False, **update) -> IndexationJob:
    job = submission.model_copy(
        update={"id": f"job-{index}", "file_id": f"file-{index}", "object_key": f"uploads/file-{index}", **update}
    )
    if callback:
        job = job.model_copy(update={"payload": {"callback_url": CALLBACK_URL, "metadata": {"doc_rev": "7"}}})
        return await store.job_repo.enqueue(job, default_quota=50, callback_token="client-secret")
    return await store.job_repo.enqueue(job, default_quota=50)


async def _claim(store, *, owner: str = "worker-a", limit: int = 1, lanes=("cpu",)) -> list[IndexationJob]:
    return await store.job_repo.claim_jobs(lanes=list(lanes), limit=limit, owner=owner, lease_seconds=90)


async def _expire(store, *job_ids: str, started: bool = True) -> None:
    """The worker dies holding the lease: after its start (a crash mid-run), or before it."""
    await store.pool.execute(
        """
        UPDATE jobs SET lease_expires_at = clock_timestamp() - interval '1 second',
                        unstarted_attempt = CASE WHEN $2::boolean THEN NULL ELSE unstarted_attempt END
         WHERE id = ANY($1::text[])
        """,
        list(job_ids),
        started,
    )


async def _make_due(store, *job_ids: str) -> None:
    await store.pool.execute(
        "UPDATE jobs SET available_at = clock_timestamp() - interval '1 second' WHERE id = ANY($1::text[])",
        list(job_ids),
    )


async def _row(store, job_id: str):
    return await store.pool.fetchrow(
        """
        SELECT status, attempt, failures, run_alone, error_code, error_reason, error, first_failed_at,
               available_at, lease_owner, completed_at, cancel_requested, clock_timestamp() AS now,
               payload ? 'callback_token_encrypted' AS has_token
          FROM jobs WHERE id = $1
        """,
        job_id,
    )


async def _fence_holder(store, file_id: str) -> str | None:
    return await store.pool.fetchval(
        "SELECT holder_id FROM file_fences WHERE partition_name = $1 AND file_id = $2", PARTITION, file_id
    )


async def _commit(store, job: IndexationJob, *, workspace_ids: list[str] | None = None) -> bool:
    return await store.document_repo.add_file_to_partition(
        job.file_id,
        job.partition,
        file_metadata={"source": job.object_key},
        user_id=job.user_id,
        quota_reservation_id=job.id,
        fence_holder_id=job.id,
        queue_attempt=job.attempt,
        queue_owner=job.lease_owner,
        queue_workspace_ids=workspace_ids,
    )


async def _fail(store, job: IndexationJob, exc: BaseException) -> str:
    return await store.job_repo.fail_job(
        job_id=job.id,
        attempt=job.attempt,
        owner=job.lease_owner,
        error=f"Traceback ... {type(exc).__name__}: {exc}",
        error_reason=f"{type(exc).__name__}: {exc}",
        failure=classify_failure(exc),
    )


async def _sweep(store):
    return await store.job_repo.sweep_queue()


# --- Settle (T4, T10's end) and I5 ---------------------------------------------


async def test_complete_releases_fence_unconsumed_slot_and_content_claim(postgres_store, submission):
    job = await _enqueue(postgres_store, submission)
    await postgres_store.pool.execute(
        "INSERT INTO file_content_claims (partition_name, content_sha256, file_id, claim_token) VALUES ($1, $2, $3, $4)",
        PARTITION,
        "a" * 64,
        job.file_id,
        f"job:{job.id}",
    )
    [running] = await _claim(postgres_store)
    assert await _reservations(postgres_store, job.user_id) == 1

    assert (
        await postgres_store.job_repo.settle_job(
            job_id=job.id, attempt=running.attempt, owner="worker-a", status=DocumentStatus.COMPLETED
        )
        == "settled"
    )

    row = await _row(postgres_store, job.id)
    assert row["status"] == "COMPLETED" and row["completed_at"] is not None and not row["run_alone"]
    assert await _fence_holder(postgres_store, job.file_id) is None
    assert await _reservations(postgres_store, job.user_id) == 0
    assert await postgres_store.pool.fetchval("SELECT count(*) FROM file_content_claims") == 0


async def test_commit_consumes_the_slot_and_records_its_job(postgres_store, submission):
    job = await _enqueue(postgres_store, submission)
    [running] = await _claim(postgres_store)

    assert await _commit(postgres_store, running)
    assert (
        await postgres_store.job_repo.settle_job(
            job_id=job.id, attempt=running.attempt, owner="worker-a", status=DocumentStatus.COMPLETED
        )
        == "settled"
    )

    assert await postgres_store.document_repo.get_indexed_by_job(job.file_id, PARTITION) == job.id
    assert await _reservations(postgres_store, job.user_id) == 0
    assert await _file_count(postgres_store, job.user_id) == 1


async def test_settle_with_a_stale_token_changes_nothing(postgres_store, submission):
    job = await _enqueue(postgres_store, submission)
    [running] = await _claim(postgres_store)

    for attempt, owner in ((running.attempt + 1, "worker-a"), (running.attempt, "worker-b")):
        assert (
            await postgres_store.job_repo.settle_job(
                job_id=job.id, attempt=attempt, owner=owner, status=DocumentStatus.COMPLETED
            )
            == "stale"
        )
        assert (
            await _fail(
                postgres_store, running.model_copy(update={"attempt": attempt, "lease_owner": owner}), ValueError()
            )
            == "stale"
        )
        assert await postgres_store.job_repo.give_back_job(job_id=job.id, attempt=attempt, owner=owner) is None
    row = await _row(postgres_store, job.id)
    assert row["status"] == "SERIALIZING" and row["lease_owner"] == "worker-a"
    assert await _fence_holder(postgres_store, job.file_id) == job.id


async def test_settle_cancelled_clears_the_callback_token(postgres_store, submission, callback_key):
    job = await _enqueue(postgres_store, submission, callback=True)
    [running] = await _claim(postgres_store)

    assert (
        await postgres_store.job_repo.settle_job(
            job_id=job.id, attempt=running.attempt, owner="worker-a", status=DocumentStatus.CANCELLED
        )
        == "settled"
    )

    row = await _row(postgres_store, job.id)
    assert row["status"] == "CANCELLED" and row["error_code"] == "cancelled" and not row["has_token"]
    assert await postgres_store.job_repo.get_queue_callback(job.id) is None
    assert await _reservations(postgres_store, job.user_id) == 0


async def test_a_retried_enqueue_of_a_cancelled_job_gets_its_record(postgres_store, submission, callback_key):
    """A cancelled job's token goes with ``callback_done``, so the same submission still matches it."""
    job = await _enqueue(postgres_store, submission, callback=True)
    [running] = await _claim(postgres_store)
    await postgres_store.pool.execute("UPDATE jobs SET cancel_requested = true WHERE id = $1", job.id)
    assert (
        await postgres_store.job_repo.settle_job(
            job_id=job.id, attempt=running.attempt, owner="worker-a", status=DocumentStatus.CANCELLED
        )
        == "settled"
    )

    retried = await _enqueue(postgres_store, submission, callback=True)

    assert retried.id == job.id and retried.status == DocumentStatus.CANCELLED


async def test_settle_job_refuses_a_failure(postgres_store, submission):
    with pytest.raises(ValueError, match="fail_job"):
        await postgres_store.job_repo.settle_job(job_id="x", attempt=1, owner="w", status=DocumentStatus.FAILED)


# --- Attempt fencing on the catalog commit (section 4) -------------------------


async def test_r2_a_stale_attempt_commits_heartbeats_and_settles_nothing(postgres_store, submission):
    """R2: I1, I2, I3."""
    job = await _enqueue(postgres_store, submission)
    [slow] = await _claim(postgres_store, owner="slow-worker")
    await _expire(postgres_store, job.id)
    result = await _sweep(postgres_store)
    assert result.sent_solo == 1
    [fresh] = await _claim(postgres_store, owner="fresh-worker")
    assert fresh.attempt == slow.attempt + 1

    assert await _commit(postgres_store, fresh)
    assert (
        await postgres_store.job_repo.settle_job(
            job_id=job.id, attempt=fresh.attempt, owner="fresh-worker", status=DocumentStatus.COMPLETED
        )
        == "settled"
    )

    with pytest.raises(FileFenceLostError):
        await postgres_store.document_repo.update_file_in_partition(
            job.file_id,
            PARTITION,
            file_metadata={"source": "stale"},
            fence_holder_id=job.id,
            queue_attempt=slow.attempt,
            queue_owner="slow-worker",
        )
    renewed = await postgres_store.job_repo.heartbeat_jobs(
        claims=[(job.id, slow.attempt)], owner="slow-worker", lease_seconds=90
    )
    assert renewed == {}
    assert (
        await postgres_store.job_repo.settle_job(
            job_id=job.id, attempt=slow.attempt, owner="slow-worker", status=DocumentStatus.COMPLETED
        )
        == "stale"
    )
    assert await _fail(postgres_store, slow, RuntimeError("late")) == "stale"
    row = await _row(postgres_store, job.id)
    assert row["status"] == "COMPLETED" and row["attempt"] == fresh.attempt
    metadata = await postgres_store.document_repo.get_file_metadata(job.file_id, PARTITION)
    assert metadata["source"] == job.object_key


@pytest.mark.parametrize("next_owner", ["worker-a", "worker-b"])
async def test_a_stale_attempt_cannot_commit_while_the_new_one_runs(postgres_store, submission, next_owner):
    """Section 4: the commit checks the whole fencing token (I1, I3).

    The job is reclaimed and claimed again, by its old worker or another,
    and the old attempt commits while the new one is still running: the job
    is SERIALIZING and the fence is the job's, so only the attempt and the
    owner can refuse it.
    """
    job = await _enqueue(postgres_store, submission)
    [old] = await _claim(postgres_store)
    await _expire(postgres_store, job.id)
    await _sweep(postgres_store)
    [new] = await _claim(postgres_store, owner=next_owner)
    assert (new.id, new.attempt) == (job.id, old.attempt + 1)

    with pytest.raises(FileFenceLostError):
        await _commit(postgres_store, old)
    assert await postgres_store.document_repo.get_indexed_by_job(job.file_id, PARTITION) is None

    assert await _commit(postgres_store, new)
    with pytest.raises(FileFenceLostError):
        await postgres_store.document_repo.update_file_in_partition(
            job.file_id,
            PARTITION,
            file_metadata={"source": "late"},
            fence_holder_id=job.id,
            queue_attempt=old.attempt,
            queue_owner=old.lease_owner,
        )


async def test_a_requested_cancel_refuses_the_commit(postgres_store, submission):
    """I6: a cancel acknowledged before the commit wins."""
    job = await _enqueue(postgres_store, submission)
    [running] = await _claim(postgres_store)
    await postgres_store.pool.execute("UPDATE jobs SET cancel_requested = true WHERE id = $1", job.id)

    with pytest.raises(FileFenceLostError):
        await _commit(postgres_store, running)
    assert await _fail(postgres_store, running, FileFenceLostError(job.file_id, PARTITION)) == "cancelled"

    row = await _row(postgres_store, job.id)
    assert row["status"] == "CANCELLED" and row["error_code"] == "cancelled" and row["failures"] == 0
    assert not await postgres_store.document_repo.file_exists_in_partition(job.file_id, PARTITION)
    assert await _fence_holder(postgres_store, job.file_id) is None


async def test_a_queue_commit_needs_the_whole_fencing_token(postgres_store):
    with pytest.raises(ValueError, match="fence holder"):
        await postgres_store.document_repo.add_file_to_partition("f", PARTITION, queue_attempt=1, queue_owner=None)
    with pytest.raises(ValueError, match="fence holder"):
        await postgres_store.document_repo.add_file_to_partition("f", PARTITION, queue_attempt=1, queue_owner="w")


async def test_a_queue_commit_with_nothing_else_to_write_records_its_job(postgres_store, submission):
    """A replace whose row needs no field still commits (review of #1540).

    ``indexed_by_job`` is what makes a job committed (I8, R8): without it, a
    cancel would end the job CANCELLED and a retry would index again.
    """
    first = await _enqueue(postgres_store, submission)
    [running] = await _claim(postgres_store)
    assert await _commit(postgres_store, running)
    await postgres_store.pool.execute(
        "UPDATE files SET indexed_by_job = 'an-earlier-job' WHERE partition_name = $1 AND file_id = $2",
        PARTITION,
        first.file_id,
    )
    update = postgres_store.document_repo.update_file_in_partition

    with pytest.raises(FileFenceLostError):
        await update(first.file_id, PARTITION, fence_holder_id=first.id, queue_attempt=running.attempt, queue_owner="w")
    assert await postgres_store.document_repo.get_indexed_by_job(first.file_id, PARTITION) == "an-earlier-job"

    assert await update(
        first.file_id, PARTITION, fence_holder_id=first.id, queue_attempt=running.attempt, queue_owner="worker-a"
    )
    assert await postgres_store.document_repo.get_indexed_by_job(first.file_id, PARTITION) == first.id


async def test_r8_a_retried_attempt_finds_its_own_commit_and_settles(postgres_store, submission):
    """R8: a worker died between its commit and its settle (I2)."""
    job = await _enqueue(postgres_store, submission)
    [first] = await _claim(postgres_store)
    assert await _commit(postgres_store, first)
    await _expire(postgres_store, job.id)
    await _sweep(postgres_store)

    [second] = await _claim(postgres_store, owner="worker-b")
    assert await postgres_store.document_repo.get_indexed_by_job(job.file_id, PARTITION) == job.id
    assert (
        await postgres_store.job_repo.settle_job(
            job_id=job.id, attempt=second.attempt, owner="worker-b", status=DocumentStatus.COMPLETED
        )
        == "settled"
    )

    row = await _row(postgres_store, job.id)
    assert (row["status"], row["attempt"], row["failures"]) == ("COMPLETED", 2, 0)
    assert await _file_count(postgres_store, job.user_id) == 1
    assert await _reservations(postgres_store, job.user_id) == 0


async def test_r14_a_settle_that_dies_before_its_commit_leaves_the_job_running(postgres_store, submission, monkeypatch):
    """R14: the settle's writes and releases are one transaction (I2, I5)."""
    job = await _enqueue(postgres_store, submission)
    [first] = await _claim(postgres_store)
    repository = postgres_store.job_repo

    reset = ConnectionResetError("the process died")

    async def die(*args, **kwargs):
        raise reset

    monkeypatch.setattr(repository, "_release_holds", die)
    # The repository translates the dropped session (the adapter audit): a
    # dependency outage, with the reset as its cause.
    with pytest.raises(PostgresUnavailableError) as raised:
        await repository.settle_job(
            job_id=job.id, attempt=first.attempt, owner="worker-a", status=DocumentStatus.COMPLETED
        )
    assert raised.value.__cause__ is reset
    monkeypatch.undo()

    row = await _row(postgres_store, job.id)
    assert row["status"] == "SERIALIZING"
    assert await _fence_holder(postgres_store, job.file_id) == job.id
    await _expire(postgres_store, job.id)
    await _sweep(postgres_store)
    [second] = await _claim(postgres_store)
    assert (
        await repository.settle_job(
            job_id=job.id, attempt=second.attempt, owner="worker-a", status=DocumentStatus.COMPLETED
        )
        == "settled"
    )
    assert await _fence_holder(postgres_store, job.file_id) is None


# --- Reclaim (T8) and P3 -----------------------------------------------------


async def test_r12d_a_shared_crash_is_not_charged_even_if_the_run_was_alone(postgres_store, submission):
    """R12d: a job without run_alone that dies with its worker goes back solo, uncharged."""
    job = await _enqueue(postgres_store, submission)
    [running] = await _claim(postgres_store)
    assert not running.run_alone  # the claim never sets it

    await _expire(postgres_store, job.id)
    result = await _sweep(postgres_store)

    assert (result.reclaimed, result.sent_solo, result.poisoned) == (0, 1, ())
    row = await _row(postgres_store, job.id)
    assert (row["status"], row["failures"], row["run_alone"], row["lease_owner"]) == ("QUEUED", 0, True, None)
    assert row["available_at"] <= row["now"]
    assert await _fence_holder(postgres_store, job.file_id) == job.id  # holds stay
    assert await _reservations(postgres_store, job.user_id) == 1


async def _unstarted_attempt(store, job_id: str) -> int | None:
    return await store.pool.fetchval("SELECT unstarted_attempt FROM jobs WHERE id = $1", job_id)


@pytest.mark.parametrize("solo", [True, False])
async def test_an_attempt_that_never_started_is_requeued_uncharged_as_it_was(postgres_store, submission, solo):
    """#1750: its worker ran nothing of the job, so the expiry is not the job's: no charge, no backoff,
    solo or shared as before, every hold kept."""
    job = await _enqueue(postgres_store, submission)
    await postgres_store.pool.execute("UPDATE jobs SET run_alone = $2, failures = 1 WHERE id = $1", job.id, solo)
    [running] = await _claim(postgres_store)
    assert await _unstarted_attempt(postgres_store, job.id) == running.attempt

    await _expire(postgres_store, job.id, started=False)
    result = await _sweep(postgres_store)

    assert (result.unstarted, result.reclaimed, result.sent_solo, result.poisoned) == (1, 0, 0, ())
    row = await _row(postgres_store, job.id)
    assert (row["status"], row["failures"], row["run_alone"], row["lease_owner"]) == ("QUEUED", 1, solo, None)
    assert row["available_at"] <= row["now"]
    assert await _fence_holder(postgres_store, job.file_id) == job.id
    assert await _reservations(postgres_store, job.user_id) == 1


@pytest.mark.parametrize("solo", [True, False])
async def test_a_cancelled_attempt_that_never_started_ends_cancelled(postgres_store, submission, solo):
    """The cancel is read first: put back, the job would keep ``cancel_requested`` and no claim would take it."""
    job = await _enqueue(postgres_store, submission)
    await postgres_store.pool.execute("UPDATE jobs SET run_alone = $2 WHERE id = $1", job.id, solo)
    [running] = await _claim(postgres_store)
    assert await _unstarted_attempt(postgres_store, job.id) == running.attempt
    await postgres_store.pool.execute("UPDATE jobs SET cancel_requested = true WHERE id = $1", job.id)

    await _expire(postgres_store, job.id, started=False)
    result = await _sweep(postgres_store)

    assert (result.cancelled, result.unstarted, result.reclaimed, result.sent_solo) == (1, 0, 0, 0)
    row = await _row(postgres_store, job.id)
    assert (row["status"], row["failures"]) == ("CANCELLED", 0)
    assert await _fence_holder(postgres_store, job.file_id) is None
    assert await _reservations(postgres_store, job.user_id) == 0


@pytest.mark.parametrize("solo", [True, False])
async def test_a_committed_job_s_unstarted_attempt_still_goes_back_solo(postgres_store, submission, solo):
    """The committed check comes first: the attempt that finishes a committed job renews its lease
    without recording a start, so its marker can't tell whether it ran."""
    job = await _enqueue(postgres_store, submission)
    [first] = await _claim(postgres_store)
    assert await _commit(postgres_store, first)
    assert (
        await postgres_store.job_repo.give_back_job(job_id=job.id, attempt=first.attempt, owner="worker-a")
        == DocumentStatus.QUEUED
    )
    await postgres_store.pool.execute("UPDATE jobs SET run_alone = $2 WHERE id = $1", job.id, solo)
    [running] = await _claim(postgres_store)
    assert await _unstarted_attempt(postgres_store, job.id) == running.attempt

    await _expire(postgres_store, job.id, started=False)
    result = await _sweep(postgres_store)

    assert (result.committed, result.unstarted) == (1, 0)
    row = await _row(postgres_store, job.id)
    assert (row["status"], row["failures"], row["run_alone"]) == ("QUEUED", 0, True)


async def test_a_solo_job_whose_attempts_never_start_is_never_poisoned(postgres_store, submission):
    job = await _enqueue(postgres_store, submission)
    await postgres_store.pool.execute("UPDATE jobs SET run_alone = true WHERE id = $1", job.id)

    for _ in range(4):
        [running] = await _claim(postgres_store)
        await _expire(postgres_store, job.id, started=False)
        await _sweep(postgres_store)

    row = await _row(postgres_store, job.id)
    assert (row["status"], row["failures"], row["attempt"]) == ("QUEUED", 0, 4)


async def test_a_started_attempt_s_expiry_is_still_charged(postgres_store, submission):
    job = await _enqueue(postgres_store, submission)
    await postgres_store.pool.execute("UPDATE jobs SET run_alone = true WHERE id = $1", job.id)
    [running] = await _claim(postgres_store)
    repository = postgres_store.job_repo
    assert (
        await repository.start_job(job_id=job.id, attempt=running.attempt, owner="worker-a", lease_seconds=90) is False
    )
    assert await _unstarted_attempt(postgres_store, job.id) is None

    await _expire(postgres_store, job.id, started=False)  # as it stands: started
    result = await _sweep(postgres_store)

    assert (result.unstarted, result.reclaimed) == (0, 1)
    assert (await _row(postgres_store, job.id))["failures"] == 1


@pytest.mark.parametrize("marker", ["null", "earlier attempt"])
async def test_an_attempt_claimed_by_a_worker_older_than_the_marker_is_charged_as_before(
    postgres_store, submission, marker
):
    """A claim from before the column leaves it null, or at an earlier attempt's number: not this
    attempt's, so its expiry counts as a crash, as it did."""
    job = await _enqueue(postgres_store, submission)
    await postgres_store.pool.execute("UPDATE jobs SET run_alone = true WHERE id = $1", job.id)
    [running] = await _claim(postgres_store)
    await postgres_store.pool.execute(
        "UPDATE jobs SET unstarted_attempt = $2 WHERE id = $1",
        job.id,
        None if marker == "null" else running.attempt - 1,
    )

    await _expire(postgres_store, job.id, started=False)
    result = await _sweep(postgres_store)

    assert (result.unstarted, result.reclaimed) == (0, 1)
    assert (await _row(postgres_store, job.id))["failures"] == 1


async def test_start_job_records_the_start_of_its_own_attempt_only(postgres_store, submission):
    job = await _enqueue(postgres_store, submission)
    [running] = await _claim(postgres_store)
    repository = postgres_store.job_repo

    # Neither a heartbeat nor another attempt's or owner's start marks it started.
    assert await repository.heartbeat_jobs(claims=[(job.id, running.attempt)], owner="worker-a", lease_seconds=90) == {
        job.id: False
    }
    assert (
        await repository.start_job(job_id=job.id, attempt=running.attempt + 1, owner="worker-a", lease_seconds=90)
        is None
    )
    assert (
        await repository.start_job(job_id=job.id, attempt=running.attempt, owner="worker-b", lease_seconds=90) is None
    )
    assert await _unstarted_attempt(postgres_store, job.id) == running.attempt

    await postgres_store.pool.execute("UPDATE jobs SET cancel_requested = true WHERE id = $1", job.id)
    assert (
        await repository.start_job(job_id=job.id, attempt=running.attempt, owner="worker-a", lease_seconds=90) is True
    )
    assert await _unstarted_attempt(postgres_store, job.id) is None


async def test_a_start_after_the_lease_expired_records_nothing(postgres_store, submission):
    job = await _enqueue(postgres_store, submission)
    [running] = await _claim(postgres_store)
    await _expire(postgres_store, job.id, started=False)

    assert (
        await postgres_store.job_repo.start_job(
            job_id=job.id, attempt=running.attempt, owner="worker-a", lease_seconds=90
        )
        is None
    )
    assert await _unstarted_attempt(postgres_store, job.id) == running.attempt


async def test_r12a_a_solo_job_whose_worker_dies_three_times_is_poisoned(postgres_store, submission, callback_key):
    """R12a: poison, every hold released, one callback, the token cleared (I5)."""
    job = await _enqueue(postgres_store, submission, callback=True)
    await postgres_store.pool.execute("UPDATE jobs SET run_alone = true WHERE id = $1", job.id)
    sender = _Sender()
    sweeper = QueueSweeper(postgres_store.job_repo, callback_sender=sender)

    for crash in range(1, 4):
        [running] = await _claim(postgres_store)
        assert running.run_alone and running.attempt == crash
        await _expire(postgres_store, job.id)
        result = await sweeper.run_once()
        row = await _row(postgres_store, job.id)
        assert row["failures"] == crash
        if crash < 3:
            assert result.reclaimed == 1 and row["status"] == "QUEUED"
            # backoff(failures): 30 s then 60 s, ±20 %
            delay = (row["available_at"] - row["now"]).total_seconds()
            assert 0.8 * 30 * 2 ** (crash - 1) - 1 <= delay <= 1.2 * 30 * 2 ** (crash - 1)
            await _make_due(postgres_store, job.id)
        else:
            assert result.poisoned == (job.id,)
    await sweeper.drain()

    row = await _row(postgres_store, job.id)
    assert (row["status"], row["error_code"], row["run_alone"]) == ("FAILED", "poison", False)
    assert await _fence_holder(postgres_store, job.file_id) is None
    assert await _reservations(postgres_store, job.user_id) == 0
    assert len(sender.calls) == 1
    call = sender.calls[0]
    assert (call["url"], call["status"], call["callback_token"]) == (CALLBACK_URL, "error", "client-secret")
    assert (call["failure"].error_code, call["failure"].retryable) == ("poison", False)
    assert call["metadata"] == {"doc_rev": "7"}
    assert not row["has_token"]
    assert await postgres_store.job_repo.get_queue_callback(job.id) is None


async def test_r12b_r12c_a_shared_crash_sends_every_job_back_solo(postgres_store, submission):
    """R12b and R12c: one bad file reaches poison; the three others lose nothing."""
    jobs = [await _enqueue(postgres_store, submission, index) for index in range(4)]
    running = await _claim(postgres_store, limit=4)
    assert len(running) == 4
    await _expire(postgres_store, *(job.id for job in jobs))
    result = await _sweep(postgres_store)
    assert result.sent_solo == 4
    for job in jobs:
        row = await _row(postgres_store, job.id)
        assert (row["status"], row["failures"], row["run_alone"]) == ("QUEUED", 0, True)

    bad = jobs[0].id
    settled: set[str] = set()
    while True:
        claimed = await _claim(postgres_store, owner="solo-worker", limit=4)
        if not claimed:
            await _make_due(postgres_store, bad)
            claimed = await _claim(postgres_store, owner="solo-worker", limit=4)
            if not claimed:
                break
        [one] = claimed  # each is claimed alone, with a new attempt number
        assert one.run_alone and one.attempt >= 2
        if one.id == bad:
            await _expire(postgres_store, bad)
            await _sweep(postgres_store)
        else:
            assert (
                await postgres_store.job_repo.settle_job(
                    job_id=one.id, attempt=one.attempt, owner="solo-worker", status=DocumentStatus.COMPLETED
                )
                == "settled"
            )
            settled.add(one.id)
    bad_row = await _row(postgres_store, bad)
    assert (bad_row["status"], bad_row["error_code"], bad_row["failures"], bad_row["attempt"]) == (
        "FAILED",
        "poison",
        3,
        4,
    )
    assert settled == {job.id for job in jobs[1:]}
    for job in jobs[1:]:
        row = await _row(postgres_store, job.id)
        assert (row["status"], row["failures"]) == ("COMPLETED", 0)


async def test_r9_heartbeat_and_sweeper_at_the_lease_boundary(postgres_store, submission):
    """R9: either the lease is extended and the job stays, or it is reclaimed and lost (I1)."""
    for round_ in range(10):
        job = await _enqueue(postgres_store, submission, f"r9-{round_}")
        [running] = await _claim(postgres_store)
        await postgres_store.pool.execute(
            "UPDATE jobs SET lease_expires_at = clock_timestamp() + interval '5 milliseconds' WHERE id = $1", job.id
        )
        await asyncio.sleep(0.005 * (round_ % 3))
        heartbeat, _ = await asyncio.gather(
            postgres_store.job_repo.heartbeat_jobs(
                claims=[(job.id, running.attempt)], owner="worker-a", lease_seconds=90
            ),
            _sweep(postgres_store),
        )
        row = await _row(postgres_store, job.id)
        if job.id in heartbeat:
            assert (row["status"], row["lease_owner"]) == ("SERIALIZING", "worker-a")
            assert (
                await postgres_store.job_repo.settle_job(
                    job_id=job.id, attempt=running.attempt, owner="worker-a", status=DocumentStatus.COMPLETED
                )
                == "settled"
            )
        else:
            assert row["status"] in {"QUEUED", "SERIALIZING"}
            if row["status"] == "SERIALIZING":  # the sweep ran before the lease expired
                await _expire(postgres_store, job.id)
                await _sweep(postgres_store)
            assert (await _row(postgres_store, job.id))["status"] == "QUEUED"
            await postgres_store.pool.execute("UPDATE jobs SET status = 'CANCELLED' WHERE id = $1", job.id)


async def test_r10_two_sweepers_one_round(postgres_store):
    """R10: one runs, the other skips."""
    async with postgres_store.pool.acquire() as holder, holder.transaction():
        await holder.execute("SELECT pg_advisory_xact_lock($1)", 0x0B5EE9E7)
        assert not (await _sweep(postgres_store)).lock_acquired
    assert (await _sweep(postgres_store)).lock_acquired


async def test_a_crash_keeps_the_outage_the_job_was_waiting_out(postgres_store, submission):
    """The retry budget counts from the outage's start, however many runs it takes (section 6)."""
    job = await _enqueue(postgres_store, submission)
    [first] = await _claim(postgres_store)
    await _fail(postgres_store, first, VDBUnavailableError("rate limit"))
    before = await _row(postgres_store, job.id)
    await _make_due(postgres_store, job.id)
    await _claim(postgres_store)
    await _expire(postgres_store, job.id)

    await _sweep(postgres_store)

    row = await _row(postgres_store, job.id)
    assert row["first_failed_at"] == before["first_failed_at"]
    assert (row["error_code"], row["error_reason"]) == ("dependency_unavailable", before["error_reason"])


async def test_reclaim_with_a_cancel_requested_ends_cancelled(postgres_store, submission, callback_key):
    """T8 with cancel_requested: T10's end instead."""
    job = await _enqueue(postgres_store, submission, callback=True)
    await _claim(postgres_store)
    await postgres_store.pool.execute("UPDATE jobs SET cancel_requested = true WHERE id = $1", job.id)
    await _expire(postgres_store, job.id)

    result = await _sweep(postgres_store)

    assert result.cancelled == 1
    row = await _row(postgres_store, job.id)
    assert (row["status"], row["error_code"], row["has_token"]) == ("CANCELLED", "cancelled", False)
    assert await _fence_holder(postgres_store, job.file_id) is None


async def test_reclaim_after_its_partition_is_gone_ends_cancelled_deleted(postgres_store, submission):
    job = await _enqueue(postgres_store, submission)
    await _claim(postgres_store)
    await _expire(postgres_store, job.id)
    await postgres_store.pool.execute("DELETE FROM partitions WHERE partition = $1", PARTITION)

    assert (await _sweep(postgres_store)).cancelled == 1
    row = await _row(postgres_store, job.id)
    assert (row["status"], row["error_code"]) == ("CANCELLED", "deleted")
    assert await _reservations(postgres_store, job.user_id) == 0


async def test_the_sweeper_skips_a_lease_whose_file_is_mid_commit(postgres_store, submission):
    job = await _enqueue(postgres_store, submission)
    await _claim(postgres_store)
    await _expire(postgres_store, job.id)
    async with postgres_store.pool.acquire() as committing, committing.transaction():
        await committing.execute(
            "SELECT 1 FROM file_fences WHERE partition_name = $1 AND file_id = $2 FOR SHARE", PARTITION, job.file_id
        )
        result = await asyncio.wait_for(_sweep(postgres_store), timeout=5)
        assert result.sent_solo == 0
    assert (await _sweep(postgres_store)).sent_solo == 1


# --- Give back (T7) ----------------------------------------------------------


async def test_r13_three_shutdowns_charge_nothing(postgres_store, submission):
    """R13."""
    job = await _enqueue(postgres_store, submission)
    for _ in range(3):
        [running] = await _claim(postgres_store)
        assert (
            await postgres_store.job_repo.give_back_job(job_id=job.id, attempt=running.attempt, owner="worker-a")
            == DocumentStatus.QUEUED
        )
    row = await _row(postgres_store, job.id)
    assert (row["status"], row["failures"], row["attempt"], row["lease_owner"]) == ("QUEUED", 0, 3, None)
    assert row["available_at"] <= row["now"]
    assert await _fence_holder(postgres_store, job.file_id) == job.id


async def test_give_back_with_a_cancel_requested_ends_cancelled(postgres_store, submission):
    job = await _enqueue(postgres_store, submission)
    [running] = await _claim(postgres_store)
    await postgres_store.pool.execute("UPDATE jobs SET cancel_requested = true WHERE id = $1", job.id)

    assert (
        await postgres_store.job_repo.give_back_job(job_id=job.id, attempt=running.attempt, owner="worker-a")
        == DocumentStatus.CANCELLED
    )
    assert (await _row(postgres_store, job.id))["status"] == "CANCELLED"


# --- Retries (section 6) -----------------------------------------------------


async def test_r19_a_milvus_rate_limit_waits_uncharged(postgres_store, submission):
    """R19."""
    job = await _enqueue(postgres_store, submission)
    [running] = await _claim(postgres_store)

    assert await _fail(postgres_store, running, VDBUnavailableError("rate limit exceeded[rate=0]")) == "requeued"

    row = await _row(postgres_store, job.id)
    assert (row["status"], row["failures"], row["error_code"]) == ("QUEUED", 0, "dependency_unavailable")
    assert row["first_failed_at"] is not None
    assert row["error_reason"].startswith("VDBUnavailableError: ")  # what admins read
    assert row["error"].startswith("Traceback")
    delay = (row["available_at"] - row["now"]).total_seconds()
    assert 0.8 * 30 - 1 <= delay <= 1.2 * 30
    assert await _fence_holder(postgres_store, job.file_id) == job.id


async def test_r20_an_embedder_503_waits_and_a_400_fails(postgres_store, submission):
    """R20."""
    waiting = await _enqueue(postgres_store, submission, 1)
    failing = await _enqueue(postgres_store, submission, 2)
    claimed = {job.id: job for job in await _claim(postgres_store, limit=2)}

    assert (
        await _fail(postgres_store, claimed[waiting.id], EmbeddingAPIError("restarting", status_code=503)) == "requeued"
    )
    assert await _fail(postgres_store, claimed[failing.id], EmbeddingAPIError("bad input", status_code=400)) == "failed"
    assert (await _row(postgres_store, waiting.id))["status"] == "QUEUED"
    row = await _row(postgres_store, failing.id)
    assert (row["status"], row["error_code"], row["failures"]) == ("FAILED", "unexpected", 1)
    assert await _fence_holder(postgres_store, failing.file_id) is None


async def test_r19a_an_object_store_that_does_not_answer_waits_and_a_missing_upload_fails(postgres_store, submission):
    """R19a (P8): a store that can't be reached answers 503, a dependency; a missing upload is not_found."""
    waiting = await _enqueue(postgres_store, submission, 1)
    failing = await _enqueue(postgres_store, submission, 2)
    claimed = {job.id: job for job in await _claim(postgres_store, limit=2)}

    unreachable = ObjectStoreError("SlowDown: the store is busy", status_code=503)
    assert await _fail(postgres_store, claimed[waiting.id], unreachable) == "requeued"
    missing = ObjectNotFoundError("No object is stored under uploads/file-2.")
    assert await _fail(postgres_store, claimed[failing.id], missing) == "failed"

    row = await _row(postgres_store, waiting.id)
    assert (row["status"], row["error_code"], row["failures"]) == ("QUEUED", "dependency_unavailable", 0)
    assert row["first_failed_at"] is not None
    row = await _row(postgres_store, failing.id)
    assert (row["status"], row["error_code"], row["failures"]) == ("FAILED", "not_found", 1)
    assert await _fence_holder(postgres_store, failing.file_id) is None


async def test_r21_a_dependency_down_past_its_budget_fails_and_calls_back(postgres_store, submission, callback_key):
    """R21: holds released, one callback with dependency_unavailable, retryable (I5)."""
    repository = PgJobRepository(lambda: postgres_store.pool, dependency_retry_budget_seconds=60)
    job = await _enqueue(postgres_store, submission, callback=True)
    [running] = await _claim(postgres_store)
    await postgres_store.pool.execute(
        "UPDATE jobs SET first_failed_at = clock_timestamp() - interval '61 seconds' WHERE id = $1", job.id
    )

    outcome = await repository.fail_job(
        job_id=job.id,
        attempt=running.attempt,
        owner="worker-a",
        error="Traceback ...",
        error_reason="VDBUnavailableError: rate limit exceeded[rate=0]",
        failure=classify_failure(VDBUnavailableError("rate limit exceeded[rate=0]")),
    )
    sender = _Sender()
    assert outcome == "budget_exhausted"
    assert await send_queue_callback(repository, job.id, sender)
    assert not await send_queue_callback(repository, job.id, sender)  # once

    row = await _row(postgres_store, job.id)
    assert (row["status"], row["error_code"], row["failures"]) == ("FAILED", "dependency_unavailable", 0)
    assert await _fence_holder(postgres_store, job.file_id) is None
    assert await _reservations(postgres_store, job.user_id) == 0
    [call] = sender.calls
    assert (call["failure"].error_code, call["failure"].retryable) == ("dependency_unavailable", True)
    assert not row["has_token"]


async def test_r25_ten_dependency_failures_then_success(postgres_store, submission):
    """R25: uncharged, and each delay follows the outage, at most 10 min ±20 %."""
    job = await _enqueue(postgres_store, submission)
    waited = 0.0
    for _ in range(10):
        [running] = await _claim(postgres_store)
        assert await _fail(postgres_store, running, ConnectionRefusedError(111, "refused")) == "requeued"
        row = await _row(postgres_store, job.id)
        delay = (row["available_at"] - row["now"]).total_seconds()
        expected = min(max(30.0, waited), 600.0)
        # The outage also ages between two rows read here: a second of slack on both sides.
        assert 0.8 * expected - 1 <= delay <= 1.2 * expected + 1
        # Let the outage age by this delay, as the wait would.
        waited = (row["now"] - row["first_failed_at"]).total_seconds() + delay
        await postgres_store.pool.execute(
            """
            UPDATE jobs SET first_failed_at = first_failed_at - make_interval(secs => $2),
                            available_at = clock_timestamp() - interval '1 second'
             WHERE id = $1
            """,
            job.id,
            delay,
        )
    [last] = await _claim(postgres_store)
    assert (
        await postgres_store.job_repo.settle_job(
            job_id=job.id, attempt=last.attempt, owner="worker-a", status=DocumentStatus.COMPLETED
        )
        == "settled"
    )
    row = await _row(postgres_store, job.id)
    assert (row["status"], row["failures"], row["attempt"], row["error_code"]) == ("COMPLETED", 0, 11, None)


async def test_r26_retryable_and_dependency_failures_keep_their_own_rules(postgres_store, submission):
    """R26: poisoned when failures reach 3, at the fifth run."""
    job = await _enqueue(postgres_store, submission)
    sequence = [PostgresError("deadlock")] * 1 + [ConnectionResetError("reset")] * 2 + [PostgresError("deadlock")] * 2
    outcomes = []
    for exc in sequence:
        [running] = await _claim(postgres_store)
        outcomes.append(
            await postgres_store.job_repo.fail_job(
                job_id=job.id,
                attempt=running.attempt,
                owner="worker-a",
                error=str(exc),
                error_reason=f"{type(exc).__name__}: {exc}",
                # PostgresError is ``retryable`` in section 6; the classifier
                # holds it back until 3b's adapter audit (P4, ``transient``).
                failure=classify_failure(exc) if not isinstance(exc, PostgresError) else _RETRYABLE,
            )
        )
        await _make_due(postgres_store, job.id)
    assert outcomes == ["requeued", "requeued", "requeued", "requeued", "poisoned"]
    row = await _row(postgres_store, job.id)
    assert (row["status"], row["failures"], row["attempt"], row["error_code"]) == ("FAILED", 3, 5, "poison")


async def test_r27_raw_transport_errors_fail_the_job(postgres_store, submission):
    """R27: an adapter that leaks its driver's error fails the job (unexpected)."""
    jobs = [await _enqueue(postgres_store, submission, index) for index in range(2)]
    claimed = {job.id: job for job in await _claim(postgres_store, limit=2)}

    assert await _fail(postgres_store, claimed[jobs[0].id], httpx.ConnectError("refused")) == "failed"
    assert await _fail(postgres_store, claimed[jobs[1].id], MilvusException(code=1, message="boom")) == "failed"
    for job in jobs:
        assert (await _row(postgres_store, job.id))["error_code"] == "unexpected"


async def test_r28_r29_a_whole_file_timeout_retries_once_alone(postgres_store, submission, callback_key):
    """R28 then R29 (P6)."""
    job = await _enqueue(postgres_store, submission, callback=True)
    [shared] = await _claim(postgres_store)
    assert not shared.run_alone

    assert await _fail(postgres_store, shared, ParseTimeoutError("parse timed out")) == "requeued"
    row = await _row(postgres_store, job.id)
    assert (row["status"], row["failures"], row["run_alone"]) == ("QUEUED", 0, True)
    assert row["available_at"] <= row["now"]

    [solo] = await _claim(postgres_store)
    assert solo.run_alone
    assert await _fail(postgres_store, solo, ParseTimeoutError("parse timed out")) == "failed"
    row = await _row(postgres_store, job.id)
    assert (row["status"], row["failures"], row["error_code"]) == ("FAILED", 1, "parse_timeout")
    callback = await postgres_store.job_repo.get_queue_callback(job.id)
    assert (callback.failure.error_code, callback.failure.retryable) == ("parse_timeout", False)


async def test_r30_a_chunk_timeout_fails_at_once(postgres_store, submission):
    """R30."""
    job = await _enqueue(postgres_store, submission)
    [shared] = await _claim(postgres_store)

    assert await _fail(postgres_store, shared, ChunkTimeoutError("marker child limit")) == "failed"
    row = await _row(postgres_store, job.id)
    assert (row["status"], row["error_code"]) == ("FAILED", "parse_timeout")


async def test_a_completed_retry_clears_the_last_failure(postgres_store, submission):
    job = await _enqueue(postgres_store, submission)
    [first] = await _claim(postgres_store)
    await _fail(postgres_store, first, VDBUnavailableError("rate limit"))
    await _make_due(postgres_store, job.id)
    [second] = await _claim(postgres_store)
    await postgres_store.job_repo.settle_job(
        job_id=job.id, attempt=second.attempt, owner="worker-a", status=DocumentStatus.COMPLETED
    )
    row = await _row(postgres_store, job.id)
    assert (row["error"], row["error_reason"], row["error_code"]) == (None, None, None)


# --- Callbacks and the sweeper's repairs (sections 3 and 5) -------------------


async def test_r22_a_dead_callback_target_does_not_hold_the_next_round(postgres_store, submission, callback_key):
    """R22: the lock is released before the send; the next round starts on time."""
    job = await _enqueue(postgres_store, submission, callback=True)
    await postgres_store.pool.execute("UPDATE jobs SET run_alone = true, failures = 2 WHERE id = $1", job.id)
    await _claim(postgres_store)
    await _expire(postgres_store, job.id)
    blackhole = asyncio.Event()
    sender = _Sender(block=blackhole)
    sweeper = QueueSweeper(postgres_store.job_repo, callback_sender=sender)

    first = await asyncio.wait_for(sweeper.run_once(), timeout=5)
    assert first.poisoned == (job.id,)
    second = await asyncio.wait_for(sweeper.run_once(), timeout=5)
    assert second.lock_acquired
    async with asyncio.timeout(5):  # the send reads the row back first
        while not sender.calls:
            await asyncio.sleep(0.01)
    assert len(sender.calls) == 1
    blackhole.set()
    await sweeper.drain()
    assert not (await _row(postgres_store, job.id))["has_token"]


async def test_r24_a_sender_that_died_before_its_send_loses_its_token_after_an_hour(
    postgres_store, submission, callback_key
):
    """R24: the sweeper clears the token; no callback is sent twice."""
    job = await _enqueue(postgres_store, submission, callback=True)
    [running] = await _claim(postgres_store)
    assert (
        await postgres_store.job_repo.settle_job(
            job_id=job.id, attempt=running.attempt, owner="worker-a", status=DocumentStatus.COMPLETED
        )
        == "settled"
    )
    sender = _Sender()
    sweeper = QueueSweeper(postgres_store.job_repo, callback_sender=sender)
    assert (await sweeper.run_once()).tokens_cleared == 0
    assert (await _row(postgres_store, job.id))["has_token"]

    await postgres_store.pool.execute(
        "UPDATE jobs SET completed_at = clock_timestamp() - interval '61 minutes' WHERE id = $1", job.id
    )
    assert (await sweeper.run_once()).tokens_cleared == 1
    await sweeper.drain()

    assert not (await _row(postgres_store, job.id))["has_token"]
    assert sender.calls == []
    assert await postgres_store.job_repo.get_queue_callback(job.id) is None


async def test_the_success_callback_is_sent_once_by_its_sender(postgres_store, submission, callback_key):
    job = await _enqueue(postgres_store, submission, callback=True)
    [running] = await _claim(postgres_store)
    await postgres_store.job_repo.settle_job(
        job_id=job.id, attempt=running.attempt, owner="worker-a", status=DocumentStatus.COMPLETED
    )
    sender = _Sender()

    assert await send_queue_callback(postgres_store.job_repo, job.id, sender)
    assert not await send_queue_callback(postgres_store.job_repo, job.id, sender)

    [call] = sender.calls
    assert (call["status"], call["failure"], call["callback_token"]) == ("success", None, "client-secret")


async def test_r15_the_sweeper_releases_what_a_terminal_job_still_holds(postgres_store, submission):
    """R15 (I5): a crash in an older version, a manual edit."""
    job = await _enqueue(postgres_store, submission)
    await _claim(postgres_store)
    await postgres_store.pool.execute(
        "INSERT INTO file_content_claims (partition_name, content_sha256, file_id, claim_token) VALUES ($1, $2, $3, $4)",
        PARTITION,
        "b" * 64,
        job.file_id,
        f"job:{job.id}",
    )
    await postgres_store.pool.execute("UPDATE jobs SET status = 'FAILED' WHERE id = $1", job.id)
    assert await _file_count(postgres_store, job.user_id) == 1

    result = await _sweep(postgres_store)

    assert (result.released_slots, result.released_fences, result.released_claims) == (1, 1, 1)
    assert await _reservations(postgres_store, job.user_id) == 0
    assert await _file_count(postgres_store, job.user_id) == 0
    assert await _fence_holder(postgres_store, job.file_id) is None
    assert (await _sweep(postgres_store)).released_slots == 0


async def test_the_sweeper_leaves_a_busy_leftover_for_the_next_round(postgres_store, submission):
    """Its repairs never wait on a file's fence (review of #1540).

    A poison or cancel earlier in the round may hold the user's row through
    its slot release, and an enqueue takes the file's fence before the user's
    row: waiting on the fence here could deadlock with it.
    """
    job = await _enqueue(postgres_store, submission)
    await _claim(postgres_store)
    await postgres_store.pool.execute("UPDATE jobs SET status = 'FAILED' WHERE id = $1", job.id)

    async with postgres_store.pool.acquire() as connection, connection.transaction():
        await connection.execute(
            "SELECT 1 FROM file_fences WHERE partition_name = $1 AND file_id = $2 FOR UPDATE", PARTITION, job.file_id
        )
        result = await asyncio.wait_for(_sweep(postgres_store), timeout=5)
        assert (result.released_slots, result.released_fences) == (0, 0)

    result = await _sweep(postgres_store)
    assert (result.released_slots, result.released_fences) == (1, 1)


async def test_the_sweeper_purges_settled_queue_jobs_past_retention(postgres_store, submission):
    old = await _enqueue(postgres_store, submission, 1)
    recent = await _enqueue(postgres_store, submission, 2)
    await postgres_store.pool.execute(
        """
        INSERT INTO jobs (id, partition, status, completed_at) VALUES ('ray-old', $1, 'COMPLETED', now() - interval '40 days')
        """,
        PARTITION,
    )
    await postgres_store.pool.execute("DELETE FROM file_quota_reservations")
    await postgres_store.pool.execute(
        "UPDATE jobs SET status = 'COMPLETED', completed_at = now() - interval '40 days' WHERE id = $1", old.id
    )
    await postgres_store.pool.execute(
        "UPDATE jobs SET status = 'COMPLETED', completed_at = now() WHERE id = $1", recent.id
    )

    assert (await _sweep(postgres_store)).purged == 1
    remaining = {row["id"] for row in await postgres_store.pool.fetch("SELECT id FROM jobs")}
    assert remaining == {recent.id, "ray-old"}  # the Ray tracker purges its own rows


# --- The claim (T2, I7) ------------------------------------------------------


async def test_r23_a_solo_job_waits_for_a_worker_with_nothing_running(postgres_store, submission):
    """R23."""
    busy = [await _enqueue(postgres_store, submission, f"busy-{index}") for index in range(2)]
    assert len(await _claim(postgres_store, owner="worker-a", limit=2)) == 2
    solo = await _enqueue(postgres_store, submission, "solo")
    behind = await _enqueue(postgres_store, submission, "behind")
    await postgres_store.pool.execute("UPDATE jobs SET run_alone = true WHERE id = $1", solo.id)

    assert await _claim(postgres_store, owner="worker-a", limit=4) == []  # drains first
    [taken] = await _claim(postgres_store, owner="worker-b", limit=4)  # alone
    assert taken.id == solo.id
    assert await _claim(postgres_store, owner="worker-b", limit=4) == []  # runs nothing else with it
    [next_job] = await _claim(postgres_store, owner="worker-a", limit=4)
    assert next_job.id == behind.id
    assert {job.id for job in busy} | {behind.id} == {
        row["id"] for row in await postgres_store.pool.fetch("SELECT id FROM jobs WHERE lease_owner = 'worker-a'")
    }


async def test_a_solo_job_behind_others_does_not_stop_a_busy_worker(postgres_store, submission):
    await _enqueue(postgres_store, submission, "running")
    assert len(await _claim(postgres_store, owner="worker-a")) == 1
    ahead = await _enqueue(postgres_store, submission, "ahead", priority=1)
    solo = await _enqueue(postgres_store, submission, "solo")
    await postgres_store.pool.execute("UPDATE jobs SET run_alone = true WHERE id = $1", solo.id)

    claimed = await _claim(postgres_store, owner="worker-a", limit=4)

    assert [job.id for job in claimed] == [ahead.id]


async def _partition_job(store, submission, partition: str, index: int, **update) -> IndexationJob:
    return await _enqueue(store, submission, f"{partition}-{index}", partition=partition, **update)


async def _partitions(store, *names: str) -> None:
    for name in names:
        await store.partition_repo.create_partition(name)


async def test_r17_a_partition_with_nothing_running_goes_first(postgres_store, submission):
    """R17, and R17f: both partitions' jobs come from one uploader, who plays no part."""
    await _partitions(postgres_store, "pa", "pb")
    for index in range(5):
        await _partition_job(postgres_store, submission, "pa", index)
    assert (await _claim(postgres_store, owner="other"))[0].partition == "pa"
    await _partition_job(postgres_store, submission, "pb", 0)

    [claimed] = await _claim(postgres_store)
    assert claimed.partition == "pb"


async def test_replaces_waiting_for_their_fence_do_not_hide_a_partitions_claimable_job(postgres_store, submission):
    """I7 orders claimable jobs (review of #1540).

    Partition A has nothing running on cpu; its first four queued cpu jobs are
    replaces waiting behind gpu runs of their files, its fifth is claimable.
    Partition B has one cpu job running. Counted in A's window and rank, the
    waiting replaces would push A's claimable job out of every read, and B
    would get every claim until they ended.
    """
    await _partitions(postgres_store, "blk-a", "blk-b")
    for index in range(3):
        await _partition_job(postgres_store, submission, "blk-b", index)
    assert (await _claim(postgres_store, owner="other"))[0].partition == "blk-b"

    for index in range(4):
        await _partition_job(postgres_store, submission, "blk-a", index, lane="gpu-marker")
    assert len(await _claim(postgres_store, owner="gpu", limit=4, lanes=("gpu-marker",))) == 4
    for index in range(4):
        waiting = submission.model_copy(
            update={
                "id": f"blk-a-replace-{index}",
                "partition": "blk-a",
                "file_id": f"file-blk-a-{index}",
                "object_key": f"uploads/blk-a-replace-{index}",
            }
        )
        await postgres_store.job_repo.enqueue(waiting, default_quota=50, replace=True)
    free = await _partition_job(postgres_store, submission, "blk-a", "free")

    [claimed] = await _claim(postgres_store)

    assert claimed.id == free.id


async def test_a_replace_holding_its_own_fence_is_claimed(postgres_store, submission):
    """The claim's filter keeps a replace whose fence it holds itself, and one the claim gives a fence."""
    own = submission.model_copy(update={"id": "own-fence", "object_key": "uploads/o"})
    await postgres_store.job_repo.enqueue(own, default_quota=50, replace=True)
    assert await _fence_holder(postgres_store, own.file_id) == "own-fence"
    [claimed] = await _claim(postgres_store)
    assert claimed.id == "own-fence"

    # One that waited behind a running job gets a fence from the claim once that job ends.
    first = await _enqueue(postgres_store, submission, 2)
    [running] = await _claim(postgres_store)
    waiting = submission.model_copy(update={"id": "waited", "file_id": first.file_id, "object_key": "uploads/w"})
    await postgres_store.job_repo.enqueue(waiting, default_quota=50, replace=True)
    assert await _claim(postgres_store) == []
    assert await _commit(postgres_store, running)
    assert (
        await postgres_store.job_repo.settle_job(
            job_id=first.id, attempt=running.attempt, owner="worker-a", status=DocumentStatus.COMPLETED
        )
        == "settled"
    )
    [claimed] = await _claim(postgres_store)
    assert claimed.id == "waited"


async def test_a_replace_behind_an_expired_fence_of_a_gone_holder_is_claimed(postgres_store, submission):
    """The claim's filter keeps a replace the claim can take over a fence for: expired, its holder gone."""
    replace = submission.model_copy(update={"id": "behind-expired", "object_key": "uploads/e"})
    await postgres_store.job_repo.enqueue(replace, default_quota=50, replace=True)
    await postgres_store.pool.execute(
        """
        UPDATE file_fences SET holder_id = 'a-gone-task', expires_at = clock_timestamp() - interval '1 minute'
         WHERE partition_name = $1 AND file_id = $2
        """,
        PARTITION,
        replace.file_id,
    )

    [claimed] = await _claim(postgres_store)
    assert claimed.id == "behind-expired"
    assert await _fence_holder(postgres_store, replace.file_id) == "behind-expired"


async def test_replaces_behind_a_dead_workers_expired_fences_do_not_hide_a_partitions_claimable_job(
    postgres_store, submission
):
    """Between a lease expiring and the sweeper's reclaim (review of #1540).

    The gpu worker running four of partition A's files died: its leases and
    fences have expired, but its jobs are still SERIALIZING until the sweeper
    reclaims them. The replaces waiting behind them can't be claimed yet, so
    the claim's filter leaves them out on the holder job, not on the fence's
    expiry, and A's free job is still claimed first.
    """
    await _partitions(postgres_store, "dead-a", "dead-b")
    for index in range(3):
        await _partition_job(postgres_store, submission, "dead-b", index)
    assert (await _claim(postgres_store, owner="other"))[0].partition == "dead-b"

    for index in range(4):
        await _partition_job(postgres_store, submission, "dead-a", index, lane="gpu-marker")
    dead = await _claim(postgres_store, owner="dead-gpu", limit=4, lanes=("gpu-marker",))
    assert len(dead) == 4
    for index in range(4):
        waiting = submission.model_copy(
            update={
                "id": f"dead-a-replace-{index}",
                "partition": "dead-a",
                "file_id": f"file-dead-a-{index}",
                "object_key": f"uploads/dead-a-replace-{index}",
            }
        )
        await postgres_store.job_repo.enqueue(waiting, default_quota=50, replace=True)
    await postgres_store.pool.execute(
        "UPDATE jobs SET lease_expires_at = clock_timestamp() - interval '1 minute' WHERE id = ANY($1::text[])",
        [job.id for job in dead],
    )
    await postgres_store.pool.execute(
        "UPDATE file_fences SET expires_at = clock_timestamp() - interval '1 minute' WHERE holder_id = ANY($1::text[])",
        [job.id for job in dead],
    )
    free = await _partition_job(postgres_store, submission, "dead-a", "free")

    [claimed] = await _claim(postgres_store)

    assert claimed.id == free.id


async def test_a_partition_being_deleted_is_read_once_per_claim(postgres_store, submission, monkeypatch):
    """The claim skips a partition a delete holds, and its refills don't read its jobs again (review of #1540)."""
    import asyncpg

    await _partitions(postgres_store, "being-deleted")
    for index in range(40):
        await _partition_job(postgres_store, submission, "being-deleted", index)
    reads = 0
    fetch = asyncpg.connection.Connection.fetch

    async def counting_fetch(self, query, *args, **kwargs):
        nonlocal reads
        reads += "WITH RECURSIVE requested_lanes" in query
        return await fetch(self, query, *args, **kwargs)

    monkeypatch.setattr(asyncpg.connection.Connection, "fetch", counting_fetch)
    async with postgres_store.pool.acquire() as connection, connection.transaction():
        await connection.execute("SELECT 1 FROM partitions WHERE partition = 'being-deleted' FOR UPDATE")
        assert await asyncio.wait_for(_claim(postgres_store, limit=4), timeout=5) == []

    assert reads <= 2


async def test_r17a_a_newcomer_is_served_at_the_third_settle(postgres_store, submission):
    """R17a: two slots, A and B busy with 50 each; C queues 1."""
    await _partitions(postgres_store, "pa", "pb", "pc")
    for index in range(8):
        await _partition_job(postgres_store, submission, "pa", index)
        await _partition_job(postgres_store, submission, "pb", index)
    running = await _claim(postgres_store, limit=2)
    assert {job.partition for job in running} == {"pa", "pb"}
    await _partition_job(postgres_store, submission, "pc", 0)

    order = []
    for _ in range(3):
        finished = running.pop(0)
        await postgres_store.job_repo.settle_job(
            job_id=finished.id, attempt=finished.attempt, owner="worker-a", status=DocumentStatus.COMPLETED
        )
        [claimed] = await _claim(postgres_store)
        order.append(claimed.partition)
        running.append(claimed)
    assert order[2] == "pc" and sorted(order[:2]) == ["pa", "pb"]


async def test_r17b_a_stream_of_newcomers_does_not_starve_a_batch(postgres_store, submission):
    """R17b: two slots; A has a batch; a new one-file partition queues before every settle.

    A is still served: when A's own job settles, A has no job running and goes
    before every newcomer that queued after A's last claim. Arrivals here match
    the lane's whole capacity, so newcomers pile up and those queued before A's
    last claim go first: A's gaps grow (I7's turn rule; plain round robin does
    the same under this load), which is why this checks for no starvation over
    the window rather than an exact one in two.
    """
    await _partitions(postgres_store, "pa", "seed")
    for index in range(12):
        await _partition_job(postgres_store, submission, "pa", index)
    await _partition_job(postgres_store, submission, "seed", 0)
    running = await _claim(postgres_store, limit=2)
    assert sorted(job.partition for job in running) == ["pa", "seed"]

    order = []
    for round_ in range(12):
        name = f"new-{round_}"
        await _partitions(postgres_store, name)
        await _partition_job(postgres_store, submission, name, 0)
        finished = running.pop(0)  # the oldest running job settles
        assert (
            await postgres_store.job_repo.settle_job(
                job_id=finished.id, attempt=finished.attempt, owner="worker-a", status=DocumentStatus.COMPLETED
            )
            == "settled"
        )
        [claimed] = await _claim(postgres_store)
        order.append("pa" if claimed.partition == "pa" else "new")
        running.append(claimed)

    claims = [index for index, name in enumerate(order) if name == "pa"]
    assert len(claims) >= 4, order  # served throughout, not once then starved
    assert claims[0] == 0 and claims[-1] >= len(order) - 4, order


async def test_r17c_running_jobs_count_per_lane(postgres_store, submission):
    """R17c: A busy on gpu-marker still ties with B on cpu; the turn decides."""
    await _partitions(postgres_store, "pa", "pb")
    await _partition_job(postgres_store, submission, "pa", 0)
    await _partition_job(postgres_store, submission, "pb", 0)
    assert len(await _claim(postgres_store, owner="other", limit=2)) == 2
    for index in range(3):
        await _partition_job(postgres_store, submission, "pa", 10 + index, lane="gpu-marker")
    assert len(await _claim(postgres_store, owner="gpu", limit=3, lanes=("gpu-marker",))) == 3
    await postgres_store.pool.execute(
        "UPDATE jobs SET claimed_at = claimed_at - interval '1 minute' WHERE partition = 'pa' AND lane = 'cpu'"
    )
    await _partition_job(postgres_store, submission, "pb", 1)
    await _partition_job(postgres_store, submission, "pa", 1)

    [claimed] = await _claim(postgres_store)
    assert claimed.partition == "pa"  # A's cpu turn is older; its gpu jobs don't count


async def test_r17d_one_claim_of_four_spreads_across_partitions(postgres_store, submission):
    """R17d."""
    names = ("pa", "pb", "pc", "pd")
    await _partitions(postgres_store, *names)
    for index in range(4):
        for name in names:
            await _partition_job(postgres_store, submission, name, index)

    claimed = await _claim(postgres_store, limit=4)
    assert sorted(job.partition for job in claimed) == sorted(names)


async def test_r17e_a_claim_of_three_prefers_a_partition_it_has_not_picked(postgres_store, submission):
    """R17e: A and B idle, A's turn older; C has one running, its turn between theirs."""
    await _partitions(postgres_store, "pa", "pb", "pc")
    for name in ("pa", "pb", "pc"):
        for index in range(5):
            await _partition_job(postgres_store, submission, name, index)
    await postgres_store.pool.execute(
        """
        INSERT INTO jobs (id, partition, file_id, status, lane, claimed_at, lease_owner, lease_expires_at)
        VALUES ('done-pa', 'pa', 'done-pa', 'COMPLETED', 'cpu', now() - interval '3 minutes', NULL, NULL),
               ('done-pb', 'pb', 'done-pb', 'COMPLETED', 'cpu', now() - interval '1 minute', NULL, NULL),
               ('run-pc', 'pc', 'run-pc', 'SERIALIZING', 'cpu', now() - interval '2 minutes',
                'other', now() + interval '1 hour')
        """
    )

    claimed = await _claim(postgres_store, limit=3)
    assert [job.partition for job in claimed] == ["pa", "pb", "pc"]


# --- A committed job always completes (I8, P10) ------------------------------


async def test_r32_a_committed_job_survives_every_kind_of_failure(postgres_store, submission, callback_key):
    """R32: never FAILED, failures 0, then COMPLETED with one success callback (I8)."""
    job = await _enqueue(postgres_store, submission, callback=True, max_attempts=1)
    [first] = await _claim(postgres_store)
    assert await _commit(postgres_store, first)

    failures = [
        VDBUnavailableError("rate limit"),
        PostgresError("deadlock"),
        ParseTimeoutError("parse timed out"),
        ChunkTimeoutError("marker child limit"),
        RuntimeError("a post-commit step broke"),
    ]
    running = first
    for exc in failures:
        failure = _RETRYABLE if isinstance(exc, PostgresError) else classify_failure(exc)
        outcome = await postgres_store.job_repo.fail_job(
            job_id=job.id,
            attempt=running.attempt,
            owner="worker-a",
            error=str(exc),
            error_reason=f"{type(exc).__name__}: {exc}",
            failure=failure,
        )
        assert outcome == "requeued"
        row = await _row(postgres_store, job.id)
        assert (row["status"], row["failures"]) == ("QUEUED", 0)
        await _make_due(postgres_store, job.id)
        [running] = await _claim(postgres_store)
    # Its worker dies, alone: still uncharged, never poisoned.
    await postgres_store.pool.execute("UPDATE jobs SET run_alone = true WHERE id = $1", job.id)
    await _expire(postgres_store, job.id)
    assert (await _sweep(postgres_store)).committed == 1
    row = await _row(postgres_store, job.id)
    assert (row["status"], row["failures"]) == ("QUEUED", 0)

    await _make_due(postgres_store, job.id)
    [last] = await _claim(postgres_store)
    assert await postgres_store.document_repo.get_indexed_by_job(job.file_id, PARTITION) == job.id
    assert (
        await postgres_store.job_repo.settle_job(
            job_id=job.id, attempt=last.attempt, owner="worker-a", status=DocumentStatus.COMPLETED
        )
        == "settled"
    )
    sender = _Sender()
    assert await send_queue_callback(postgres_store.job_repo, job.id, sender)
    assert [call["status"] for call in sender.calls] == ["success"]
    row = await _row(postgres_store, job.id)
    assert (row["status"], row["failures"], row["error_code"]) == ("COMPLETED", 0, None)


async def test_r33_a_post_commit_step_that_always_fails_never_fails_the_job(postgres_store, submission):
    """R33: retried with the dependency delay and no budget (I8)."""
    repository = PgJobRepository(lambda: postgres_store.pool, dependency_retry_budget_seconds=1)
    job = await _enqueue(postgres_store, submission, max_attempts=1)
    [running] = await _claim(postgres_store)
    assert await _commit(postgres_store, running)
    for _ in range(5):
        await postgres_store.pool.execute(
            "UPDATE jobs SET first_failed_at = clock_timestamp() - interval '1 day' WHERE id = $1 AND first_failed_at IS NOT NULL",
            job.id,
        )
        outcome = await repository.fail_job(
            job_id=job.id,
            attempt=running.attempt,
            owner="worker-a",
            error="Traceback ...",
            error_reason="RuntimeError: topic tags",
            failure=classify_failure(RuntimeError("topic tags")),
        )
        assert outcome == "requeued"
        row = await _row(postgres_store, job.id)
        assert (row["status"], row["failures"]) == ("QUEUED", 0)
        assert (row["available_at"] - row["now"]).total_seconds() >= 0.8 * 30 - 1
        await _make_due(postgres_store, job.id)
        [running] = await _claim(postgres_store)


async def test_a_committed_job_is_not_cancelled(postgres_store, submission):
    """I8 and I6: a cancel after the commit, seen by the worker or the sweeper, is a no-op.

    The job goes back to the queue through each path a committed job takes
    (a failure, a give-back, an expired lease), and each time the next claim
    takes it again: a cancel_requested left set would keep it QUEUED for good.
    """
    job = await _enqueue(postgres_store, submission)
    [running] = await _claim(postgres_store)
    assert await _commit(postgres_store, running)

    async def cancel_after_the_commit():
        await postgres_store.pool.execute("UPDATE jobs SET cancel_requested = true WHERE id = $1", job.id)

    await cancel_after_the_commit()
    assert (
        await postgres_store.job_repo.settle_job(
            job_id=job.id, attempt=running.attempt, owner="worker-a", status=DocumentStatus.CANCELLED
        )
        == "committed"
    )
    assert await _fail(postgres_store, running, FileFenceLostError(job.file_id, PARTITION)) == "requeued"
    assert not (await _row(postgres_store, job.id))["cancel_requested"]
    await _make_due(postgres_store, job.id)
    [again] = await _claim(postgres_store)
    assert again.id == job.id

    await cancel_after_the_commit()
    assert (
        await postgres_store.job_repo.give_back_job(job_id=job.id, attempt=again.attempt, owner="worker-a")
        == DocumentStatus.QUEUED
    )
    row = await _row(postgres_store, job.id)
    assert (row["status"], row["cancel_requested"]) == ("QUEUED", False)
    [again] = await _claim(postgres_store)
    assert again.id == job.id

    await cancel_after_the_commit()
    await _expire(postgres_store, job.id)
    assert (await _sweep(postgres_store)).committed == 1
    row = await _row(postgres_store, job.id)
    assert (row["status"], row["cancel_requested"]) == ("QUEUED", False)
    await _make_due(postgres_store, job.id)
    [again] = await _claim(postgres_store)
    assert again.id == job.id
    assert (
        await postgres_store.job_repo.settle_job(
            job_id=job.id, attempt=again.attempt, owner="worker-a", status=DocumentStatus.COMPLETED
        )
        == "settled"
    )
    assert (await _row(postgres_store, job.id))["status"] == "COMPLETED"


async def _delete_takes_the_file(store, job: IndexationJob) -> None:
    """What a file delete does to a running job (T12): flag it and take its fence over."""
    async with store.pool.acquire() as connection, connection.transaction():
        await connection.execute("UPDATE jobs SET cancel_requested = true WHERE id = $1", job.id)
        await connection.execute(
            """
            UPDATE file_fences SET holder_kind = 'delete', holder_id = 'file-delete'
             WHERE partition_name = $1 AND file_id = $2
            """,
            job.partition,
            job.file_id,
        )


@pytest.mark.parametrize("path", ["fail", "give_back", "sweep", "settle"])
async def test_a_committed_job_whose_file_is_being_deleted_ends_cancelled(postgres_store, submission, path):
    """D20: a delete after the commit wins over I8.

    Put back in the queue with the delete's cancel dropped, the job would be
    claimed once the delete removed the catalog row, miss its commit, and
    index the deleted file again. Each path that would put it back ends it
    CANCELLED with ``deleted`` instead, records its vector removal, and leaves
    the delete's fence alone.
    """
    job = await _enqueue(postgres_store, submission)
    [running] = await _claim(postgres_store)
    assert await _commit(postgres_store, running)
    await _delete_takes_the_file(postgres_store, running)

    if path == "fail":
        assert await _fail(postgres_store, running, ConnectionResetError("post-commit step")) == "cancelled"
    elif path == "give_back":
        assert (
            await postgres_store.job_repo.give_back_job(job_id=job.id, attempt=running.attempt, owner="worker-a")
            == DocumentStatus.CANCELLED
        )
    elif path == "sweep":
        await _expire(postgres_store, job.id)
        result = await _sweep(postgres_store)
        assert (result.cancelled, result.committed) == (1, 0)
    else:
        assert (
            await postgres_store.job_repo.settle_job(
                job_id=job.id, attempt=running.attempt, owner="worker-a", status=DocumentStatus.CANCELLED
            )
            == "settled"
        )

    row = await _row(postgres_store, job.id)
    assert (row["status"], row["error_code"]) == ("CANCELLED", "deleted")
    assert await postgres_store.pool.fetchval("SELECT vector_removal_pending FROM jobs WHERE id = $1", job.id)
    assert await _fence_holder(postgres_store, job.file_id) == "file-delete"
    assert await _claim(postgres_store) == []


async def test_a_cancel_of_a_committed_job_tells_the_worker_it_still_owns_it(postgres_store, submission):
    """A committed job's cancel is a no-op (I6): ``committed``, not ``stale``, and only for the live token."""
    job = await _enqueue(postgres_store, submission)
    [running] = await _claim(postgres_store)
    assert await _commit(postgres_store, running)
    await postgres_store.pool.execute("UPDATE jobs SET cancel_requested = true WHERE id = $1", job.id)

    settle = postgres_store.job_repo.settle_job
    assert await settle(job_id=job.id, attempt=running.attempt, owner="worker-b", status=DocumentStatus.CANCELLED) == (
        "stale"
    )
    assert await settle(job_id=job.id, attempt=running.attempt, owner="worker-a", status=DocumentStatus.CANCELLED) == (
        "committed"
    )
    assert (await _row(postgres_store, job.id))["status"] == "SERIALIZING"
    assert await settle(job_id=job.id, attempt=running.attempt, owner="worker-a", status=DocumentStatus.COMPLETED) == (
        "settled"
    )


# --- Solo runs, explicitly (section 1) ---------------------------------------


async def test_r12f_an_idle_claim_of_one_job_is_not_solo(postgres_store, submission):
    """R12f: run_alone stays false; the worker claims again; neither crash is charged."""
    first = await _enqueue(postgres_store, submission, 1)
    second = await _enqueue(postgres_store, submission, 2)
    [one] = await _claim(postgres_store, limit=1)
    assert not one.run_alone
    [two] = await _claim(postgres_store, limit=1)
    assert {one.id, two.id} == {first.id, second.id} and not two.run_alone

    await _expire(postgres_store, first.id, second.id)
    result = await _sweep(postgres_store)

    assert (result.reclaimed, result.sent_solo) == (0, 2)
    for job in (first, second):
        assert (await _row(postgres_store, job.id))["failures"] == 0


async def test_r23a_a_worker_running_a_solo_job_claims_nothing(postgres_store, submission):
    """R23a."""
    solo = await _enqueue(postgres_store, submission, "solo")
    await postgres_store.pool.execute("UPDATE jobs SET run_alone = true WHERE id = $1", solo.id)
    [taken] = await _claim(postgres_store, limit=4)
    assert taken.id == solo.id
    for index in range(3):
        await _enqueue(postgres_store, submission, f"queued-{index}")

    assert await _claim(postgres_store, limit=4) == []
    assert len(await _claim(postgres_store, owner="worker-b", limit=4)) == 3


# --- The sweeper removes the chunks of a job it ends (section 4) --------------


class _VectorStore:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.removed: list[dict] = []

    async def collection_exists(self, name: str) -> bool:
        if self.fail:
            raise ConnectionResetError("milvus went away")
        return True

    async def delete_by_filter(self, filters: dict) -> int:
        if self.fail:
            raise ConnectionResetError("milvus went away")
        self.removed.append(filters)
        return 1


async def _pending_removal(store, job_id: str) -> bool:
    return await store.pool.fetchval("SELECT vector_removal_pending FROM jobs WHERE id = $1", job_id)


async def test_r12g_a_job_the_sweeper_ends_has_its_chunks_removed_next_round(postgres_store, submission):
    """R12g (I3, I5): poison and cancel record the removal; a dead sweeper leaves the record."""
    poisoned = await _enqueue(postgres_store, submission, "poisoned")
    cancelled = await _enqueue(postgres_store, submission, "cancelled")
    await postgres_store.pool.execute("UPDATE jobs SET run_alone = true, failures = 2 WHERE id = $1", poisoned.id)
    [solo] = await _claim(postgres_store, owner="solo-worker")
    [other] = await _claim(postgres_store, owner="other-worker")
    assert {solo.id, other.id} == {poisoned.id, cancelled.id}
    await postgres_store.pool.execute("UPDATE jobs SET cancel_requested = true WHERE id = $1", cancelled.id)
    await _expire(postgres_store, poisoned.id, cancelled.id)

    # The round settles both, then its process dies before any removal.
    result = await _sweep(postgres_store)
    assert result.poisoned == (poisoned.id,) and result.cancelled == 1
    assert await _pending_removal(postgres_store, poisoned.id)
    assert await _pending_removal(postgres_store, cancelled.id)

    down = _VectorStore(fail=True)
    assert await QueueSweeper(postgres_store.job_repo, vector_store=down).remove_pending_vectors() == 0
    assert await _pending_removal(postgres_store, poisoned.id)

    store = _VectorStore()
    sweeper = QueueSweeper(postgres_store.job_repo, vector_store=store, callback_sender=_Sender())
    await sweeper.run_once()
    await sweeper.drain()
    assert sorted(found["_openrag_indexing_task_id"] for found in store.removed) == sorted([poisoned.id, cancelled.id])
    for found in store.removed:
        assert found["partition"] == PARTITION and "_openrag_indexing_attempt" not in found
    assert not await _pending_removal(postgres_store, poisoned.id)
    assert not await _pending_removal(postgres_store, cancelled.id)


async def test_a_job_with_chunks_to_remove_outlives_retention(postgres_store, submission):
    """R12g: the purges keep a job whose removal is recorded, so a long Milvus outage loses no chunk."""
    job = await _enqueue(postgres_store, submission, "pending-removal")
    await postgres_store.pool.execute("DELETE FROM file_quota_reservations")
    await postgres_store.pool.execute(
        """
        UPDATE jobs SET status = 'FAILED', vector_removal_pending = true, completed_at = now() - interval '40 days'
         WHERE id = $1
        """,
        job.id,
    )

    assert (await _sweep(postgres_store)).purged == 0
    assert await postgres_store.job_repo.purge_terminal_jobs(older_than=datetime.now(UTC)) == 0
    assert await _pending_removal(postgres_store, job.id)

    assert await postgres_store.job_repo.complete_vector_removal(job.id)
    assert (await _sweep(postgres_store)).purged == 1
    assert await postgres_store.pool.fetchval("SELECT count(*) FROM jobs WHERE id = $1", job.id) == 0


async def test_only_a_job_that_ran_and_did_not_complete_records_a_removal(postgres_store, submission):
    failed = await _enqueue(postgres_store, submission, "failed")
    completed = await _enqueue(postgres_store, submission, "completed")
    claimed = {job.id: job for job in await _claim(postgres_store, limit=2)}

    assert await _fail(postgres_store, claimed[failed.id], ValueError("bad file")) == "failed"
    assert (
        await postgres_store.job_repo.settle_job(
            job_id=completed.id,
            attempt=claimed[completed.id].attempt,
            owner="worker-a",
            status=DocumentStatus.COMPLETED,
        )
        == "settled"
    )

    assert await _pending_removal(postgres_store, failed.id)
    assert not await _pending_removal(postgres_store, completed.id)


async def test_r15_a_leftover_slot_is_handed_to_the_waiting_replacement(postgres_store, submission):
    """R15 (P9): the sweeper hands a first upload's slot on, not back."""
    first = await _enqueue(postgres_store, submission)
    await _claim(postgres_store)
    replace = submission.model_copy(update={"id": "replace", "file_id": first.file_id, "object_key": "uploads/r"})
    await postgres_store.job_repo.enqueue(replace, default_quota=50, replace=True)
    assert await _reservations(postgres_store, first.user_id) == 1  # shared with the running upload
    await postgres_store.pool.execute("UPDATE jobs SET status = 'FAILED' WHERE id = $1", first.id)

    await _sweep(postgres_store)

    holders = [row["id"] for row in await postgres_store.pool.fetch("SELECT id FROM file_quota_reservations")]
    assert holders == ["replace"]
    assert await _file_count(postgres_store, first.user_id) == 1


async def test_concurrent_settles_in_one_partition_all_succeed(postgres_store, submission):
    """A batch in one partition settles at once: no live attempt is refused (review of #1540)."""
    jobs = [await _enqueue(postgres_store, submission, f"batch-{index}") for index in range(16)]
    claimed = await _claim(postgres_store, limit=16)
    assert len(claimed) == len(jobs)

    results = await asyncio.gather(
        *(
            postgres_store.job_repo.settle_job(
                job_id=job.id, attempt=job.attempt, owner="worker-a", status=DocumentStatus.COMPLETED
            )
            for job in claimed
        )
    )

    assert results == ["settled"] * len(claimed)


async def test_the_sweeper_reclaims_while_another_file_of_the_partition_is_busy(postgres_store, submission):
    """Point 5 of the review: a partition in use (KEY SHARE) does not hold a dead worker's job."""
    dead = await _enqueue(postgres_store, submission, "dead")
    await _claim(postgres_store)
    await _expire(postgres_store, dead.id)
    async with postgres_store.pool.acquire() as busy, busy.transaction():
        await busy.execute("SELECT 1 FROM partitions WHERE partition = $1 FOR KEY SHARE", PARTITION)
        result = await asyncio.wait_for(_sweep(postgres_store), timeout=5)
    assert result.sent_solo == 1


@pytest.mark.parametrize("replace", [False, True])
async def test_r8_reclaim_preserves_degraded_stages_from_the_catalog_commit(postgres_store, submission, replace):
    job = await _enqueue(postgres_store, submission)
    [first] = await _claim(postgres_store)
    repo = postgres_store.document_repo
    token = {"fence_holder_id": job.id, "queue_attempt": first.attempt, "queue_owner": first.lease_owner}
    metadata = {"degraded_stages": ["captioning"]}
    if replace:
        await postgres_store.pool.execute(
            "INSERT INTO files (file_id, partition_name, file_metadata) VALUES ($1, $2, '{}'::json)",
            job.file_id,
            PARTITION,
        )
        assert await repo.update_file_in_partition(job.file_id, PARTITION, file_metadata=metadata, **token)
    else:
        assert await repo.add_file_to_partition(
            job.file_id, PARTITION, file_metadata=metadata, user_id=job.user_id, quota_reservation_id=job.id, **token
        )
    await _expire(postgres_store, job.id)
    await _sweep(postgres_store)
    [second] = await _claim(postgres_store, owner="worker-b")
    assert second.degraded_stages == ["captioning"]
    assert (
        await postgres_store.job_repo.settle_job(
            job_id=job.id,
            attempt=second.attempt,
            owner="worker-b",
            status=DocumentStatus.COMPLETED,
            degraded_stages=second.degraded_stages,
        )
        == "settled"
    )
    assert await postgres_store.pool.fetchval("SELECT degraded_stages FROM jobs WHERE id=$1", job.id) == ["captioning"]


async def test_queue_lane_stats_count_every_queued_job_and_age_only_the_claimable_ones(postgres_store, submission):
    """The depth counts every queued job; the age only one a worker could claim now (the gauges).

    Not one in its retry delay, a cancelled one, or a replace behind another job's fence (review on #1680):
    KEDA would scale the lane out for a job none of the new workers can take.
    """
    repo = postgres_store.job_repo
    assert await repo.queue_lane_stats() == {}

    # A replace queued while its file's first upload is still indexing: the claim skips it.
    first = await _enqueue(postgres_store, submission, 5)
    [holder] = await _claim(postgres_store)
    assert holder.id == first.id
    behind = submission.model_copy(update={"id": "behind-a-fence", "file_id": first.file_id, "object_key": "uploads/b"})
    await repo.enqueue(behind, default_quota=50, replace=True)
    await postgres_store.pool.execute(
        "UPDATE jobs SET available_at = clock_timestamp() - interval '1000 seconds' WHERE id = $1", behind.id
    )
    assert await _claim(postgres_store) == []

    waiting, delayed, cancelled, running = [await _enqueue(postgres_store, submission, i) for i in range(1, 5)]
    await postgres_store.pool.execute(
        "UPDATE jobs SET available_at = clock_timestamp() - interval '100 seconds' WHERE id = $1", waiting.id
    )
    await postgres_store.pool.execute(
        "UPDATE jobs SET available_at = clock_timestamp() + interval '1 hour' WHERE id = $1", delayed.id
    )
    await postgres_store.pool.execute(
        "UPDATE jobs SET available_at = clock_timestamp() - interval '500 seconds', cancel_requested = true "
        "WHERE id = $1",
        cancelled.id,
    )
    await postgres_store.pool.execute(
        "UPDATE jobs SET status = 'SERIALIZING', lease_owner = 'w' WHERE id = $1", running.id
    )

    stats = await repo.queue_lane_stats()

    assert set(stats) == {"cpu"}
    assert stats["cpu"].queued == 4
    assert 99 <= stats["cpu"].oldest_waiting_seconds < 130


async def test_queue_lane_stats_count_a_job_of_a_deleted_partition_but_do_not_age_it(postgres_store, submission):
    """CodeRabbit on #1680: the claim skips a job whose partition was deleted or recreated, until the sweeper
    cancels it; the age must not report it as a job waiting for a worker. The depth still counts it."""
    repo = postgres_store.job_repo
    orphan, waiting = [await _enqueue(postgres_store, submission, i) for i in (1, 2)]
    # Its partition deleted and created again under the same name: the job keeps the old partition's id.
    await postgres_store.pool.execute(
        "UPDATE jobs SET partition_id = -1, available_at = clock_timestamp() - interval '2000 seconds' WHERE id = $1",
        orphan.id,
    )
    await postgres_store.pool.execute(
        "UPDATE jobs SET available_at = clock_timestamp() - interval '100 seconds' WHERE id = $1", waiting.id
    )

    stats = await repo.queue_lane_stats()

    assert stats["cpu"].queued == 2
    assert 99 <= stats["cpu"].oldest_waiting_seconds < 130
    # The claim agrees: it takes the waiting job and leaves the orphan.
    assert [job.id for job in await _claim(postgres_store, limit=2)] == [waiting.id]


async def test_queue_lane_stats_have_no_age_when_nothing_is_claimable(postgres_store, submission):
    repo = postgres_store.job_repo
    delayed = await _enqueue(postgres_store, submission)
    await postgres_store.pool.execute(
        "UPDATE jobs SET available_at = clock_timestamp() + interval '1 hour' WHERE id = $1", delayed.id
    )

    stats = await repo.queue_lane_stats()

    assert (stats["cpu"].queued, stats["cpu"].oldest_waiting_seconds) == (1, None)


async def _attached_workspace(store, job: IndexationJob, attempt: IndexationJob) -> None:
    from core.models.workspace import Workspace

    await store.workspace_repo.create_workspace(Workspace(workspace_id="ws", partition=PARTITION))
    assert (
        await store.workspace_repo.add_files_to_workspace(
            PARTITION, "ws", [job.file_id], queue_attempt=(job.id, attempt.attempt, attempt.lease_owner)
        )
        == []
    )
    assert await store.workspace_repo.list_workspace_files(PARTITION, "ws") == [job.file_id]


async def test_an_attempt_that_lost_its_job_cannot_add_back_a_workspace_membership(postgres_store, submission):
    """CodeRabbit on #1614: an attempt's lease lapses after its check, a newer attempt takes the job, the user removes
    a membership; the older attempt's insert must not add it back. The token is checked in the insert's own
    transaction, as the catalog commit checks it."""
    from core.utils.exceptions import FileFenceLostError

    job = await _enqueue(postgres_store, submission)
    [first] = await _claim(postgres_store)
    assert await _commit(postgres_store, first)
    await _attached_workspace(postgres_store, job, first)
    assert await postgres_store.workspace_repo.remove_file_from_workspace(PARTITION, "ws", job.file_id)
    # The first attempt loses the job: its lease runs out, the sweeper requeues it (committed), another worker
    # claims the next attempt.
    await _expire(postgres_store, job.id)
    await _sweep(postgres_store)
    await _make_due(postgres_store, job.id)
    [second] = await _claim(postgres_store, owner="worker-b")
    assert second.attempt == first.attempt + 1

    with pytest.raises(FileFenceLostError):
        await postgres_store.workspace_repo.add_files_to_workspace(
            PARTITION, "ws", [job.file_id], queue_attempt=(job.id, first.attempt, first.lease_owner)
        )

    assert await postgres_store.workspace_repo.list_workspace_files(PARTITION, "ws") == []


async def test_a_cancel_after_the_commit_does_not_refuse_the_attachment(postgres_store, submission):
    """A cancel after the commit is a no-op: the attachment, which follows the commit, goes on."""
    job = await _enqueue(postgres_store, submission)
    [running] = await _claim(postgres_store)
    assert await _commit(postgres_store, running)
    await postgres_store.pool.execute("UPDATE jobs SET cancel_requested = true WHERE id = $1", job.id)

    await _attached_workspace(postgres_store, job, running)


async def test_a_delete_holding_the_fence_refuses_the_attachment(postgres_store, submission):
    """The fence is checked too: a delete that took the file over gets no membership added under it."""
    from core.models.workspace import Workspace
    from core.utils.exceptions import FileFenceLostError

    job = await _enqueue(postgres_store, submission)
    [running] = await _claim(postgres_store)
    assert await _commit(postgres_store, running)
    await postgres_store.workspace_repo.create_workspace(Workspace(workspace_id="ws", partition=PARTITION))
    await postgres_store.pool.execute(
        "UPDATE file_fences SET holder_kind = 'delete', holder_id = 'delete-1' WHERE file_id = $1", job.file_id
    )

    with pytest.raises(FileFenceLostError):
        await postgres_store.workspace_repo.add_files_to_workspace(
            PARTITION, "ws", [job.file_id], queue_attempt=(job.id, running.attempt, running.lease_owner)
        )

    assert await postgres_store.workspace_repo.list_workspace_files(PARTITION, "ws") == []


async def _independently_indexed(store, file_id: str) -> bool:
    return await store.pool.fetchval(
        "SELECT independently_indexed FROM files WHERE file_id = $1 AND partition_name = $2", file_id, PARTITION
    )


async def test_finalizing_ownership_ignores_a_workspace_recreated_under_the_same_id(postgres_store, submission):
    """CodeRabbit on #1614: a workspace deleted with ``keep_files`` and recreated under its id is another row. The
    file stays independently indexed: the finalize matches the row the commit recorded, not the text id."""
    from core.models.workspace import Workspace

    job = await _enqueue(postgres_store, submission)
    [running] = await _claim(postgres_store)
    await postgres_store.workspace_repo.create_workspace(Workspace(workspace_id="ws", partition=PARTITION))
    assert await _commit(postgres_store, running, workspace_ids=["ws"])
    live = (job.id, running.attempt, running.lease_owner)
    assert (
        await postgres_store.workspace_repo.add_files_to_workspace(PARTITION, "ws", [job.file_id], queue_attempt=live)
        == []
    )
    await postgres_store.workspace_repo.delete_workspace(PARTITION, "ws", keep_files=True)
    await postgres_store.workspace_repo.create_workspace(Workspace(workspace_id="ws", partition=PARTITION))
    assert await postgres_store.workspace_repo.add_files_to_workspace(PARTITION, "ws", [job.file_id]) == []

    assert not await postgres_store.document_repo.finalize_file_workspace_ownership(
        job.file_id, PARTITION, ["ws"], queue_attempt=live
    )
    assert await _independently_indexed(postgres_store, job.file_id) is True


async def test_an_attempt_that_lost_its_job_cannot_change_the_files_ownership(postgres_store, submission):
    """CodeRabbit on #1614: attempt A finishes its workspace inserts and stalls; B takes the job, an insert of B's
    fails and B protects the file (independently indexed); A resumes. Neither of A's ownership writes may land: its
    finalize would clear B's protection, its own protection would undo B's finalize."""
    from core.models.workspace import Workspace
    from core.utils.exceptions import FileFenceLostError

    job = await _enqueue(postgres_store, submission)
    [first] = await _claim(postgres_store)
    assert await _commit(postgres_store, first)
    await postgres_store.workspace_repo.create_workspace(Workspace(workspace_id="ws", partition=PARTITION))
    await _expire(postgres_store, job.id)
    await _sweep(postgres_store)
    await _make_due(postgres_store, job.id)
    [second] = await _claim(postgres_store, owner="worker-b")
    live = (job.id, second.attempt, second.lease_owner)
    stale = (job.id, first.attempt, first.lease_owner)
    assert (
        await postgres_store.workspace_repo.add_files_to_workspace(PARTITION, "ws", [job.file_id], queue_attempt=live)
        == []
    )
    documents = postgres_store.document_repo

    assert await documents.mark_file_independently_indexed(job.file_id, PARTITION, queue_attempt=live)
    with pytest.raises(FileFenceLostError):
        await documents.finalize_file_workspace_ownership(job.file_id, PARTITION, ["ws"], queue_attempt=stale)
    assert await _independently_indexed(postgres_store, job.file_id) is True

    assert await documents.finalize_file_workspace_ownership(job.file_id, PARTITION, ["ws"], queue_attempt=live)
    with pytest.raises(FileFenceLostError):
        await documents.mark_file_independently_indexed(job.file_id, PARTITION, queue_attempt=stale)
    assert await _independently_indexed(postgres_store, job.file_id) is False


@pytest.mark.parametrize("write", ["attachment", "protection", "finalize"])
async def test_an_ownership_write_and_an_account_delete_of_its_user_never_deadlock(
    postgres_store, submission, monkeypatch, write
):
    """The writes that follow the commit (the workspace attachment, and the file's ownership either way) take the
    job's users before its row, as the commit does. Paused right after their check of the job's row, an account delete
    of the file's uploader then waits on the users instead of locking the file's row first, and both go through."""
    import services.persistence.document_repo as document_repo_module
    from core.models.workspace import Workspace

    job = await _enqueue(postgres_store, submission)
    [running] = await _claim(postgres_store)
    assert await _commit(postgres_store, running)
    await postgres_store.workspace_repo.create_workspace(Workspace(workspace_id="ws", partition=PARTITION))
    token = (job.id, running.attempt, running.lease_owner)
    if write == "finalize":
        assert (
            await postgres_store.workspace_repo.add_files_to_workspace(
                PARTITION, "ws", [job.file_id], queue_attempt=token
            )
            == []
        )
    checked, release = asyncio.Event(), asyncio.Event()
    require = document_repo_module._require_live_queue_attempt

    async def require_then_pause(*args, **kwargs):
        await require(*args, **kwargs)
        checked.set()
        await release.wait()

    monkeypatch.setattr(document_repo_module, "_require_live_queue_attempt", require_then_pause)
    documents = postgres_store.document_repo
    calls = {
        "attachment": lambda: postgres_store.workspace_repo.add_files_to_workspace(
            PARTITION, "ws", [job.file_id], queue_attempt=token
        ),
        "protection": lambda: documents.mark_file_independently_indexed(job.file_id, PARTITION, queue_attempt=token),
        "finalize": lambda: documents.finalize_file_workspace_ownership(
            job.file_id, PARTITION, ["ws"], queue_attempt=token
        ),
    }
    writing = asyncio.create_task(calls[write]())
    account_delete = None
    try:
        await asyncio.wait_for(checked.wait(), timeout=5)
        account_delete = asyncio.create_task(
            postgres_store.pool.execute("DELETE FROM users WHERE id = $1", job.user_id)
        )
        await asyncio.sleep(0.3)  # the delete gets as far as it can
        release.set()
        await asyncio.wait_for(writing, timeout=10)
        await asyncio.wait_for(account_delete, timeout=10)
    finally:
        release.set()
        for task in (writing, account_delete):
            if task is not None and not task.done():
                task.cancel()

    assert await postgres_store.pool.fetchval("SELECT count(*) FROM users WHERE id = $1", job.user_id) == 0


# --- A recorded workspace attachment (#1645) -------------------------------------------


async def _attachment(store, job_id: str) -> dict | None:
    return await store.pool.fetchval("SELECT workspace_attachment FROM jobs WHERE id = $1", job_id)


async def _workspace_pk(store, workspace_id: str) -> int | None:
    return await store.pool.fetchval(
        "SELECT id FROM workspaces WHERE partition_name = $1 AND workspace_id = $2", PARTITION, workspace_id
    )


async def _attach(store, job: IndexationJob, attempt: IndexationJob, workspace_id: str = "ws") -> list[str] | None:
    return await store.workspace_repo.add_files_to_workspace(
        PARTITION, workspace_id, [job.file_id], queue_attempt=(job.id, attempt.attempt, attempt.lease_owner)
    )


async def _recovered(store, job: IndexationJob) -> IndexationJob:
    """The job's next attempt, after its first one committed and died before settling."""
    await _expire(store, job.id)
    await _sweep(store)
    await _make_due(store, job.id)
    [second] = await _claim(store, owner="worker-b")
    return second


async def test_a_queue_commit_records_the_rows_its_workspaces_name(postgres_store, submission):
    """The commit records each requested workspace with the row it names now, or none, and nothing done yet."""
    from core.models.workspace import Workspace

    job = await _enqueue(postgres_store, submission)
    [running] = await _claim(postgres_store)
    await postgres_store.workspace_repo.create_workspace(Workspace(workspace_id="ws", partition=PARTITION))

    assert await _commit(postgres_store, running, workspace_ids=["ws", "missing", "ws"])

    assert await _attachment(postgres_store, job.id) == {
        "ws": {"pk": await _workspace_pk(postgres_store, "ws"), "done": False},
        "missing": {"pk": None, "done": False},
    }
    await postgres_store.workspace_repo.create_workspace(Workspace(workspace_id="missing", partition=PARTITION))
    assert await _attach(postgres_store, job, running, "missing") == [job.file_id]
    assert await postgres_store.workspace_repo.list_workspace_files(PARTITION, "missing") == []


async def test_a_file_claimed_for_cleanup_leaves_its_attachment_unfinished(postgres_store, submission):
    from core.models.workspace import Workspace

    job = await _enqueue(postgres_store, submission)
    [running] = await _claim(postgres_store)
    await postgres_store.workspace_repo.create_workspace(Workspace(workspace_id="ws", partition=PARTITION))
    assert await _commit(postgres_store, running, workspace_ids=["ws"])
    await postgres_store.pool.execute(
        """UPDATE files SET workspace_cleanup_state='CLAIMED', workspace_cleanup_claimed_at=now(),
           workspace_cleanup_claimed=true WHERE file_id=$1""",
        job.file_id,
    )
    assert await _attach(postgres_store, job, running) == [job.file_id]
    assert (await _attachment(postgres_store, job.id))["ws"]["done"] is False


@pytest.mark.parametrize("recorded", [True, False])
async def test_attachment_locks_workspace_before_waiting_for_file(postgres_store, submission, recorded):
    import asyncpg
    from core.models.workspace import Workspace

    from .test_file_fences import _wait_until_blocked_by

    job = await _enqueue(postgres_store, submission)
    [running] = await _claim(postgres_store)
    await postgres_store.workspace_repo.create_workspace(Workspace(workspace_id="ws", partition=PARTITION))
    assert await _commit(postgres_store, running, workspace_ids=["ws"] if recorded else None)
    async with postgres_store.pool.acquire() as conn, conn.transaction():
        await conn.execute("SELECT id FROM files WHERE file_id=$1 FOR UPDATE", job.file_id)
        attaching = asyncio.create_task(_attach(postgres_store, job, running))
        await _wait_until_blocked_by(postgres_store, conn)
        with pytest.raises(asyncpg.LockNotAvailableError):
            async with conn.transaction():
                await conn.execute("SELECT id FROM workspaces WHERE workspace_id='ws' FOR UPDATE NOWAIT")
    assert await attaching == []


async def test_a_recovering_attempt_does_not_add_back_a_link_removed_since(postgres_store, submission):
    """CodeRabbit on #1614 (#1645): the first attempt attached the file and died before settling; an admin removed
    the link meanwhile. The next attempt finds the attachment done and leaves the removal standing."""
    from core.models.workspace import Workspace

    job = await _enqueue(postgres_store, submission)
    [first] = await _claim(postgres_store)
    await postgres_store.workspace_repo.create_workspace(Workspace(workspace_id="ws", partition=PARTITION))
    assert await _commit(postgres_store, first, workspace_ids=["ws"])
    assert await _attach(postgres_store, job, first) == []
    assert (await _attachment(postgres_store, job.id))["ws"]["done"] is True
    assert await postgres_store.workspace_repo.remove_file_from_workspace(PARTITION, "ws", job.file_id)

    second = await _recovered(postgres_store, job)
    assert await _attach(postgres_store, job, second) == []

    assert await postgres_store.workspace_repo.list_workspace_files(PARTITION, "ws") == []


async def test_a_recovering_attempt_does_not_attach_to_a_workspace_recreated_with_the_same_id(
    postgres_store, submission
):
    """#1645: the workspace the commit recorded was deleted and created again under the same id before the
    attachment ran. The file isn't attached to the new one: the recorded row is gone, so nothing resolves."""
    from core.models.workspace import Workspace

    job = await _enqueue(postgres_store, submission)
    [first] = await _claim(postgres_store)
    await postgres_store.workspace_repo.create_workspace(Workspace(workspace_id="ws", partition=PARTITION))
    assert await _commit(postgres_store, first, workspace_ids=["ws"])
    assert await postgres_store.workspace_repo.delete_workspace(PARTITION, "ws") == []
    await postgres_store.workspace_repo.create_workspace(Workspace(workspace_id="ws", partition=PARTITION))

    second = await _recovered(postgres_store, job)
    assert await _attach(postgres_store, job, second) == [job.file_id]

    assert await postgres_store.workspace_repo.list_workspace_files(PARTITION, "ws") == []
    assert (await _attachment(postgres_store, job.id))["ws"]["done"] is False


async def test_a_recovering_attempt_finishes_an_attachment_the_first_never_made(postgres_store, submission):
    """The first attempt committed and died before attaching: the next one attaches to the recorded row."""
    from core.models.workspace import Workspace

    job = await _enqueue(postgres_store, submission)
    [first] = await _claim(postgres_store)
    await postgres_store.workspace_repo.create_workspace(Workspace(workspace_id="ws", partition=PARTITION))
    assert await _commit(postgres_store, first, workspace_ids=["ws"])

    second = await _recovered(postgres_store, job)
    assert await _attach(postgres_store, job, second) == []

    assert await postgres_store.workspace_repo.list_workspace_files(PARTITION, "ws") == [job.file_id]
    assert (await _attachment(postgres_store, job.id))["ws"]["done"] is True


async def test_a_jobs_attachments_to_several_workspaces_at_once_never_deadlock(postgres_store, submission, monkeypatch):
    """Each attachment marks the job's row: they take it FOR NO KEY UPDATE up front, so two running at once, as the
    worker runs them, wait for each other. Held FOR SHARE, the first, paused after its check, would wait to update the
    row the second shares, while the second waits for the file row the first then locks: a deadlock. The job has no
    user here (its user deleted since, say): a user's lock, taken first, would otherwise serialize them already."""
    import services.persistence.document_repo as document_repo_module
    from core.models.workspace import Workspace

    job = await _enqueue(postgres_store, submission)
    [running] = await _claim(postgres_store)
    names = ["ws-a", "ws-b"]
    for name in names:
        await postgres_store.workspace_repo.create_workspace(Workspace(workspace_id=name, partition=PARTITION))
    assert await _commit(postgres_store, running, workspace_ids=names)
    await postgres_store.pool.execute("UPDATE jobs SET user_id = NULL WHERE id = $1", job.id)
    checked, release = asyncio.Event(), asyncio.Event()
    require = document_repo_module._require_live_queue_attempt
    calls = 0

    async def first_pauses_after_its_check(*args, **kwargs):
        nonlocal calls
        calls += 1
        first = calls == 1
        await require(*args, **kwargs)
        if first:
            checked.set()
            await release.wait()

    monkeypatch.setattr(document_repo_module, "_require_live_queue_attempt", first_pauses_after_its_check)
    first = asyncio.create_task(_attach(postgres_store, job, running, names[0]))
    second = None
    try:
        await asyncio.wait_for(checked.wait(), timeout=5)
        second = asyncio.create_task(_attach(postgres_store, job, running, names[1]))
        await asyncio.sleep(0.3)  # the second gets as far as it can
        release.set()
        results = await asyncio.wait_for(asyncio.gather(first, second), timeout=10)
    finally:
        release.set()
        for task in (first, second):
            if task is not None and not task.done():
                task.cancel()

    assert results == [[], []]
    assert all(entry["done"] for entry in (await _attachment(postgres_store, job.id)).values())


# --- An upload two unfinished jobs use ---------------------------


async def test_a_job_may_delete_its_upload_only_once_no_other_unfinished_job_uses_it(postgres_store, submission):
    """A replacement admitted with the same key reads it after this job ends: this job leaves it. Once the other job
    has ended too, the key is free to delete."""
    first = await _enqueue(postgres_store, submission, 1, object_key="uploads/shared")
    second = await _enqueue(postgres_store, submission, 2, object_key="uploads/shared")
    repo = postgres_store.job_repo

    async with repo.upload_release(job_id=first.id, object_key="uploads/shared") as sole:
        assert sole is False
    await postgres_store.pool.execute("UPDATE jobs SET status = 'SERIALIZING' WHERE id = $1", second.id)
    async with repo.upload_release(job_id=first.id, object_key="uploads/shared") as sole:
        assert sole is False
    await postgres_store.pool.execute("UPDATE jobs SET status = 'COMPLETED' WHERE id = $1", second.id)
    async with repo.upload_release(job_id=first.id, object_key="uploads/shared") as sole:
        assert sole is True
    async with repo.upload_release(job_id=first.id, object_key=None) as sole:
        assert sole is True


async def test_an_upload_release_holds_the_keys_lock_until_it_exits(postgres_store, submission):
    """The deletion runs inside the context: an enqueue of the key, which takes the same lock, can't adopt the key
    between the check and the deletion."""
    job = await _enqueue(postgres_store, submission, 1, object_key="uploads/held")
    lock = "SELECT pg_try_advisory_lock(hashtextextended('indexing-upload-key:uploads/held', 0))"
    unlock = "SELECT pg_advisory_unlock(hashtextextended('indexing-upload-key:uploads/held', 0))"

    async with postgres_store.pool.acquire() as other:
        async with postgres_store.job_repo.upload_release(job_id=job.id, object_key="uploads/held") as sole:
            assert sole is True
            assert await other.fetchval(lock) is False
        assert await other.fetchval(lock) is True
        await other.fetchval(unlock)


async def test_upload_release_reads_after_an_inflight_enqueue_commits(postgres_store, submission):
    from .test_file_fences import _wait_until_blocked_by

    key = "uploads/held"
    other = await _enqueue(postgres_store, submission, 2, object_key="uploads/other")

    async def check():
        async with postgres_store.job_repo.upload_release(job_id="finished", object_key=key) as sole:
            return sole

    async with postgres_store.pool.acquire() as conn, conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", f"indexing-upload-key:{key}")
        await conn.execute("UPDATE jobs SET object_key=$1 WHERE id=$2", key, other.id)
        checking = asyncio.create_task(check())
        await _wait_until_blocked_by(postgres_store, conn)
    assert await checking is False
