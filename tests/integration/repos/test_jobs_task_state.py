"""``JobsTaskState`` against Postgres: a claimed attempt's start, completion and failure on its ``jobs`` row."""

from __future__ import annotations

import pytest
import pytest_asyncio
from core.models.catalog import DocumentStatus, IndexationJob
from core.ports.task_state import TaskRef
from core.utils.exceptions import FileFenceLostError
from core.utils.failure_kind import Failure
from services.workers.jobs_task_state import JobsTaskState

from .test_file_quota_reservations import _create_user, _reservations

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="session")]

PARTITION = "jobs-task-state"
_FATAL = Failure("fatal", "unexpected", retryable=False)
_RETRYABLE = Failure("retryable", "transient", retryable=True)


@pytest_asyncio.fixture(loop_scope="session")
async def running(postgres_store) -> IndexationJob:
    """A job claimed by ``worker-a``."""
    await postgres_store.partition_repo.create_partition(PARTITION)
    user_id = await _create_user(postgres_store, file_quota=50)
    await postgres_store.job_repo.enqueue(
        IndexationJob(
            id="job-1", partition=PARTITION, file_id="file-1", user_id=user_id, lane="cpu", object_key="uploads/file-1"
        ),
        default_quota=50,
    )
    [job] = await postgres_store.job_repo.claim_jobs(lanes=["cpu"], limit=1, owner="worker-a", lease_seconds=90)
    return job


def _task(job: IndexationJob, **token) -> TaskRef:
    fields = {"attempt": job.attempt, "lease_owner": job.lease_owner, **token}
    return TaskRef(task_id=job.id, partition=job.partition, file_id=job.file_id, user_id=job.user_id, **fields)


def _state(store) -> JobsTaskState:
    return JobsTaskState(store.job_repo, lease_seconds=90)


async def _row(store, job_id: str):
    return await store.pool.fetchrow(
        "SELECT status, attempt, lease_owner, degraded_stages, error_code, error_reason FROM jobs WHERE id = $1",
        job_id,
    )


async def _fence_holder(store, file_id: str) -> str | None:
    return await store.pool.fetchval(
        "SELECT holder_id FROM file_fences WHERE partition_name = $1 AND file_id = $2", PARTITION, file_id
    )


async def test_a_claimed_attempt_starts_and_completes_with_its_degraded_stages(postgres_store, running):
    state = _state(postgres_store)
    unstarted = "SELECT unstarted_attempt FROM jobs WHERE id = $1"
    assert await postgres_store.pool.fetchval(unstarted, running.id) == running.attempt

    assert await state.start(_task(running)) is True
    assert (await _row(postgres_store, running.id))["status"] == "SERIALIZING"
    # #1750: from here an expiry is this attempt's crash.
    assert await postgres_store.pool.fetchval(unstarted, running.id) is None
    assert await state.complete(_task(running), ["captioning", "topic_tagging"]) == "completed"

    row = await _row(postgres_store, running.id)
    assert row["status"] == "COMPLETED"
    assert list(row["degraded_stages"]) == ["captioning", "topic_tagging"]
    assert await _fence_holder(postgres_store, running.file_id) is None
    assert await _reservations(postgres_store, running.user_id) == 0


async def test_a_cancel_requested_before_the_start_ends_the_job(postgres_store, running):
    await postgres_store.pool.execute("UPDATE jobs SET cancel_requested = true WHERE id = $1", running.id)

    assert await _state(postgres_store).start(_task(running)) is False

    row = await _row(postgres_store, running.id)
    assert row["status"] == "CANCELLED" and row["error_code"] == "cancelled"
    assert await _fence_holder(postgres_store, running.file_id) is None
    assert await _reservations(postgres_store, running.user_id) == 0


async def test_only_a_completion_records_degraded_stages(postgres_store, running):
    """A cancel given degraded stages leaves the row's as they were."""
    assert (
        await postgres_store.job_repo.settle_job(
            job_id=running.id,
            attempt=running.attempt,
            owner=running.lease_owner,
            status=DocumentStatus.CANCELLED,
            degraded_stages=["captioning"],
        )
        == "settled"
    )

    assert list((await _row(postgres_store, running.id))["degraded_stages"] or []) == []


async def test_a_fatal_failure_ends_the_job_and_has_the_callback_sent(postgres_store, running):
    assert await _state(postgres_store).fail(_task(running), _FATAL, "Traceback ...", "RuntimeError: boom") is True

    row = await _row(postgres_store, running.id)
    assert row["status"] == "FAILED" and row["error_reason"] == "RuntimeError: boom"


async def test_a_retryable_failure_requeues_without_a_callback(postgres_store, running):
    assert await _state(postgres_store).fail(_task(running), _RETRYABLE, "Traceback ...", "PostgresError: x") is False

    row = await _row(postgres_store, running.id)
    assert row["status"] == "QUEUED" and row["lease_owner"] is None
    assert await _fence_holder(postgres_store, running.file_id) == running.id


async def test_a_stale_attempt_changes_nothing_and_has_nothing_sent(postgres_store, running):
    """Another worker reclaimed the job: the first attempt's every report is dropped."""
    await postgres_store.pool.execute(
        "UPDATE jobs SET lease_expires_at = clock_timestamp() - interval '1 second' WHERE id = $1", running.id
    )
    await postgres_store.job_repo.sweep_queue()
    await postgres_store.pool.execute(
        "UPDATE jobs SET available_at = clock_timestamp() - interval '1 second' WHERE id = $1", running.id
    )
    [current] = await postgres_store.job_repo.claim_jobs(lanes=["cpu"], limit=1, owner="worker-b", lease_seconds=90)
    assert current.attempt == running.attempt + 1
    state = _state(postgres_store)

    assert await state.start(_task(running)) is False
    assert await state.complete(_task(running), ["captioning"]) == "cancelled"
    assert await state.fail(_task(running), _FATAL, "tb", "RuntimeError: late") is False

    row = await _row(postgres_store, running.id)
    assert (row["status"], row["attempt"], row["lease_owner"]) == ("SERIALIZING", current.attempt, "worker-b")
    assert list(row["degraded_stages"] or []) == []
    assert await state.start(_task(current)) is True


async def test_another_owner_with_the_same_attempt_is_stale(postgres_store, running):
    state = _state(postgres_store)

    assert await state.start(_task(running, lease_owner="worker-b")) is False
    assert await state.complete(_task(running, lease_owner="worker-b"), []) == "cancelled"

    assert (await _row(postgres_store, running.id))["status"] == "SERIALIZING"


async def test_a_completion_that_omits_degraded_stages_keeps_the_committed_ones(postgres_store, running):
    """The catalog commit recorded them on the job; a settle without the argument must not erase them."""
    await postgres_store.pool.execute("UPDATE jobs SET degraded_stages = '{captioning}' WHERE id = $1", running.id)

    outcome = await postgres_store.job_repo.settle_job(
        job_id=running.id, attempt=running.attempt, owner=running.lease_owner, status=DocumentStatus.COMPLETED
    )

    assert outcome == "settled"
    assert list((await _row(postgres_store, running.id))["degraded_stages"]) == ["captioning"]


async def test_an_explicit_empty_list_still_replaces_the_degraded_stages(postgres_store, running):
    await postgres_store.pool.execute("UPDATE jobs SET degraded_stages = '{captioning}' WHERE id = $1", running.id)

    assert await _state(postgres_store).complete(_task(running), []) == "completed"

    assert list((await _row(postgres_store, running.id))["degraded_stages"]) == []


async def _tags(store, file_id: str) -> list[str]:
    rows = await store.topic_tag_repo.get_by_document(file_id, PARTITION)
    return [row["tag"] for row in rows]


async def _commit(store, job: IndexationJob, tags: list[str] | None, *, replace: bool = False) -> bool:
    token = {"fence_holder_id": job.id, "queue_attempt": job.attempt, "queue_owner": job.lease_owner}
    if replace:
        return await store.document_repo.update_file_in_partition(
            job.file_id, PARTITION, file_metadata={}, queue_topic_tags=tags, **token
        )
    return await store.document_repo.add_file_to_partition(
        job.file_id, PARTITION, file_metadata={}, user_id=job.user_id, queue_topic_tags=tags, **token
    )


async def _previous_version(store, file_id: str) -> None:
    """The file as an earlier job indexed it, with its tags."""
    await store.pool.execute(
        "INSERT INTO files (file_id, partition_name, file_metadata, indexed_by_job) VALUES ($1, $2, '{}'::json, 'old')",
        file_id,
        PARTITION,
    )
    await store.topic_tag_repo.bulk_insert(
        [{"document_id": file_id, "partition": PARTITION, "tag": tag} for tag in ("old", "Finance")]
    )


async def _reclaim(store, job: IndexationJob, *, owner: str = "worker-b") -> IndexationJob:
    """The job's lease runs out; the sweeper requeues it and *owner* claims it."""
    await store.pool.execute(
        "UPDATE jobs SET lease_expires_at = clock_timestamp() - interval '1 second' WHERE id = $1", job.id
    )
    await store.job_repo.sweep_queue()
    await store.pool.execute(
        "UPDATE jobs SET available_at = clock_timestamp() - interval '1 second' WHERE id = $1", job.id
    )
    [current] = await store.job_repo.claim_jobs(lanes=["cpu"], limit=1, owner=owner, lease_seconds=90)
    return current


# One worker process has one lease owner: the same worker can reclaim its own job.
@pytest.mark.parametrize("owner", ["worker-a", "worker-b"])
async def test_a_file_committed_by_an_attempt_that_then_lost_its_job_has_its_topic_tags(postgres_store, running, owner):
    """#1635: the attempt that takes the committed job over settles it without parsing, so it has no tags to write."""
    assert await _commit(postgres_store, running, ["finance", "risk"])
    current = await _reclaim(postgres_store, running, owner=owner)

    assert await _state(postgres_store).complete(_task(current), []) == "completed"

    assert await _tags(postgres_store, running.file_id) == ["finance", "risk"]


async def test_a_replace_commits_its_topic_tags_over_the_previous_versions(postgres_store, running):
    await _previous_version(postgres_store, running.file_id)

    assert await _commit(postgres_store, running, ["finance", " finance ", "risk"], replace=True)

    assert await _tags(postgres_store, running.file_id) == ["finance", "risk"]


@pytest.mark.parametrize(("tags", "left"), [([], []), (None, ["Finance", "old"])], ids=["cleared", "left-alone"])
async def test_a_replace_without_topic_tags_clears_them_or_leaves_them(postgres_store, running, tags, left):
    await _previous_version(postgres_store, running.file_id)

    assert await _commit(postgres_store, running, tags, replace=True)

    assert await _tags(postgres_store, running.file_id) == left


async def test_a_stale_attempts_commit_leaves_the_topic_tags(postgres_store, running):
    """The token refuses the commit, and its tags with it."""
    await _previous_version(postgres_store, running.file_id)
    current = await _reclaim(postgres_store, running)

    with pytest.raises(FileFenceLostError):
        await _commit(postgres_store, running, ["stale"], replace=True)
    assert await _tags(postgres_store, running.file_id) == ["Finance", "old"]

    assert await _commit(postgres_store, current, ["successor"], replace=True)
    with pytest.raises(FileFenceLostError):
        await _commit(postgres_store, running, ["stale"], replace=True)
    assert await _tags(postgres_store, running.file_id) == ["successor"]


async def test_topic_tags_that_cannot_be_written_commit_nothing(postgres_store, running):
    """One transaction: the file is never left committed without its tags."""
    await postgres_store.pool.execute("ALTER TABLE topic_tags ADD CONSTRAINT refuse_risk CHECK (tag <> 'risk')")
    try:
        with pytest.raises(Exception, match="refuse_risk"):
            await _commit(postgres_store, running, ["risk"])
    finally:
        await postgres_store.pool.execute("ALTER TABLE topic_tags DROP CONSTRAINT refuse_risk")

    assert await postgres_store.document_repo.get_indexed_by_job(running.file_id, PARTITION) is None
