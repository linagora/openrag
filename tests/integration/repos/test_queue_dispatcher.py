"""Queue admission, file operations and task reads against PostgreSQL without actors."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from core.models.catalog import FileFenceKind
from core.utils.exceptions import ConflictError, VDBUnavailableError, indexing_worker_may_be_running
from core.utils.failure_kind import classify_failure
from cryptography.fernet import Fernet
from services.orchestrators.job_service import JobService
from services.workers.queue_dispatcher import QueueDispatcher

from .test_file_quota_reservations import _create_user, _file_count, _reservations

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


async def submit(queue, task="one", file="file", digest=None, **options):
    dispatcher, user, _ = queue
    return await dispatcher.dispatch_indexing(
        task_id=task,
        partition=PARTITION,
        path=f"/data/{task}",
        user={"id": user, "password": "private"},
        metadata={"file_id": file, "filename": "doc.pdf", "object_key": f"uploads/{task}", "content_sha256": digest},
        workspace_ids=["workspace"],
        replace=options.pop("replace", False),
        indexation_config={"parsing_strategy": "marker"},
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
    await submit(queue, "new", digest="old", replace=True)
    assert await dispatcher.get_task_error_reason("one") == "superseded"
    assert await dispatcher.cancel_task("new")
    assert not await dispatcher.cancel_task("new")
    assert await submit(queue, "again", digest="old") == "again"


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
    await postgres_store.job_repo.claim_jobs(lanes=["gpu-marker"], limit=1, owner="worker", lease_seconds=60)
    await submit(queue, "waiting", replace=True)
    await dispatcher.delete_file("file", PARTITION)
    assert await dispatcher.get_task_state("waiting") == "CANCELLED"
    assert (await postgres_store.job_repo.get_job("one")).cancel_requested
    assert await postgres_store.file_fence_repo.get(partition=PARTITION, file_id="file") is None
    assert vectors.delete_by_filter.await_count == 2
    await dispatcher.delete_file("file", "missing")
    assert vectors.delete_by_filter.await_count == 2


@pytest.mark.parametrize("kind", [FileFenceKind.DELETE, FileFenceKind.METADATA])
async def test_delete_skips_a_new_partitions_fence(queue, postgres_store, monkeypatch, kind):
    dispatcher, _, vectors = queue
    cancel = postgres_store.job_repo.cancel_file_jobs
    fences = postgres_store.file_fence_repo

    async def recreate_after_cancel(partition, file_id, *, delete_holder_id):
        assert await cancel(partition, file_id, delete_holder_id=delete_holder_id) == 0
        await postgres_store.partition_repo.create_partition(partition)
        # Match one half of the ownership check at a time.
        await fences.acquire(
            partition=partition,
            file_id=file_id,
            kind=kind,
            ttl_seconds=60,
            holder_id="other-delete" if kind == FileFenceKind.DELETE else delete_holder_id,
        )
        return 0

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
    assert await service.get_task_details(job.id, require_owner_identity=True) == expected
    [row] = await service.list_tasks(is_admin=False, user_id=user)
    assert row["details"] == expected
    assert "internal endpoint" not in str(row)
    page = await service.list_tasks(is_admin=True, user_id=None, limit=1)
    assert page["tasks"][0]["details"] == expected
    await postgres_store.pool.execute("UPDATE jobs SET available_at = now() WHERE id = $1", job.id)
    [retry] = await repo.claim_jobs(**claim)
    assert retry.first_failed_at == stored.first_failed_at
    assert await service.get_task_details(job.id) == initial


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
