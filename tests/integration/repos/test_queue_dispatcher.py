"""Queue admission, file operations and task reads against PostgreSQL without actors."""

import asyncio
import itertools
from contextlib import AsyncExitStack, asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import asyncpg
import pytest
import pytest_asyncio
from core.indexing.file_fences import FileFences
from core.models.catalog import DocumentStatus, FileFenceKind
from core.utils.exceptions import (
    ConflictError,
    FileFenceLostError,
    FileFenceUnavailableError,
    PostgresUnavailableError,
    VDBUnavailableError,
    indexing_worker_may_be_running,
)
from core.utils.failure_kind import classify_failure
from cryptography.fernet import Fernet
from services.orchestrators.job_service import JobService
from services.persistence.job_repo import VECTOR_WRITE_SETTLE_SECONDS
from services.workers.queue_dispatcher import QueueDispatcher

from .test_file_fences import _wait_until_blocked_by
from .test_file_quota_reservations import _create_user, _file_count, _reservations
from .test_job_claim_guards import _repeatable_read_repository

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="session")]
PARTITION = "dispatch"


@pytest_asyncio.fixture(loop_scope="session")
async def queue(postgres_store):
    store = postgres_store
    await store.partition_repo.create_partition(PARTITION)
    user = await _create_user(store, file_quota=5)
    vectors = AsyncMock()
    vectors.collection_exists.return_value = True
    dispatcher = QueueDispatcher(
        job_repo=store.job_repo,
        partition_repo=store.partition_repo,
        document_repo=store.document_repo,
        workspace_repo=store.workspace_repo,
        file_fence_repo=store.file_fence_repo,
        vector_store=vectors,
        collection="default",
        settings=SimpleNamespace(rdb=SimpleNamespace(default_file_quota=5)),
    )
    return dispatcher, user, vectors


async def submit(queue, task="one", file="file", digest=None, *, extra_metadata=None, **options):
    dispatcher, user, _ = queue
    return await dispatcher.dispatch_indexing(
        task_id=task,
        partition=PARTITION,
        path=f"/data/{task}",
        user={"id": user, "password": "private"},
        metadata={
            "file_id": file,
            "filename": "doc.pdf",
            "object_key": f"uploads/{task}",
            "content_sha256": digest,
            **(extra_metadata or {}),
        },
        workspace_ids=["workspace"],
        replace=options.pop("replace", False),
        indexation_config=options.pop("indexation_config", {"parsing_strategy": "marker"}),
        embedder_name="model",
        require_existing_partition=True,
        **options,
    )


async def test_worker_receives_snapshot_and_encrypted_callback(queue, postgres_store, monkeypatch):
    monkeypatch.setenv("INDEXING_SECRETS_KEY", Fernet.generate_key().decode())
    dispatcher, user, _ = queue
    await postgres_store.user_repo.try_reserve_file_slot(user, "one", default_quota=5)
    for _ in range(2):
        assert await submit(queue, callback_token="credential", callback_url="https://example.org/cb") == "one"
    assert await _file_count(postgres_store, user) == 1
    [job] = await postgres_store.job_repo.claim_jobs(lanes=["gpu-marker"], limit=1, owner="worker", lease_seconds=60)
    assert job.object_key == "uploads/one"
    assert job.payload["metadata"]["source"] == "/data/one"
    assert job.payload["workspace_ids"] == ["workspace"]
    assert job.payload["embedder_name"] == "model"
    assert job.payload["require_existing_partition"]
    assert job.payload["callback_token_encrypted"]
    assert "credential" not in str(job.payload) and "private" not in str(job.payload)
    assert await dispatcher.cancel_task("one")
    assert await postgres_store.job_repo.heartbeat_jobs(
        claims=[("one", job.attempt)], owner="worker", lease_seconds=60
    ) == {"one": True}


async def test_a_digest_submission_to_a_missing_partition_gets_the_controlled_404(queue, postgres_store):
    """A digest submission's content claim used to hit its partition foreign key first, surfacing an ambiguous
    database error instead of PARTITION_NOT_FOUND, and marking the admission as maybe-committed (#1647 review)."""
    dispatcher, user, _ = queue
    from core.utils.exceptions import OpenRAGError

    with pytest.raises(OpenRAGError) as err:
        await dispatcher.dispatch_indexing(
            task_id="no-partition",
            partition="no-such-partition",
            path="/data/no-partition",
            user={"id": user, "password": "private"},
            metadata={
                "file_id": "no-partition",
                "filename": "doc.pdf",
                "object_key": "uploads/no-partition",
                "content_sha256": "d" * 64,
            },
            workspace_ids=None,
            replace=False,
            indexation_config={"parsing_strategy": "marker"},
        )
    assert err.value.code == "PARTITION_NOT_FOUND" and err.value.status_code == 404
    assert not indexing_worker_may_be_running(err.value)


async def test_an_admission_exit_error_keeps_the_preservation_marker(queue, postgres_store, monkeypatch):
    """A connection drop while leaving `queue_admission` (the session unlock) is translated to
    `PostgresUnavailableError` — an OpenRAGError — after enqueue may have committed. It must keep the
    preservation marker so the upload route doesn't delete an accepted job's staged object (#1647 review)."""
    repo = postgres_store.job_repo
    admission = repo.queue_admission

    @asynccontextmanager
    async def dropping_exit(job_id):
        async with admission(job_id) as connection:
            yield connection
        # The decorator on the real context manager translates the drop like this.
        raise PostgresUnavailableError("connection dropped during unlock") from OSError("dropped")

    monkeypatch.setattr(repo, "queue_admission", dropping_exit)
    from core.utils.exceptions import OpenRAGError

    with pytest.raises(OpenRAGError) as err:
        await submit(queue, task="admission-exit", file="admission-exit")
    assert indexing_worker_may_be_running(err.value)
    assert await queue[0].get_task_state("admission-exit") == "QUEUED"


@pytest.mark.parametrize("replace", [False, True], ids=["another-users-slot", "replacement-with-own-slot"])
async def test_admission_rejects_an_incompatible_reservation(queue, postgres_store, replace):
    dispatcher, user, _ = queue
    owner = user if replace else await _create_user(postgres_store, file_quota=5)
    await postgres_store.user_repo.try_reserve_file_slot(owner, "one", default_quota=5)

    with pytest.raises(ConflictError) as err:
        await submit(queue, replace=replace)

    assert err.value.code == "INDEXING_JOB_ID_CONFLICT"
    assert await dispatcher.get_task_state("one") is None
    assert await _reservations(postgres_store, owner) == 1
    assert await postgres_store.file_fence_repo.get(partition=PARTITION, file_id="file") is None


async def test_conflicting_replace_rolls_back_supersession_and_claim(queue, postgres_store):
    dispatcher, user, _ = queue
    await submit(queue, digest="old")
    await submit(queue, "other", "different", "busy")
    with pytest.raises(ConflictError) as err:
        await submit(queue, "bad", digest="busy", replace=True)
    assert err.value.code == "DOCUMENT_CONTENT_EXISTS"
    assert await dispatcher.get_task_state("one") == "QUEUED"
    assert await dispatcher.get_task_state("bad") is None
    assert await _reservations(postgres_store, user) == 2
    await submit(queue, "new", digest="old", replace=True, extra_metadata={"title": "Changed"})
    assert await dispatcher.get_task_error_reason("one") == "superseded"
    assert await dispatcher.cancel_task("new")
    assert not await dispatcher.cancel_task("new")
    assert await submit(queue, "again", digest="old") == "again"


@pytest.mark.parametrize("running", [False, True])
async def test_identical_replacement_keeps_the_unfinished_job(queue, postgres_store, running):
    await submit(queue, digest="same", replace=True)
    if running:
        await postgres_store.job_repo.claim_jobs(lanes=["gpu-marker"], limit=1, owner="worker", lease_seconds=60)

    with pytest.raises(ConflictError) as err:
        await submit(queue, "retry", digest="same", replace=True)

    assert err.value.code == "DOCUMENT_INDEXING_IN_PROGRESS"
    assert err.value.extra["existing_task_id"] == "one"
    assert await postgres_store.job_repo.get_job("retry") is None
    assert await postgres_store.pool.fetchval("SELECT claim_token FROM file_content_claims") == "job:one"


async def test_a_queued_retry_reports_no_error_yet(queue, postgres_store):
    """A job requeued after a dependency failure keeps its error on the row as history; the task error reads
    must not report a job that is still waiting to retry as failed (#1647 review)."""
    dispatcher, _, _ = queue
    await submit(queue, task="waits", file="waits")
    repo = postgres_store.job_repo
    [job] = await repo.claim_jobs(lanes=["gpu-marker"], limit=1, owner="worker", lease_seconds=60)
    await repo.fail_job(
        job_id=job.id,
        attempt=job.attempt,
        owner="worker",
        error="Traceback ... VDBUnavailableError: embedder unreachable",
        error_reason="VDBUnavailableError: embedder unreachable",
        failure=classify_failure(VDBUnavailableError("embedder unreachable")),
    )
    assert await dispatcher.get_task_state("waits") == "QUEUED"
    assert await dispatcher.get_task_error("waits") is None
    assert await dispatcher.get_task_error_reason("waits") is None


async def test_a_replacement_with_a_different_processing_config_is_not_the_same_submission(queue, postgres_store):
    """Same file, same digest, but a different indexation config or embedder: the pipeline would run differently,
    so the replacement is queued instead of rejected as already indexing (#1647 review)."""
    dispatcher, _, _ = queue
    await submit(queue, digest="config", replace=True)

    assert (
        await submit(
            queue,
            "reconfigured",
            digest="config",
            replace=True,
            indexation_config={"parsing_strategy": "marker", "max_topic_tags": 5},
        )
        == "reconfigured"
    )
    assert await dispatcher.get_task_state("one") == "CANCELLED"
    assert await dispatcher.get_task_state("reconfigured") == "QUEUED"


async def test_changed_replacement_inherits_a_running_jobs_claim(queue, postgres_store):
    repo = postgres_store.job_repo
    await submit(queue, digest="same", replace=True)
    [running] = await repo.claim_jobs(lanes=["gpu-marker"], limit=1, owner="worker", lease_seconds=60)

    await submit(queue, "changed", digest="same", replace=True, extra_metadata={"title": "Changed"})
    assert await postgres_store.pool.fetchval("SELECT claim_token FROM file_content_claims") == "job:one"

    await repo.cancel_job("one")
    await repo.give_back_job(job_id="one", attempt=running.attempt, owner="worker")
    assert await postgres_store.pool.fetchval("SELECT claim_token FROM file_content_claims") == "job:changed"
    [replacement] = await repo.claim_jobs(lanes=["gpu-marker"], limit=1, owner="worker", lease_seconds=60)
    assert replacement.id == "changed"


async def test_job_service_reads_without_actor_and_scopes_users(queue, postgres_store):
    dispatcher, user, _ = queue
    await submit(queue)
    service = JobService(None, job_repo=postgres_store.job_repo)
    assert await service.get_user_pending_task_count(user) == 1
    assert await service.get_user_pending_task_count(None) == 0
    assert (await service.get_queue_info())["tasks"]["active"] == 1
    assert (await service.get_active_task_counts())["QUEUED"] == 1
    assert await service.list_tasks(is_admin=False, user_id=user + 1) == []
    page = await service.list_tasks(is_admin=False, user_id=user, limit=1)
    assert page["pagination"]["total"] == 1
    assert page["tasks"][0]["task_id"] == "one"
    assert (await service.get_task_details("one"))["user_id"] == user
    assert (await service.get_task_stage_progress("one"))["events"] == []
    assert await service.get_task_stage_progress("missing") is None
    assert await service.get_task_details("missing") is None
    await dispatcher.cancel_task("one")
    assert await service.get_user_pending_task_count(user) == 0
    assert await dispatcher.get_task_error("one") is None


async def test_delete_stops_waiting_replace_and_releases_fence(queue, postgres_store):
    dispatcher, _, vectors = queue
    await submit(queue)
    repo = postgres_store.job_repo
    [job] = await repo.claim_jobs(lanes=["gpu-marker"], limit=1, owner="worker", lease_seconds=60)
    await submit(queue, "waiting", replace=True)
    deletion = asyncio.create_task(dispatcher.delete_file("file", PARTITION))
    async with asyncio.timeout(3):
        while not (await repo.get_job("one")).cancel_requested:
            await asyncio.sleep(0.01)
        assert await dispatcher.get_task_state("waiting") == "CANCELLED"
        assert not deletion.done()
        assert (
            await postgres_store.file_fence_repo.get_live(partition=PARTITION, file_id="file")
        ).kind == FileFenceKind.DELETE
        vectors.delete_by_filter.assert_not_awaited()
        await repo.give_back_job(job_id=job.id, attempt=job.attempt, owner="worker")
        await deletion
    assert await postgres_store.file_fence_repo.get(partition=PARTITION, file_id="file") is None
    assert vectors.delete_by_filter.await_count == 2
    await dispatcher.delete_file("file", "missing")
    assert vectors.delete_by_filter.await_count == 2


WRITE_SECONDS = 60.0


async def _claimed_guard(queue, postgres_store, **submission):
    """A running job, and the arguments its vector writes are admitted with."""
    repo = postgres_store.job_repo
    await submit(queue, **submission)
    [job] = await repo.claim_jobs(lanes=["gpu-marker"], limit=1, owner="worker", lease_seconds=60)
    guard = {
        "partition": PARTITION,
        "file_id": "file",
        "job_id": job.id,
        "attempt": job.attempt,
        "owner": "worker",
        "timeout": WRITE_SECONDS,
    }
    return repo, job, guard


async def _leave_a_write_without_an_answer(repo, guard):
    """A write whose worker never learned its outcome: a timeout, a crash, a lost session. Milvus may still apply it."""
    async with repo.vector_write_guard(**guard):
        pass


async def _lease_ran_out(postgres_store, job_id):
    await postgres_store.pool.execute(
        "UPDATE jobs SET lease_expires_at = clock_timestamp() - interval '1 second' WHERE id = $1", job_id
    )


async def _writes_can_no_longer_land(postgres_store):
    await postgres_store.pool.execute("UPDATE queue_vector_writes SET expires_at = clock_timestamp()")


async def _recorded_writes(postgres_store):
    return await postgres_store.pool.fetchval("SELECT count(*) FROM queue_vector_writes")


async def test_a_vector_write_is_recorded_until_milvus_answers(queue, postgres_store):
    repo, job, guard = await _claimed_guard(queue, postgres_store)

    async with repo.vector_write_guard(**guard) as write:
        remaining = await postgres_store.pool.fetchval(
            "SELECT EXTRACT(EPOCH FROM expires_at - clock_timestamp())::float FROM queue_vector_writes WHERE job_id = $1",
            job.id,
        )
        # Past the last deadline: pymilvus may send a last try as the call ends,
        # with the whole timeout again, and the worker may die just after.
        assert 2 * WRITE_SECONDS + 20 < remaining <= 2 * WRITE_SECONDS + VECTOR_WRITE_SETTLE_SECONDS
        write.settled = True

    assert await _recorded_writes(postgres_store) == 0


async def test_a_failed_write_is_waited_for_from_its_end_not_its_worst_case(queue, postgres_store):
    """Every try was sent before the call ended, so the last deadline is known by then."""
    repo, _, guard = await _claimed_guard(queue, postgres_store)
    remaining = "SELECT EXTRACT(EPOCH FROM expires_at - clock_timestamp())::float FROM queue_vector_writes"

    await _leave_a_write_without_an_answer(repo, guard)
    left = await postgres_store.pool.fetchval(remaining)
    assert WRITE_SECONDS + 20 < left <= WRITE_SECONDS + VECTOR_WRITE_SETTLE_SECONDS

    # Never later than what the admission recorded.
    await postgres_store.pool.execute("DELETE FROM queue_vector_writes")
    async with repo.vector_write_guard(**guard):
        await postgres_store.pool.execute(
            "UPDATE queue_vector_writes SET expires_at = clock_timestamp() + interval '10 seconds'"
        )
    assert await postgres_store.pool.fetchval(remaining) <= 10


async def test_a_delete_waits_for_a_write_its_dead_worker_sent(queue, postgres_store):
    """#1668: the worker's session is gone and its lease ran out, but Milvus may still apply what it sent."""
    dispatcher, _, vectors = queue
    repo, job, guard = await _claimed_guard(queue, postgres_store)
    await _leave_a_write_without_an_answer(repo, guard)
    await _lease_ran_out(postgres_store, job.id)

    deletion = asyncio.create_task(dispatcher.delete_file("file", PARTITION))
    try:
        async with asyncio.timeout(3):
            while not (await repo.get_job(job.id)).cancel_requested:
                await asyncio.sleep(0.01)
        await repo.sweep_queue()
        await asyncio.sleep(0.3)
        assert not deletion.done()
        vectors.delete_by_filter.assert_not_awaited()

        await _writes_can_no_longer_land(postgres_store)
        await repo.sweep_queue()
        await asyncio.wait_for(deletion, 3)
    finally:
        deletion.cancel()
        await asyncio.gather(deletion, return_exceptions=True)

    assert vectors.delete_by_filter.await_count == 2
    assert (await repo.get_job(job.id)).status.value == "CANCELLED"


async def test_a_delete_waits_for_a_write_of_a_job_that_already_ended(queue, postgres_store):
    """The record decides, not the job: a run that failed on a Milvus timeout no longer reads as running."""
    repo, job, guard = await _claimed_guard(queue, postgres_store)
    await _leave_a_write_without_an_answer(repo, guard)
    await repo.settle_job(job_id=job.id, attempt=job.attempt, owner="worker", status=DocumentStatus.CANCELLED)

    assert (await repo.get_job(job.id)).status.value == "CANCELLED"
    assert await repo.has_running_file_job(PARTITION, "file")
    assert not await repo.has_running_file_job(PARTITION, "another-file")
    await _writes_can_no_longer_land(postgres_store)
    assert not await repo.has_running_file_job(PARTITION, "file")


async def test_no_attempt_runs_while_a_write_of_the_one_before_may_land(queue, postgres_store):
    """#1705: the sweeper reclaimed the job, and its successor wrote beside the stalled attempt."""
    repo, job, guard = await _claimed_guard(queue, postgres_store)

    async with repo.vector_write_guard(**guard) as write:
        await _lease_ran_out(postgres_store, job.id)
        assert (await repo.sweep_queue()).sent_solo == 0
        assert (await repo.get_job(job.id)).status.value == "SERIALIZING"
        write.settled = True

    assert (await repo.sweep_queue()).sent_solo == 1
    [successor] = await repo.claim_jobs(lanes=["gpu-marker"], limit=1, owner="other", lease_seconds=60)
    assert successor.attempt == job.attempt + 1
    # The stalled attempt can send nothing more, and its successor can.
    with pytest.raises(FileFenceLostError):
        async with repo.vector_write_guard(**guard):
            pytest.fail("A reclaimed attempt must not start another vector write.")
    async with repo.vector_write_guard(**{**guard, "attempt": successor.attempt, "owner": "other"}):
        pass


async def test_a_reclaim_deferred_by_a_write_doesnt_hold_back_other_jobs(queue, postgres_store):
    repo, job, guard = await _claimed_guard(queue, postgres_store)
    await _leave_a_write_without_an_answer(repo, guard)
    await submit(queue, "two", "second")
    [other] = await repo.claim_jobs(lanes=["gpu-marker"], limit=1, owner="worker", lease_seconds=60)
    for expired in (job, other):
        await _lease_ran_out(postgres_store, expired.id)

    await repo.sweep_queue()

    assert (await repo.get_job(job.id)).status.value == "SERIALIZING"
    assert (await repo.get_job(other.id)).status.value == "QUEUED"


@pytest.mark.parametrize("how", ["dependency", "shutdown"])
async def test_a_retry_waits_for_a_write_that_got_no_answer(queue, postgres_store, how):
    """The retry removes what earlier attempts left, then writes: a chunk landing after that would never go."""
    repo, job, guard = await _claimed_guard(queue, postgres_store)
    await _leave_a_write_without_an_answer(repo, guard)
    expiry = await postgres_store.pool.fetchval("SELECT expires_at FROM queue_vector_writes")

    if how == "shutdown":
        await repo.give_back_job(job_id=job.id, attempt=job.attempt, owner="worker")
    else:
        await repo.fail_job(
            job_id=job.id,
            attempt=job.attempt,
            owner="worker",
            error="traceback",
            error_reason="reason",
            failure=classify_failure(VDBUnavailableError("Retry timeout: 120s")),
        )

    assert (await repo.get_job(job.id)).status.value == "QUEUED"
    available_at = await postgres_store.pool.fetchval("SELECT available_at FROM jobs WHERE id = $1", job.id)
    assert available_at == expiry


async def test_a_retry_after_an_answered_write_keeps_its_own_delay(queue, postgres_store):
    repo, job, guard = await _claimed_guard(queue, postgres_store)
    async with repo.vector_write_guard(**guard) as write:
        write.settled = True

    await repo.give_back_job(job_id=job.id, attempt=job.attempt, owner="worker")

    [again] = await repo.claim_jobs(lanes=["gpu-marker"], limit=1, owner="other", lease_seconds=60)
    assert again.id == job.id


async def test_the_recorded_chunk_removal_waits_for_the_jobs_last_write(queue, postgres_store):
    """Nothing runs after it: a chunk that landed later would stay in search for good."""
    repo, job, guard = await _claimed_guard(queue, postgres_store)
    await _leave_a_write_without_an_answer(repo, guard)
    await repo.settle_job(job_id=job.id, attempt=job.attempt, owner="worker", status=DocumentStatus.CANCELLED)

    assert await repo.pending_vector_removals() == []
    await _writes_can_no_longer_land(postgres_store)
    assert await repo.pending_vector_removals() == [(job.id, PARTITION, "file")]


async def test_a_deleted_partitions_late_write_is_removed_once_it_landed(queue, postgres_store):
    """Andy's follow-up on #1667: a partition delete doesn't wait, so the write can land after both its passes."""
    repo, job, guard = await _claimed_guard(queue, postgres_store)
    await _leave_a_write_without_an_answer(repo, guard)
    assert await repo.cancel_partition_jobs(PARTITION) == 1
    await postgres_store.partition_repo.delete_partition(PARTITION)
    await _lease_ran_out(postgres_store, job.id)

    await repo.sweep_queue()
    assert await repo.pending_vector_removals() == []

    await _writes_can_no_longer_land(postgres_store)
    await repo.sweep_queue()
    assert await repo.pending_vector_removals() == [(job.id, PARTITION, "file")]


async def test_metadata_changes_and_copies_wait_for_an_ended_jobs_write_and_uploads_dont(queue, postgres_store):
    repo, job, guard = await _claimed_guard(queue, postgres_store)
    await _leave_a_write_without_an_answer(repo, guard)
    await repo.settle_job(job_id=job.id, attempt=job.attempt, owner="worker", status=DocumentStatus.CANCELLED)
    fences = FileFences(postgres_store.file_fence_repo)

    # The sweeper's repair of leftover holds leaves the fence too.
    await repo.sweep_queue()
    with pytest.raises(ConflictError):
        await fences.acquire_for_metadata(partition=PARTITION, file_id="file", holder_id="metadata")
    with pytest.raises(ConflictError):
        await fences.check_free(partition=PARTITION, file_id="file")

    # A new upload's chunks carry its own task id: the late ones are told apart.
    await submit(queue, "two")
    [upload] = await repo.claim_jobs(lanes=["gpu-marker"], limit=1, owner="worker", lease_seconds=60)
    assert upload.id == "two"


async def test_a_replacement_keeps_the_file_until_the_replaced_jobs_write_cant_land(queue, postgres_store):
    """The replace takes the fence of a job back in the queue; the metadata update must still see its write."""
    repo, job, guard = await _claimed_guard(queue, postgres_store)
    await _leave_a_write_without_an_answer(repo, guard)
    await repo.give_back_job(job_id=job.id, attempt=job.attempt, owner="worker")
    await submit(queue, "two", replace=True)
    assert (await repo.get_job(job.id)).status.value == "CANCELLED"
    [replacement] = await repo.claim_jobs(lanes=["gpu-marker"], limit=1, owner="worker", lease_seconds=60)
    await repo.settle_job(
        job_id=replacement.id, attempt=replacement.attempt, owner="worker", status=DocumentStatus.CANCELLED
    )
    fences = FileFences(postgres_store.file_fence_repo)

    await repo.sweep_queue()
    with pytest.raises(ConflictError):
        await fences.acquire_for_metadata(partition=PARTITION, file_id="file", holder_id="metadata")

    await _writes_can_no_longer_land(postgres_store)
    await repo.sweep_queue()
    await fences.acquire_for_metadata(partition=PARTITION, file_id="file", holder_id="metadata")


async def test_an_ended_jobs_fence_goes_with_its_last_write(queue, postgres_store):
    repo, job, guard = await _claimed_guard(queue, postgres_store)
    await _leave_a_write_without_an_answer(repo, guard)
    await repo.settle_job(job_id=job.id, attempt=job.attempt, owner="worker", status=DocumentStatus.CANCELLED)
    assert await postgres_store.file_fence_repo.get(partition=PARTITION, file_id="file") is not None

    await _writes_can_no_longer_land(postgres_store)
    assert (await repo.sweep_queue()).released_fences == 1

    assert await postgres_store.file_fence_repo.get(partition=PARTITION, file_id="file") is None
    assert await _recorded_writes(postgres_store) == 0


async def test_a_vector_write_may_start_on_a_lease_that_ran_out_before_any_reclaim(queue, postgres_store):
    """The token decides, as in a catalog commit: refusing it would fail the file instead of retrying it."""
    repo, job, guard = await _claimed_guard(queue, postgres_store)
    await _lease_ran_out(postgres_store, job.id)

    async with repo.vector_write_guard(**guard) as write:
        # The delete probe still sees the write, whatever the lease says.
        assert await repo.has_running_file_job(PARTITION, "file")
        write.settled = True

    # Once the sweeper has reclaimed the job, the old attempt is refused.
    await repo.sweep_queue()
    assert (await repo.get_job(job.id)).status.value == "QUEUED"
    with pytest.raises(FileFenceLostError):
        async with repo.vector_write_guard(**guard):
            pytest.fail("A reclaimed attempt must not start a vector write.")


@pytest.mark.parametrize(
    "refusal",
    [
        pytest.param("UPDATE jobs SET cancel_requested = true WHERE id = $1", id="cancel-requested"),
        pytest.param("UPDATE jobs SET status = 'QUEUED' WHERE id = $1", id="not-serializing"),
        pytest.param("UPDATE jobs SET lease_owner = 'another-worker' WHERE id = $1", id="owner-changed"),
        pytest.param("UPDATE jobs SET attempt = attempt + 1 WHERE id = $1", id="attempt-changed"),
        pytest.param(
            "UPDATE file_fences SET holder_id = 'another-job' "
            "WHERE holder_id = $1 AND partition_name = 'dispatch' AND file_id = 'file'",
            id="fence-lost",
        ),
        pytest.param("UPDATE file_fences SET holder_kind = 'delete' WHERE holder_id = $1", id="fence-of-another-kind"),
    ],
)
async def test_a_vector_write_is_refused_when_any_one_condition_of_the_live_attempt_fails(
    queue, postgres_store, refusal
):
    """Each condition alone refuses the write, so none can be dropped unnoticed; a refused write leaves no record."""
    repo, job, guard = await _claimed_guard(queue, postgres_store)
    async with repo.vector_write_guard(**guard) as write:
        write.settled = True  # the attempt is live before the change

    await postgres_store.pool.execute(refusal, job.id)

    with pytest.raises(FileFenceLostError):
        async with repo.vector_write_guard(**guard):
            pytest.fail("A write of an attempt that is not the live one must not start.")
    assert await _recorded_writes(postgres_store) == 0


async def test_a_delete_sees_a_write_admitted_just_before_it(queue, postgres_store, monkeypatch):
    """The admission locks the fence and the job: a delete can't take them between its check and its record."""
    repo, _, guard = await _claimed_guard(queue, postgres_store)
    checked, resume = asyncio.Event(), asyncio.Event()
    execute = asyncpg.Connection.execute

    async def pause_before_the_record(self, query, *args, **kwargs):
        if "INSERT INTO queue_vector_writes" in query:
            checked.set()
            await resume.wait()
        return await execute(self, query, *args, **kwargs)

    monkeypatch.setattr(asyncpg.Connection, "execute", pause_before_the_record)
    admission = asyncio.create_task(_leave_a_write_without_an_answer(repo, guard))
    cancel = None
    try:
        await asyncio.wait_for(checked.wait(), 3)
        cancel = asyncio.create_task(repo.cancel_file_jobs(PARTITION, "file", delete_holder_id="delete"))
        await asyncio.sleep(0.3)
        assert not cancel.done()
        resume.set()
        await asyncio.wait_for(asyncio.gather(admission, cancel), 3)
    finally:
        resume.set()
        await asyncio.gather(*(task for task in (admission, cancel) if task), return_exceptions=True)

    assert await _recorded_writes(postgres_store) == 1
    assert await repo.has_running_file_job(PARTITION, "file")


@pytest.mark.parametrize("repeatable_read", [False, True], ids=["server-default", "repeatable-read-default"])
async def test_an_admission_waits_for_a_partition_delete_instead_of_deadlocking_with_it(
    queue, postgres_store, test_rdb_config, monkeypatch, repeatable_read
):
    """The delete holds the job and still needs the fence: an admission holding the fence would never let it."""
    from services.persistence import partition_repo

    repo, _, guard = await _claimed_guard(queue, postgres_store)
    cancel_jobs = partition_repo.cancel_queue_jobs_on
    holder, resume = asyncio.get_running_loop().create_future(), asyncio.Event()

    async def pause_once_the_jobs_are_locked(conn, **kwargs):
        await cancel_jobs(conn, **kwargs)
        holder.set_result(conn)
        await resume.wait()

    monkeypatch.setattr(partition_repo, "cancel_queue_jobs_on", pause_once_the_jobs_are_locked)
    async with AsyncExitStack() as stack:
        if repeatable_read:
            repo = await stack.enter_async_context(_repeatable_read_repository(test_rdb_config))
        deletion = asyncio.create_task(postgres_store.partition_repo.delete_partition(PARTITION))
        admission = None
        try:
            conn = await asyncio.wait_for(holder, 5)
            admission = asyncio.create_task(_leave_a_write_without_an_answer(repo, guard))
            await _wait_until_blocked_by(postgres_store, conn)
            resume.set()
            await asyncio.wait_for(deletion, 10)
            with pytest.raises(FileFenceLostError):
                await asyncio.wait_for(admission, 10)
        finally:
            resume.set()
            await asyncio.gather(*(task for task in (deletion, admission) if task), return_exceptions=True)

    assert await _recorded_writes(postgres_store) == 0


async def test_the_sweep_sees_a_write_admitted_during_its_round_under_a_repeatable_read_default(
    queue, postgres_store, test_rdb_config, monkeypatch
):
    repo, job, guard = await _claimed_guard(queue, postgres_store)
    await _lease_ran_out(postgres_store, job.id)
    started, resume = asyncio.Event(), asyncio.Event()
    fetchval = asyncpg.Connection.fetchval

    async def pause_after_the_first_statement(self, query, *args, **kwargs):
        result = await fetchval(self, query, *args, **kwargs)
        if "pg_try_advisory_xact_lock" in query and not started.is_set():
            started.set()
            await resume.wait()
        return result

    monkeypatch.setattr(asyncpg.Connection, "fetchval", pause_after_the_first_statement)
    async with _repeatable_read_repository(test_rdb_config) as rr_repo:
        sweep = asyncio.create_task(rr_repo.sweep_queue())
        try:
            await asyncio.wait_for(started.wait(), 5)
            await _leave_a_write_without_an_answer(repo, guard)
        finally:
            resume.set()
        result = await asyncio.wait_for(sweep, 10)

    assert result.lock_acquired
    assert (await repo.get_job(job.id)).status.value == "SERIALIZING"


async def test_a_worker_started_before_the_migration_waits_for_it(queue, postgres_store):
    """The API migrates the database: a job must not fail because its worker was up first."""
    from loguru import logger

    repo, _, guard = await _claimed_guard(queue, postgres_store)
    warnings: list[str] = []
    sink = logger.add(warnings.append, level="WARNING")
    await postgres_store.pool.execute("ALTER TABLE queue_vector_writes RENAME TO not_migrated_yet")
    try:
        with pytest.raises(PostgresUnavailableError):
            async with repo.vector_write_guard(**guard):
                pytest.fail("The write must not be sent without its record.")
        # Nothing was recorded, so there is no record it could fail to update.
        assert not warnings
    finally:
        await postgres_store.pool.execute("ALTER TABLE not_migrated_yet RENAME TO queue_vector_writes")
        logger.remove(sink)


async def test_an_admission_too_old_to_send_its_write_is_checked_again(queue, postgres_store, monkeypatch):
    """A stalled event loop is what #1705 needs: the attempt may be reclaimed by the time it resumes."""
    from services.persistence import job_repo

    repo, job, guard = await _claimed_guard(queue, postgres_store)
    clock = iter([0.0, 100.0, 200.0, 200.1])
    monkeypatch.setattr(job_repo, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    async with repo.vector_write_guard(**guard):
        assert await _recorded_writes(postgres_store) == 1
    assert next(clock, None) is None

    # Reclaimed during the stall: refused, though the first check passed.
    await _writes_can_no_longer_land(postgres_store)

    ticks = iter([0.0, 100.0])

    def reclaimed_meanwhile():
        return next(ticks)

    monkeypatch.setattr(job_repo, "time", SimpleNamespace(monotonic=reclaimed_meanwhile))
    fetchval, checks = asyncpg.Connection.fetchval, []

    async def reclaim_before_the_second_check(self, query, *args, **kwargs):
        if "FROM file_fences" in query and "FOR SHARE" in query:
            checks.append(query)
            if len(checks) == 2:
                await postgres_store.pool.execute("UPDATE jobs SET status = 'QUEUED' WHERE id = $1", job.id)
        return await fetchval(self, query, *args, **kwargs)

    monkeypatch.setattr(asyncpg.Connection, "fetchval", reclaim_before_the_second_check)
    with pytest.raises(FileFenceLostError):
        async with repo.vector_write_guard(**guard):
            pytest.fail("The write must not be sent on the first check.")
    # Only the first case's own write: this one's first check left no record.
    assert await _recorded_writes(postgres_store) == 1


async def test_an_admission_always_too_old_does_not_charge_the_job(queue, postgres_store, monkeypatch):
    """It leaves no record either: nothing was sent, so the retry and a delete have nothing to wait for."""
    from services.persistence import job_repo

    repo, _, guard = await _claimed_guard(queue, postgres_store)
    monkeypatch.setattr(job_repo, "time", SimpleNamespace(monotonic=itertools.count(0, 100).__next__))

    with pytest.raises(PostgresUnavailableError):
        async with repo.vector_write_guard(**guard):
            pytest.fail("The write must not be sent.")
    assert await _recorded_writes(postgres_store) == 0


def _fail_when_running(monkeypatch, fragment, error=TimeoutError):
    """Make asyncpg fail the statement holding ``fragment``, the session left open."""
    real = asyncpg.Connection.execute

    async def execute(self, query, *args, **kwargs):
        if fragment in query:
            raise error
        return await real(self, query, *args, **kwargs)

    monkeypatch.setattr(asyncpg.Connection, "execute", execute)


async def test_a_finished_vector_write_survives_a_record_that_cannot_be_dropped(queue, postgres_store, monkeypatch):
    """Milvus has acknowledged the write: failing the attempt there would remove its vectors."""
    repo, job, guard = await _claimed_guard(queue, postgres_store)

    _fail_when_running(monkeypatch, "DELETE FROM queue_vector_writes")
    async with repo.vector_write_guard(**guard) as write:
        write.settled = True
    monkeypatch.undo()

    # Left to expire, or dropped once the job completes: every write of a
    # completed job was answered, so nothing waits for it.
    assert await _recorded_writes(postgres_store) == 1
    await repo.settle_job(job_id=job.id, attempt=job.attempt, owner="worker", status=DocumentStatus.COMPLETED)
    assert await _recorded_writes(postgres_store) == 0
    assert await postgres_store.file_fence_repo.get(partition=PARTITION, file_id="file") is None


@pytest.mark.parametrize("settled", [True, False])
async def test_a_failed_vector_write_keeps_its_own_error(queue, postgres_store, monkeypatch, settled):
    """The write's error decides the retry, not the record's; and only an answered write drops its record."""
    repo, _, guard = await _claimed_guard(queue, postgres_store)

    with pytest.raises(ValueError, match="the write failed"):
        async with repo.vector_write_guard(**guard) as write:
            write.settled = settled
            raise ValueError("the write failed")

    assert await _recorded_writes(postgres_store) == (0 if settled else 1)


async def test_a_cancel_during_the_admission_leaves_no_record(queue, postgres_store, monkeypatch):
    """Nothing was sent, so nothing should wait for it."""
    repo, _, guard = await _claimed_guard(queue, postgres_store)
    admit = repo._admit_vector_write

    async def cancelled_once_committed(*args, **kwargs):
        await admit(*args, **kwargs)
        raise asyncio.CancelledError

    monkeypatch.setattr(repo, "_admit_vector_write", cancelled_once_committed)
    with pytest.raises(asyncio.CancelledError):
        async with repo.vector_write_guard(**guard):
            pytest.fail("A cancelled admission must not send its write.")
    assert await _recorded_writes(postgres_store) == 0


async def test_writes_in_flight_hold_no_connection(queue, postgres_store):
    """A guard that kept a connection for as long as Milvus works could starve claims and heartbeats."""
    repo, _, guard = await _claimed_guard(queue, postgres_store)
    pool = postgres_store.pool

    async with AsyncExitStack() as stack:
        for _ in range(pool.get_max_size() + 1):
            await asyncio.wait_for(stack.enter_async_context(repo.vector_write_guard(**guard)), 5)
        assert await _recorded_writes(postgres_store) == pool.get_max_size() + 1


def _time_out_soon(monkeypatch, method, fragment):
    """Give the statement holding ``fragment`` asyncpg's own command timeout, a short one."""
    real = getattr(asyncpg.Connection, method)

    async def call(self, query, *args, **kwargs):
        return await real(self, query, *args, **({**kwargs, "timeout": 0.2} if fragment in query else kwargs))

    monkeypatch.setattr(asyncpg.Connection, method, call)


@pytest.mark.parametrize("step", ["live-check", "record"])
async def test_postgres_too_slow_to_admit_a_vector_write_does_not_charge_the_job(
    queue, postgres_store, monkeypatch, step
):
    """Nothing is known about the attempt, so nothing is written; and it isn't the file's fault."""
    repo, job, guard = await _claimed_guard(queue, postgres_store)
    # One more charged failure would end the job, and its upload with it.
    await postgres_store.pool.execute("UPDATE jobs SET failures = max_attempts - 1 WHERE id = $1", job.id)

    async with postgres_store.pool.acquire() as blocker, blocker.transaction():
        if step == "live-check":
            await blocker.execute("LOCK TABLE file_fences IN ACCESS EXCLUSIVE MODE")
            _time_out_soon(monkeypatch, "fetchval", "FROM file_fences")
        else:
            await blocker.execute("LOCK TABLE queue_vector_writes IN ACCESS EXCLUSIVE MODE")
            _time_out_soon(monkeypatch, "execute", "INSERT INTO queue_vector_writes")
        with pytest.raises(PostgresUnavailableError) as raised:
            async with repo.vector_write_guard(**guard):
                pytest.fail("A write must not start before its attempt is known to be live.")
        monkeypatch.undo()

    outcome = await repo.fail_job(
        job_id=job.id,
        attempt=job.attempt,
        owner="worker",
        error="traceback",
        error_reason="reason",
        failure=classify_failure(raised.value),
    )
    after = await repo.get_job(job.id)
    assert (outcome, after.status.value, after.failures) == ("requeued", "QUEUED", job.max_attempts - 1)
    assert not await repo.has_running_file_job(PARTITION, "file")


async def test_a_retried_delete_takes_over_the_one_that_gave_up_waiting(queue, postgres_store):
    """#1668: once the write can't land any more, the client's retry proceeds; it used to wait for the old lease."""
    dispatcher, _, vectors = queue
    dispatcher._timeout = 0.2
    repo, job, guard = await _claimed_guard(queue, postgres_store)
    # A write that may land long after the delete's own lease.
    await _leave_a_write_without_an_answer(repo, {**guard, "timeout": 600.0})
    with pytest.raises(FileFenceUnavailableError, match="still stopping"):
        await dispatcher.delete_file("file", PARTITION)

    # Nothing but a delete takes the file meanwhile, for as long as the write may land.
    fences = postgres_store.file_fence_repo
    fence = await fences.get_live(partition=PARTITION, file_id="file")
    write_expiry = await postgres_store.pool.fetchval("SELECT expires_at FROM queue_vector_writes")
    assert fence.kind == FileFenceKind.DELETE and fence.expires_at >= write_expiry
    with pytest.raises(ConflictError) as refused:
        await submit(queue, "two", replace=True)
    assert refused.value.code == "DOCUMENT_DELETE_IN_PROGRESS"
    with pytest.raises(ConflictError):
        await FileFences(fences).acquire_for_metadata(partition=PARTITION, file_id="file", holder_id="metadata")

    await _writes_can_no_longer_land(postgres_store)
    await repo.give_back_job(job_id=job.id, attempt=job.attempt, owner="worker")
    await dispatcher.delete_file("file", PARTITION)

    assert vectors.delete_by_filter.await_count == 2
    assert await fences.get(partition=PARTITION, file_id="file") is None


async def test_a_delete_cancelled_while_it_waits_hands_its_fence_to_a_retry(queue, postgres_store):
    dispatcher, _, vectors = queue
    repo, job, _ = await _claimed_guard(queue, postgres_store)
    deletion = asyncio.create_task(dispatcher.delete_file("file", PARTITION))
    async with asyncio.timeout(3):
        while not (await repo.get_job(job.id)).cancel_requested:
            await asyncio.sleep(0.01)
    await asyncio.sleep(0.1)
    deletion.cancel()
    with pytest.raises(asyncio.CancelledError):
        await deletion

    await repo.give_back_job(job_id=job.id, attempt=job.attempt, owner="worker")
    await dispatcher.delete_file("file", PARTITION)
    assert vectors.delete_by_filter.await_count == 2


async def test_a_delete_still_waiting_keeps_the_file_to_itself(queue, postgres_store):
    dispatcher, _, vectors = queue
    repo, job, _ = await _claimed_guard(queue, postgres_store)
    deletion = asyncio.create_task(dispatcher.delete_file("file", PARTITION))
    try:
        async with asyncio.timeout(3):
            while not (await repo.get_job(job.id)).cancel_requested:
                await asyncio.sleep(0.01)
        with pytest.raises(ConflictError) as refused:
            await dispatcher.delete_file("file", PARTITION)
        assert refused.value.code == "DOCUMENT_DELETE_IN_PROGRESS"
        await repo.give_back_job(job_id=job.id, attempt=job.attempt, owner="worker")
        await asyncio.wait_for(deletion, 3)
    finally:
        deletion.cancel()
        await asyncio.gather(deletion, return_exceptions=True)
    assert vectors.delete_by_filter.await_count == 2


async def test_a_delete_that_failed_on_storage_is_not_handed_over(queue, postgres_store):
    """Its deletion may still land: a retry that ended first would leave the next upload's chunks to it."""
    dispatcher, _, _ = queue
    await submit(queue)
    repo = postgres_store.job_repo
    fences = postgres_store.file_fence_repo
    held = {}

    async def lose_the_database(**_):
        fence = await fences.get(partition=PARTITION, file_id="file")
        held["holder"] = fence.holder_id
        raise FileFenceUnavailableError("file", PARTITION)

    dispatcher._delete_storage = lose_the_database
    with pytest.raises(FileFenceUnavailableError):
        await dispatcher.delete_file("file", PARTITION)

    assert (await fences.get(partition=PARTITION, file_id="file")).holder_id == held["holder"]
    with pytest.raises(ConflictError):
        await repo.cancel_file_jobs(PARTITION, "file", delete_holder_id="retry")


@pytest.mark.parametrize("kind", [FileFenceKind.DELETE, FileFenceKind.METADATA])
async def test_delete_skips_a_new_partitions_fence(queue, postgres_store, monkeypatch, kind):
    dispatcher, _, vectors = queue
    cancel = postgres_store.job_repo.cancel_file_jobs
    fences = postgres_store.file_fence_repo

    async def recreate_after_cancel(partition, file_id, *, delete_holder_id):
        assert await cancel(partition, file_id, delete_holder_id=delete_holder_id) is None
        await postgres_store.partition_repo.create_partition(partition)
        # Match one half of the ownership check at a time.
        await fences.acquire(
            partition=partition,
            file_id=file_id,
            kind=kind,
            ttl_seconds=60,
            holder_id="other-delete" if kind == FileFenceKind.DELETE else delete_holder_id,
        )
        return None

    monkeypatch.setattr(postgres_store.job_repo, "cancel_file_jobs", recreate_after_cancel)
    await dispatcher.delete_file("file", "recreated")
    vectors.delete_by_filter.assert_not_awaited()
    assert await fences.get_live(partition="recreated", file_id="file") is not None


async def test_copy_and_metadata_share_storage_fences(queue, postgres_store):
    dispatcher, _, vectors = queue
    repo = postgres_store.document_repo
    assert await repo.add_file_to_partition("file", PARTITION, file_metadata={"title": "old"})
    vectors.query_chunks_by_filter.return_value = [{"text": "a", "file_id": "file"}]
    await dispatcher.update_file_metadata("file", {"title": "new"}, PARTITION, None)
    assert (await repo.get_file_metadata("file", PARTITION))["title"] == "new"
    await dispatcher.copy_file("file", {"file_id": "copy", "partition": PARTITION}, PARTITION, None)
    assert (await repo.get_file_metadata("copy", PARTITION))["title"] == "new"
    await submit(queue, replace=True)
    with pytest.raises(ConflictError):
        await dispatcher.copy_file("file", {"file_id": "refused"}, PARTITION, None)
    vectors.insert_entities.assert_awaited_once()


async def test_client_disconnect_after_commit_keeps_upload(queue, postgres_store, monkeypatch):
    enqueue = postgres_store.job_repo.enqueue
    committed = asyncio.Event()
    release = asyncio.Event()

    async def delayed(*args, **kwargs):
        result = await enqueue(*args, **kwargs)
        committed.set()
        await release.wait()
        return result

    monkeypatch.setattr(postgres_store.job_repo, "enqueue", delayed)
    request = asyncio.create_task(submit(queue, digest="kept"))
    await asyncio.wait_for(committed.wait(), timeout=5)
    request.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError) as err:
        await request
    assert indexing_worker_may_be_running(err.value)
    assert await queue[0].get_task_state("one") == "QUEUED"


async def test_dependency_wait_is_public_only_while_queued(queue, postgres_store):
    _, user, _ = queue
    repo = postgres_store.job_repo
    service = JobService(None, job_repo=repo)
    await submit(queue)
    initial = await service.get_task_details("one")
    assert initial["first_failed_at"] is None and initial["error_code"] is None
    claim = {"lanes": ["gpu-marker"], "limit": 1, "owner": "worker", "lease_seconds": 60}
    [job] = await repo.claim_jobs(**claim)
    assert (
        await repo.fail_job(
            job_id=job.id,
            attempt=job.attempt,
            owner=job.lease_owner,
            failure=classify_failure(VDBUnavailableError("internal endpoint")),
            error="internal endpoint",
            error_reason="internal endpoint",
        )
        == "requeued"
    )
    stored = await repo.get_job(job.id)
    expected = {
        **initial,
        "error_code": "dependency_unavailable",
        "first_failed_at": stored.first_failed_at.isoformat(),
    }
    authorized = await service.get_task_details(job.id, require_owner_identity=True)
    assert authorized == expected
    [row] = await service.list_tasks(is_admin=False, user_id=user)
    assert row["details"] == expected
    assert "internal endpoint" not in str(row)
    page = await service.list_tasks(is_admin=True, user_id=None, limit=1)
    assert page["tasks"][0]["details"] == expected
    await postgres_store.pool.execute("UPDATE jobs SET available_at = now() WHERE id = $1", job.id)
    [retry] = await repo.claim_jobs(**claim)
    assert retry.first_failed_at == stored.first_failed_at
    import json

    from api.routers.admin.indexing import get_task_status

    response = await get_task_status(None, job.id, task_details=authorized, service=queue[0])
    payload = json.loads(response.body)
    assert payload["task_state"] == "QUEUED" and payload["details"] == expected
    fresh = await service.get_task_details(job.id)
    response = await get_task_status(None, job.id, task_details=fresh, service=queue[0])
    payload = json.loads(response.body)
    assert payload["task_state"] == "SERIALIZING" and payload["details"] == initial


async def test_concurrent_duplicate_uploads_keep_one_claim_and_slot(queue, postgres_store):
    dispatcher, user, vectors = queue
    other = await _create_user(postgres_store, file_quota=5)
    second = (dispatcher, other, vectors)
    async with asyncio.timeout(10):
        results = await asyncio.gather(
            submit(queue, "one", "first", "same"),
            submit(second, "two", "second", "same"),
            return_exceptions=True,
        )
    (winner,) = [i for i, result in enumerate(results) if isinstance(result, str)]
    rejected = results[1 - winner]
    assert isinstance(rejected, ConflictError) and rejected.code == "DOCUMENT_CONTENT_EXISTS"
    assert await _reservations(postgres_store, (user, other)[winner]) == 1
    assert await _reservations(postgres_store, (user, other)[1 - winner]) == 0
    assert await dispatcher.get_task_state(("one", "two")[1 - winner]) is None
    assert (
        await postgres_store.file_fence_repo.get(partition=PARTITION, file_id=("first", "second")[1 - winner]) is None
    )
    # Expiry alone cannot free a live job's claim. Cancellation must free it.
    await postgres_store.pool.execute("UPDATE file_content_claims SET expires_at = now() - interval '1 day'")
    with pytest.raises(ConflictError, match="already exists"):
        await submit(queue, "third", "third", "same")
    assert await dispatcher.cancel_task(results[winner])
    assert await submit(queue, "third", "third", "same") == "third"


async def test_crossed_replacements_do_not_deadlock(queue, postgres_store, monkeypatch):
    dispatcher, _, vectors = queue
    second = (dispatcher, await _create_user(postgres_store, file_quota=5), vectors)
    await submit(queue, "one", "first", "a")
    await submit(second, "two", "second", "b")

    # Crossed submissions must resolve the conflict before supersession.
    barrier = asyncio.Barrier(2)
    claim = postgres_store.document_repo.claim_content_sha256

    async def synchronized_claim(*args, **kwargs):
        await barrier.wait()
        return await claim(*args, **kwargs)

    monkeypatch.setattr(postgres_store.document_repo, "claim_content_sha256", synchronized_claim)
    async with asyncio.timeout(10):
        results = await asyncio.gather(
            submit(queue, "three", "first", "b", replace=True),
            submit(second, "four", "second", "a", replace=True),
            return_exceptions=True,
        )
    for result in results:
        assert isinstance(result, ConflictError), repr(result)
        assert result.code == "DOCUMENT_CONTENT_EXISTS"
    for task in ("one", "two"):
        assert await dispatcher.get_task_state(task) == "QUEUED"
    for task in ("three", "four"):
        assert await dispatcher.get_task_state(task) is None


async def test_claim_precedes_enqueue_and_is_released_on_rejection(queue, postgres_store, monkeypatch):
    repo = postgres_store.job_repo
    enqueue = repo.enqueue

    async def reject(job, **kwargs):
        # Another connection sees the claim before the job transaction opens.
        assert (
            await postgres_store.pool.fetchval(
                "SELECT claim_token FROM file_content_claims WHERE content_sha256 = 'held'"
            )
            == "job:one"
        )
        assert await repo.get_job(job.id) is None
        raise ConflictError("busy", code="DOCUMENT_INDEXING_IN_PROGRESS")

    monkeypatch.setattr(repo, "enqueue", reject)
    with pytest.raises(ConflictError, match="busy"):
        await submit(queue, digest="held")
    assert await postgres_store.pool.fetchval("SELECT count(*) FROM file_content_claims") == 0
    monkeypatch.setattr(repo, "enqueue", enqueue)
    assert await submit(queue, digest="held") == "one"
    assert await submit(queue, digest="held") == "one"
    with pytest.raises(ConflictError) as err:
        await submit(queue, "retry", digest="held")
    assert err.value.code == "DOCUMENT_INDEXING_IN_PROGRESS"


async def test_lost_commit_response_keeps_the_accepted_jobs_claim(queue, postgres_store, monkeypatch):
    repo = postgres_store.job_repo
    enqueue = repo.enqueue

    async def lost_response(*args, **kwargs):
        await enqueue(*args, **kwargs)
        raise ConnectionError("response lost")

    monkeypatch.setattr(repo, "enqueue", lost_response)
    with pytest.raises(ConnectionError) as err:
        await submit(queue, digest="held")
    assert indexing_worker_may_be_running(err.value)
    assert await postgres_store.pool.fetchval("SELECT claim_token FROM file_content_claims") == "job:one"


async def test_lost_claim_rolls_back_replacement_and_preserves_original(queue, postgres_store, monkeypatch):
    dispatcher, user, _ = queue
    await submit(queue, digest="old")
    repo = postgres_store.job_repo
    enqueue = repo.enqueue

    async def lose_claim(job, **kwargs):
        await postgres_store.pool.execute("DELETE FROM file_content_claims WHERE claim_token = 'job:new'")
        return await enqueue(job, **kwargs)

    monkeypatch.setattr(repo, "enqueue", lose_claim)
    with pytest.raises(ConflictError) as error:
        await submit(queue, "new", digest="new", replace=True)
    assert error.value.code == "DOCUMENT_CONTENT_EXISTS"
    assert await dispatcher.get_task_state("new") is None
    assert await dispatcher.get_task_state("one") == "QUEUED"
    assert await _reservations(postgres_store, user) == 1
    assert await postgres_store.pool.fetchval("SELECT claim_token FROM file_content_claims") == "job:one"
    fence = await postgres_store.file_fence_repo.get_live(partition=PARTITION, file_id="file")
    assert fence.holder_id == "one"


@pytest.mark.parametrize("with_actor", [False, True])
async def test_active_jobs_are_never_truncated_by_history_limit(queue, postgres_store, with_actor, monkeypatch):
    await postgres_store.pool.execute("""
        INSERT INTO jobs (id, partition, status, lane, file_id)
        SELECT i::text, 'dispatch', CASE WHEN i <= 501 THEN 'QUEUED' ELSE 'FAILED' END,
               'gpu-marker', i::text FROM generate_series(1, 1002) i
    """)
    service = JobService(object() if with_actor else None, job_repo=postgres_store.job_repo)
    if with_actor:
        monkeypatch.setattr(service, "_call", AsyncMock(return_value={}))
    for status, expected in [("active", 501), ("queued", 501), (None, 1001), ("failed", 500)]:
        assert len(await service.list_tasks(is_admin=True, user_id=None, task_status=status)) == expected


async def test_abandoned_claim_waits_for_grace_and_inflight_enqueue(queue, postgres_store):
    from services.persistence.queue_locks import lock_enqueue_on

    pool = postgres_store.pool
    await pool.execute("""INSERT INTO file_content_claims (partition_name, content_sha256, file_id, claim_token)
                          VALUES ('dispatch','digest','lost','job:lost')""")
    with pytest.raises(ConflictError):
        await submit(queue, digest="digest")
    await pool.execute("UPDATE file_content_claims SET expires_at = now() + interval '23 hours'")
    async with pool.acquire() as conn, conn.transaction():
        await lock_enqueue_on(conn, "lost")
        with pytest.raises(ConflictError):
            await asyncio.wait_for(submit(queue, digest="digest"), 3)
    await submit(queue, digest="digest")
    assert await pool.fetchval("SELECT claim_token FROM file_content_claims") == "job:one"


async def test_admission_holds_the_enqueue_lock_until_it_ends(postgres_store):
    """The claim commits in its own transaction before the enqueue. The admission's session lock is what stops
    another upload's recovery from deleting that claim meanwhile (#1647 review)."""
    from services.persistence.queue_locks import try_lock_enqueue_on

    pool = postgres_store.pool
    async with postgres_store.job_repo.queue_admission("locked"):
        async with pool.acquire() as other, other.transaction():
            assert not await try_lock_enqueue_on(other, "locked")
    async with pool.acquire() as other, other.transaction():
        assert await try_lock_enqueue_on(other, "locked")


async def test_a_claim_in_flight_survives_another_uploads_recovery(queue, postgres_store):
    """The same, end to end: with an admission open for ``job:lost`` the claim is past the grace window, and a
    second upload of the same content must not take it over (it would double-admit the content)."""
    pool = postgres_store.pool
    await pool.execute("""INSERT INTO file_content_claims (partition_name, content_sha256, file_id, claim_token)
                          VALUES ('dispatch','inflight','lost','job:lost')""")
    await pool.execute("UPDATE file_content_claims SET expires_at = now() + interval '23 hours' WHERE file_id = 'lost'")
    async with postgres_store.job_repo.queue_admission("lost"):
        with pytest.raises(ConflictError):
            await asyncio.wait_for(submit(queue, task="other", file="other", digest="inflight"), 3)
    assert await pool.fetchval("SELECT claim_token FROM file_content_claims WHERE content_sha256 = 'inflight'") == (
        "job:lost"
    )
    await pool.execute("DELETE FROM file_content_claims WHERE content_sha256 = 'inflight'")


async def test_fenced_copy_waits_for_the_catalog_writer(queue, postgres_store):
    """A fenced copy's insert has no visible row to lock yet: the read has to wait on the fence row the writer
    holds, or it reports the copy as not committed and the vectors it wrote are removed (#1647 review)."""
    from core.models.catalog import FileFenceKind

    dispatcher, _, _ = queue
    pool = postgres_store.pool
    await postgres_store.file_fence_repo.acquire(
        partition=PARTITION, file_id="fenced-copy", kind=FileFenceKind.INDEX, holder_id="writer", ttl_seconds=60
    )
    try:
        async with pool.acquire() as writer, writer.transaction():
            await writer.execute(
                "SELECT 1 FROM file_fences WHERE partition_name = $1 AND file_id = 'fenced-copy' FOR UPDATE", PARTITION
            )
            indexed_at = await writer.fetchval(
                "INSERT INTO files (partition_name, file_id) VALUES ($1, 'fenced-copy') RETURNING indexed_at",
                PARTITION,
            )
            recovery = asyncio.create_task(
                dispatcher._copy_committed("fenced-copy", PARTITION, indexed_at, fenced=True)
            )
            async with asyncio.timeout(3):
                while not await pool.fetchval(
                    "SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE $1 = ANY(pg_blocking_pids(pid)))",
                    writer.get_server_pid(),
                ):
                    assert not recovery.done(), "the fenced read did not wait for the writer"
                    await asyncio.sleep(0.01)
        assert await asyncio.wait_for(recovery, 3)
    finally:
        await pool.execute("DELETE FROM files WHERE file_id = 'fenced-copy'")
        await pool.execute("DELETE FROM file_fences WHERE file_id = 'fenced-copy'")


async def test_enqueue_refuses_content_whose_claim_is_not_held(postgres_store):
    """The admission claims the digest before the enqueue, but the enqueue re-checks under its own locks: a job
    whose digest has no claim of its own (or a predecessor's it can inherit) must not be admitted."""
    from core.models.catalog import IndexationJob

    await postgres_store.partition_repo.create_partition(PARTITION)
    user = await _create_user(postgres_store, file_quota=5)
    job = IndexationJob(
        id="unclaimed",
        partition=PARTITION,
        file_id="unclaimed",
        user_id=user,
        lane="gpu-marker",
        object_key="uploads/unclaimed",
        payload={"metadata": {"content_sha256": "no-claim"}},
    )

    with pytest.raises(ConflictError) as raised:
        await postgres_store.job_repo.enqueue(job, default_quota=5)
    assert raised.value.code == "DOCUMENT_CONTENT_EXISTS"
    assert await postgres_store.pool.fetchval("SELECT count(*) FROM jobs WHERE id = 'unclaimed'") == 0


async def test_a_retry_reuses_the_claim_its_first_attempt_committed(queue, postgres_store):
    """The first attempt committed its claim and died before the enqueue. Its retry carries the same job id, so
    the claim is its own: it must be admitted, not refused as a duplicate of itself."""
    pool = postgres_store.pool
    await pool.execute("""INSERT INTO file_content_claims (partition_name, content_sha256, file_id, claim_token)
                          VALUES ('dispatch','retry','retried','job:retried')""")

    assert await submit(queue, task="retried", file="retried", digest="retry") == "retried"
    assert await pool.fetchval("SELECT claim_token FROM file_content_claims WHERE content_sha256 = 'retry'") == (
        "job:retried"
    )


async def test_delete_keeps_the_fence_when_the_drain_read_fails(queue, postgres_store, monkeypatch):
    """A failed `has_running_file_job` means settlement is unconfirmed: the DELETE fence must be left in place
    (as the drain timeout leaves it), not released while a worker's vector batch can still apply (#1647 review)."""
    dispatcher, _, vectors = queue
    await submit(queue, task="drain-read-fails", file="drain-read-fails")
    repo = postgres_store.job_repo
    [job] = await repo.claim_jobs(lanes=["gpu-marker"], limit=1, owner="worker", lease_seconds=60)

    async def failing_read(partition, file_id):
        raise PostgresUnavailableError("database unreachable")

    monkeypatch.setattr(repo, "has_running_file_job", failing_read)
    with pytest.raises(FileFenceUnavailableError, match="still stopping"):
        await dispatcher.delete_file("drain-read-fails", PARTITION)

    fence = await postgres_store.file_fence_repo.get_live(partition=PARTITION, file_id="drain-read-fails")
    assert fence is not None and fence.kind == FileFenceKind.DELETE
    vectors.delete_by_filter.assert_not_awaited()
    # The client's retry takes the fence over at once, its lease still running.
    monkeypatch.undo()
    await repo.give_back_job(job_id=job.id, attempt=job.attempt, owner="worker")
    await dispatcher.delete_file("drain-read-fails", PARTITION)


async def test_delete_raises_when_a_metadata_update_took_the_fence(queue, postgres_store, monkeypatch):
    """The delete's own fence expired and a metadata update holds the file now: the delete must report the fence
    loss (a retryable 409), not return 204 while the file remains (#1647 review)."""
    dispatcher, _, vectors = queue
    await submit(queue, task="fence-taken", file="fence-taken")
    cancel = postgres_store.job_repo.cancel_file_jobs

    async def expire_and_hand_over(*args, **kwargs):
        result = await cancel(*args, **kwargs)
        await postgres_store.pool.execute("UPDATE file_fences SET expires_at = now() - interval '1 second'")
        await postgres_store.file_fence_repo.acquire(
            partition=PARTITION,
            file_id="fence-taken",
            kind=FileFenceKind.METADATA,
            holder_id="metadata",
            ttl_seconds=60,
        )
        return result

    monkeypatch.setattr(postgres_store.job_repo, "cancel_file_jobs", expire_and_hand_over)
    with pytest.raises(FileFenceUnavailableError):
        await dispatcher.delete_file("fence-taken", PARTITION)
    vectors.delete_by_filter.assert_not_awaited()


async def test_delete_losing_ownership_during_drain_leaves_storage_alone(queue, postgres_store, monkeypatch):
    dispatcher, _, vectors = queue

    async def hand_over(partition, file_id):
        await postgres_store.pool.execute("UPDATE file_fences SET expires_at = now() - interval '1 second'")
        await postgres_store.file_fence_repo.acquire(
            partition=partition, file_id=file_id, kind=FileFenceKind.METADATA, holder_id="successor", ttl_seconds=60
        )
        return False

    monkeypatch.setattr(postgres_store.job_repo, "has_running_file_job", hand_over)
    with pytest.raises(FileFenceUnavailableError):
        await dispatcher.delete_file("file", PARTITION)
    vectors.delete_by_filter.assert_not_awaited()
    assert (await postgres_store.file_fence_repo.get_live(partition=PARTITION, file_id="file")).holder_id == "successor"


async def test_delete_raises_when_own_fence_expired(queue, postgres_store, monkeypatch):
    dispatcher, _, vectors = queue
    cancel = postgres_store.job_repo.cancel_file_jobs

    async def expire(*args, **kwargs):
        result = await cancel(*args, **kwargs)
        await postgres_store.pool.execute("UPDATE file_fences SET expires_at = now() - interval '1 second'")
        return result

    monkeypatch.setattr(postgres_store.job_repo, "cancel_file_jobs", expire)
    with pytest.raises(FileFenceUnavailableError):
        await dispatcher.delete_file("file", PARTITION)
    vectors.delete_by_filter.assert_not_awaited()


async def test_identical_retries_serialize_claim_and_enqueue(queue, postgres_store, monkeypatch):
    repo = postgres_store.job_repo
    enqueue = repo.enqueue
    entered, resume = asyncio.Event(), asyncio.Event()

    async def pause_first(*args, **kwargs):
        if not entered.is_set():
            entered.set()
            await resume.wait()
        return await enqueue(*args, **kwargs)

    monkeypatch.setattr(repo, "enqueue", pause_first)
    first = asyncio.create_task(submit(queue, digest="same"))
    second = None
    try:
        await asyncio.wait_for(entered.wait(), 3)
        second = asyncio.create_task(submit(queue, digest="same"))
        resume.set()
        assert await asyncio.wait_for(asyncio.gather(first, second), 3) == ["one", "one"]
    finally:
        resume.set()
        await asyncio.gather(first, *([second] if second is not None else []), return_exceptions=True)
    assert await postgres_store.pool.fetchval("SELECT count(*) FROM jobs") == 1


async def test_rejected_retry_cannot_release_another_admissions_claim(queue, postgres_store, monkeypatch):
    repo = postgres_store.job_repo
    enqueue = repo.enqueue
    entered, resume = asyncio.Event(), asyncio.Event()

    async def pause_valid(job, **kwargs):
        if job.object_key:
            entered.set()
            await resume.wait()
        return await enqueue(job, **kwargs)

    monkeypatch.setattr(repo, "enqueue", pause_valid)
    valid = asyncio.create_task(submit(queue, digest="same"))
    rejected = None
    try:
        await asyncio.wait_for(entered.wait(), 3)
        rejected = asyncio.create_task(submit(queue, digest="same", extra_metadata={"object_key": None}))
        resume.set()
        assert await asyncio.wait_for(valid, 3) == "one"
        with pytest.raises(ValueError, match="object key"):
            await asyncio.wait_for(rejected, 3)
    finally:
        resume.set()
        await asyncio.gather(valid, *([rejected] if rejected is not None else []), return_exceptions=True)
    assert await postgres_store.pool.fetchval("SELECT claim_token FROM file_content_claims") == "job:one"


async def test_delete_timeout_does_not_remove_storage(queue, postgres_store):
    from core.utils.exceptions import ServiceUnavailableError

    dispatcher, _, vectors = queue
    await submit(queue)
    await postgres_store.job_repo.claim_jobs(lanes=["gpu-marker"], limit=1, owner="worker", lease_seconds=60)
    dispatcher._timeout = 0.05
    with pytest.raises(ServiceUnavailableError) as raised:
        await dispatcher.delete_file("file", PARTITION)
    assert raised.value.code == "FILE_FENCE_UNAVAILABLE"
    vectors.delete_by_filter.assert_not_awaited()
    fence = await postgres_store.file_fence_repo.get_live(partition=PARTITION, file_id="file")
    assert fence is not None and fence.kind is FileFenceKind.DELETE


async def test_metadata_patch_refuses_a_catalog_row_without_chunks(queue, postgres_store):
    dispatcher, _, vectors = queue
    repo = postgres_store.document_repo
    await repo.add_file_to_partition("file", PARTITION, file_metadata={"title": "old"})
    vectors.query_chunks_by_filter.return_value = []
    with pytest.raises(ConflictError) as raised:
        await dispatcher.update_file_metadata("file", {"title": "new"}, PARTITION, None)
    assert raised.value.code == "DOCUMENT_CHUNKS_MISSING"
    assert (await repo.get_file_metadata("file", PARTITION))["title"] == "old"


@pytest.mark.parametrize("commit", [True, False])
async def test_catalog_failure_only_restores_uncommitted_metadata(queue, postgres_store, monkeypatch, commit):
    dispatcher, _, vectors = queue
    repo = postgres_store.document_repo
    await repo.add_file_to_partition("file", PARTITION, file_metadata={"title": "old"})
    vectors.query_chunks_by_filter.return_value = [{"file_id": "file", "title": "old"}]
    update = repo.update_file_metadata_in_db

    async def fail(*args):
        if commit:
            await update(*args)
        raise ConnectionError("lost response")

    monkeypatch.setattr(repo, "update_file_metadata_in_db", fail)
    with pytest.raises(ConnectionError, match="lost response"):
        await dispatcher.update_file_metadata("file", {"title": "new"}, PARTITION, None)
    expected = "new" if commit else "old"
    assert vectors.upsert_entities.await_args.args[0][0]["title"] == expected
    assert (await repo.get_file_metadata("file", PARTITION))["title"] == expected


async def test_lost_reply_keeps_repaired_chunks_when_catalog_already_matches(queue, postgres_store, monkeypatch):
    dispatcher, _, vectors = queue
    repo = postgres_store.document_repo
    await repo.add_file_to_partition("file", PARTITION, file_metadata={"title": "current"})
    vectors.query_chunks_by_filter.return_value = [{"file_id": "file", "title": "stale"}]
    update = repo.update_file_metadata_in_db

    async def lose_reply(*args):
        await update(*args)
        raise ConnectionError("lost reply")

    monkeypatch.setattr(repo, "update_file_metadata_in_db", lose_reply)
    with pytest.raises(ConnectionError, match="lost reply"):
        await dispatcher.update_file_metadata("file", {"title": "current"}, PARTITION, None)
    vectors.upsert_entities.assert_awaited_once()
    assert vectors.upsert_entities.await_args.args[0][0]["title"] == "current"


async def test_unfenced_copy_waits_for_an_unconfirmed_insert(queue, postgres_store):
    dispatcher, _, _ = queue
    pool = postgres_store.pool
    async with pool.acquire() as writer, writer.transaction():
        indexed_at = await writer.fetchval(
            "INSERT INTO files (partition_name, file_id) VALUES ($1, 'copy') RETURNING indexed_at", PARTITION
        )
        recovery = asyncio.create_task(dispatcher._copy_committed("copy", PARTITION, indexed_at, fenced=False))
        async with asyncio.timeout(3):
            while not await pool.fetchval(
                "SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE $1 = ANY(pg_blocking_pids(pid)))",
                writer.get_server_pid(),
            ):
                assert not recovery.done()
                await asyncio.sleep(0.01)
    assert await asyncio.wait_for(recovery, 3)


async def test_copy_detects_reverted_edit_during_vector_read(queue, postgres_store):
    dispatcher, _, vectors = queue
    repo = postgres_store.document_repo
    await repo.add_file_to_partition("file", PARTITION, file_metadata={"title": "old"})

    async def read(*args, **kwargs):
        await repo.update_file_metadata_in_db("file", PARTITION, {"title": "temporary"})
        await repo.update_file_metadata_in_db("file", PARTITION, {"title": "old"})
        return [{"file_id": "file", "title": "temporary"}]

    vectors.query_chunks_by_filter.side_effect = read
    with pytest.raises(ConflictError) as raised:
        await dispatcher.copy_file("file", {"file_id": "copy"}, PARTITION, None)
    assert raised.value.code == "DOCUMENT_CHANGED_DURING_COPY"
    vectors.insert_entities.assert_not_awaited()


async def test_cancelled_copy_releases_claim_after_commit(queue, postgres_store, monkeypatch):
    dispatcher, _, vectors = queue
    repo = postgres_store.document_repo
    await repo.add_file_to_partition("file", PARTITION, file_metadata={}, content_sha256="hash")
    claim = repo.claim_content_sha256
    acquired = asyncio.Event()
    resume = asyncio.Event()

    async def pause(**kwargs):
        result = await claim(**kwargs)
        acquired.set()
        await resume.wait()
        return result

    monkeypatch.setattr(repo, "claim_content_sha256", pause)
    await postgres_store.partition_repo.create_partition("target")
    task = asyncio.create_task(
        dispatcher.copy_file("file", {"file_id": "copy", "partition": "target"}, PARTITION, None, deduplicate=True)
    )
    await asyncio.wait_for(acquired.wait(), 3)
    task.cancel()
    resume.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await postgres_store.pool.fetchval("SELECT count(*) FROM file_content_claims") == 0
    vectors.insert_entities.assert_not_awaited()


@pytest.mark.parametrize("fail_copy", [True, False])
async def test_release_failure_preserves_copy_outcome(queue, postgres_store, monkeypatch, fail_copy):
    dispatcher, _, vectors = queue
    repo = postgres_store.document_repo
    await repo.add_file_to_partition("file", PARTITION, file_metadata={}, content_sha256="hash")
    await postgres_store.partition_repo.create_partition("target")
    vectors.query_chunks_by_filter.return_value = [{"file_id": "file", "text": "content"}]
    release = AsyncMock(side_effect=ConnectionError("release failed"))
    monkeypatch.setattr(repo, "release_content_sha256_claim", release)
    copy = dispatcher.copy_file("file", {"file_id": "copy", "partition": "target"}, PARTITION, None, deduplicate=True)
    if fail_copy:
        vectors.insert_entities.side_effect = RuntimeError("insert failed")
        with pytest.raises(RuntimeError, match="insert failed"):
            await copy
    else:
        await copy
        assert await repo.get_file_metadata("copy", "target") is not None
    release.assert_awaited_once()
