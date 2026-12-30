"""Races between file operations, through the dispatcher and a real Postgres (#1430).

The worker is a stub: the tests play its catalog write by hand, with the
holder the dispatcher handed it.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio
from core.models.catalog import FileFenceKind
from core.utils.exceptions import ConflictError, FileFenceLostError, PartitionNotFoundError
from core.utils.object_keys import new_upload_id, upload_key
from services.workers.dispatcher import WorkerDispatcher

from .test_file_quota_reservations import _create_user, _file_count, _reservations

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="session")]

PARTITION = "fenced-dispatch"
FILE_ID = "doc-1"


@pytest_asyncio.fixture(loop_scope="session")
async def store(postgres_store):
    await postgres_store.partition_repo.create_partition(PARTITION)
    return postgres_store


def _remote_mock(return_value: Any = None) -> MagicMock:
    method = MagicMock()
    method.remote = AsyncMock(return_value=return_value)
    return method


def _dispatcher(store, *, tsm: MagicMock | None = None, fences: bool = True) -> tuple[WorkerDispatcher, MagicMock]:
    if tsm is None:
        tsm = MagicMock()
        tsm.set_queued_details_v2 = _remote_mock({"accepted": True, "reason": None, "existing_task_id": None})
        tsm.begin_worker_submission = _remote_mock(True)
        tsm.get_matching_active_task_refs_v2 = _remote_mock({})
        tsm.begin_file_delete = _remote_mock()
        tsm.renew_file_delete = _remote_mock(True)
        tsm.end_file_delete = _remote_mock()
    pool = MagicMock()
    pool.submit = _remote_mock([object()])
    tracker = MagicMock()
    tracker.track.remote.return_value = object()
    vector_store = MagicMock()
    vector_store.collection_exists = AsyncMock(return_value=True)
    vector_store.delete_by_filter = AsyncMock(return_value=0)
    dispatcher = WorkerDispatcher(
        pool=pool,
        task_state_manager=tsm,
        completion_tracker=tracker,
        vector_store=vector_store,
        document_repo=store.document_repo,
        workspace_repo=store.workspace_repo,
        collection="default",
        file_fence_repo=store.file_fence_repo if fences else None,
        timeout=5.0,
    )
    return dispatcher, pool


async def _upload(dispatcher: WorkerDispatcher, *, replace: bool) -> str:
    return await dispatcher.dispatch_indexing(
        path="/data/doc.txt",
        metadata={"file_id": FILE_ID, "filename": "doc.txt"},
        partition=PARTITION,
        user=None,
        workspace_ids=None,
        replace=replace,
    )


async def _commit_as_worker(store, holder_id: str) -> bool:
    return await store.document_repo.add_file_to_partition(
        file_id=FILE_ID, partition=PARTITION, fence_holder_id=holder_id
    )


async def _file_row(store) -> bool:
    return bool(
        await store.pool.fetchval(
            "SELECT 1 FROM files WHERE partition_name = $1 AND file_id = $2",
            PARTITION,
            FILE_ID,
        )
    )


async def test_a_second_replace_of_a_file_being_replaced_is_refused(store):
    first, _ = _dispatcher(store)
    second, second_pool = _dispatcher(store)
    task_id = await _upload(first, replace=True)

    with pytest.raises(ConflictError) as caught:
        await _upload(second, replace=True)

    assert caught.value.code == "DOCUMENT_INDEXING_IN_PROGRESS"
    assert caught.value.extra["existing_task_id"] == task_id
    second_pool.submit.remote.assert_not_awaited()


async def test_a_file_deleted_while_it_was_indexing_is_not_written_back(store):
    dispatcher, pool = _dispatcher(store)
    task_id = await _upload(dispatcher, replace=False)
    holder = pool.submit.remote.call_args.kwargs["fence_holder_id"]

    await dispatcher.delete_file(FILE_ID, PARTITION)

    with pytest.raises(FileFenceLostError):
        await _commit_as_worker(store, holder)
    assert holder == task_id
    assert not await _file_row(store)
    assert await store.file_fence_repo.get(partition=PARTITION, file_id=FILE_ID) is None


@pytest.mark.parametrize("replace", [False, True])
async def test_an_upload_or_a_replace_during_a_delete_is_refused(store, replace):
    delete_started = asyncio.Event()
    finish_delete = asyncio.Event()
    deleting, _ = _dispatcher(store)

    async def slow_delete(**_kwargs: Any) -> dict:
        delete_started.set()
        await finish_delete.wait()
        return {}

    # Parked once it holds the fence, while it cancels the file's tasks.
    deleting._tsm.get_matching_active_task_refs_v2.remote.side_effect = slow_delete
    delete = asyncio.create_task(deleting.delete_file(FILE_ID, PARTITION))
    await asyncio.wait_for(delete_started.wait(), timeout=5)
    uploading, uploading_pool = _dispatcher(store)

    try:
        with pytest.raises(ConflictError) as caught:
            await _upload(uploading, replace=replace)
    finally:
        finish_delete.set()
        await delete

    assert caught.value.code == "DOCUMENT_DELETE_IN_PROGRESS"
    uploading_pool.submit.remote.assert_not_awaited()


@pytest.mark.parametrize("kind", [FileFenceKind.INDEX, FileFenceKind.DELETE])
async def test_an_upload_takes_the_file_once_a_dead_holders_lease_ends(store, kind):
    # A process that dies stops renewing its fence: the lease runs out (0 s here).
    await store.file_fence_repo.acquire(
        partition=PARTITION, file_id=FILE_ID, kind=kind, holder_id="dead-holder", ttl_seconds=0
    )
    dispatcher, pool = _dispatcher(store)

    task_id = await _upload(dispatcher, replace=False)

    pool.submit.remote.assert_awaited_once()
    # Were the dead holder to come back, it could no longer write.
    with pytest.raises(FileFenceLostError):
        await _commit_as_worker(store, "dead-holder")
    assert await _commit_as_worker(store, task_id) is True


async def test_a_file_is_free_again_once_the_worker_releases_it(store):
    dispatcher, pool = _dispatcher(store)
    await _upload(dispatcher, replace=False)
    holder = pool.submit.remote.call_args.kwargs["fence_holder_id"]
    assert await _commit_as_worker(store, holder) is True
    await store.file_fence_repo.release(partition=PARTITION, file_id=FILE_ID, holder_id=holder)

    again, _ = _dispatcher(store)
    await _upload(again, replace=True)


async def test_a_replace_whose_file_is_deleted_and_recreated_after_its_read_writes_nothing(store, monkeypatch):
    """The delete takes the replace's fence: the deleted row's metadata can't reach the new file."""
    await store.document_repo.add_file_to_partition(
        file_id=FILE_ID,
        partition=PARTITION,
        file_metadata={"file_id": FILE_ID, "title": "Annual report", "relationship_id": "thread-7"},
        relationship_id="thread-7",
    )
    replacing, replace_pool = _dispatcher(store)
    recreating, recreate_pool = _dispatcher(store)
    read = store.document_repo.get_file_metadata

    async def read_then_delete_and_recreate(file_id: str, partition: str) -> dict | None:
        stored = await read(file_id, partition)
        await replacing.delete_file(file_id, partition)
        await recreating.dispatch_indexing(
            path="/data/doc.txt",
            metadata={"file_id": FILE_ID, "filename": "doc.txt"},
            partition=PARTITION,
            user=None,
            workspace_ids=None,
            replace=False,
        )
        holder = recreate_pool.submit.remote.call_args.kwargs["fence_holder_id"]
        assert await store.document_repo.add_file_to_partition(
            file_id=FILE_ID, partition=PARTITION, file_metadata={"file_id": FILE_ID}, fence_holder_id=holder
        )
        await store.file_fence_repo.release(partition=PARTITION, file_id=FILE_ID, holder_id=holder)
        return stored

    monkeypatch.setattr(store.document_repo, "get_file_metadata", read_then_delete_and_recreate)
    await _upload(replacing, replace=True)
    submitted = replace_pool.submit.remote.call_args.kwargs

    assert submitted["metadata"]["relationship_id"] == "thread-7"
    with pytest.raises(FileFenceLostError):
        await store.document_repo.update_file_in_partition(
            file_id=FILE_ID,
            partition=PARTITION,
            file_metadata=submitted["metadata"],
            relationship_id=submitted["metadata"]["relationship_id"],
            fence_holder_id=submitted["fence_holder_id"],
        )
    row = await store.pool.fetchrow(
        "SELECT relationship_id, file_metadata FROM files WHERE partition_name = $1 AND file_id = $2",
        PARTITION,
        FILE_ID,
    )
    assert row["relationship_id"] is None
    assert "relationship_id" not in (row["file_metadata"] or {})


# ── PR 3: metadata update, copy, workspace delete ────────────────────


def _with_chunks(dispatcher: WorkerDispatcher, file_id: str) -> MagicMock:
    store = dispatcher._vector_store
    store.query_chunks_by_filter = AsyncMock(return_value=[{"_id": 1, "text": "a", "file_id": file_id}])
    store.upsert_entities = AsyncMock()
    store.insert_entities = AsyncMock()
    return store


async def test_a_metadata_update_during_a_delete_is_refused_and_rewrites_no_chunk(store):
    file_id = "patched-1"
    await store.document_repo.add_file_to_partition(file_id=file_id, partition=PARTITION)
    delete_started = asyncio.Event()
    finish_delete = asyncio.Event()
    deleting, _ = _dispatcher(store)

    async def slow_delete(**_kwargs: Any) -> dict:
        delete_started.set()
        await finish_delete.wait()
        return {}

    deleting._tsm.get_matching_active_task_refs_v2.remote.side_effect = slow_delete
    delete = asyncio.create_task(deleting.delete_file(file_id, PARTITION))
    await asyncio.wait_for(delete_started.wait(), timeout=5)
    patching, _ = _dispatcher(store)
    chunks = _with_chunks(patching, file_id)

    try:
        with pytest.raises(ConflictError) as caught:
            await patching.update_file_metadata(file_id, {"title": "new"}, PARTITION, None)
    finally:
        finish_delete.set()
        await delete

    assert caught.value.code == "DOCUMENT_DELETE_IN_PROGRESS"
    chunks.upsert_entities.assert_not_awaited()


async def test_a_delete_during_a_metadata_update_waits_for_it(store):
    file_id = "patched-2"
    await store.document_repo.add_file_to_partition(file_id=file_id, partition=PARTITION)
    patching, _ = _dispatcher(store)
    chunks = _with_chunks(patching, file_id)
    upsert_started = asyncio.Event()
    finish_upsert = asyncio.Event()
    order: list[str] = []

    async def slow_upsert(*_args: Any, **_kwargs: Any) -> None:
        upsert_started.set()
        await finish_upsert.wait()
        order.append("chunks rewritten")

    chunks.upsert_entities.side_effect = slow_upsert
    patch = asyncio.create_task(patching.update_file_metadata(file_id, {"title": "new"}, PARTITION, None))
    await asyncio.wait_for(upsert_started.wait(), timeout=5)
    deleting, _ = _dispatcher(store)
    deleting._vector_store.delete_by_filter.side_effect = lambda *_a, **_k: order.append("chunks deleted") or 0

    delete = asyncio.create_task(deleting.delete_file(file_id, PARTITION))
    await asyncio.sleep(0.5)
    assert order == []
    finish_upsert.set()
    await asyncio.wait_for(asyncio.gather(patch, delete), timeout=10)

    assert order[0] == "chunks rewritten"
    assert "chunks deleted" in order


async def test_a_copy_of_a_file_being_replaced_is_refused(store):
    await store.document_repo.add_file_to_partition(file_id=FILE_ID, partition=PARTITION)
    replacing, _ = _dispatcher(store)
    await _upload(replacing, replace=True)
    copying, _ = _dispatcher(store)
    chunks = _with_chunks(copying, FILE_ID)

    with pytest.raises(ConflictError) as caught:
        await copying.copy_file(FILE_ID, {"file_id": "copy-1", "partition": PARTITION}, PARTITION, None)

    assert caught.value.code == "DOCUMENT_INDEXING_IN_PROGRESS"
    chunks.insert_entities.assert_not_awaited()
    assert await store.file_fence_repo.get(partition=PARTITION, file_id="copy-1") is None


async def _source_held_by(store, *, lane: str | None, status: str, expired: bool) -> str:
    """The copy's source, cataloged, with an INDEX fence held by a job in *status*."""
    await store.document_repo.add_file_to_partition(file_id=FILE_ID, partition=PARTITION)
    holder = f"holder-{uuid.uuid4().hex[:8]}"
    await store.pool.execute(
        """
        INSERT INTO jobs (id, partition, file_id, status, lane, object_key)
        VALUES ($1, $2, $3, $4, $5, $6)
        """,
        holder,
        PARTITION,
        FILE_ID,
        status,
        lane,
        upload_key(new_upload_id(), ".pdf") if lane else None,
    )
    await store.pool.execute(
        """
        INSERT INTO file_fences (partition_name, file_id, holder_kind, holder_id, expires_at)
        VALUES ($1, $2, 'index', $3, now() + make_interval(secs => $4))
        """,
        PARTITION,
        FILE_ID,
        holder,
        -60.0 if expired else 600.0,
    )
    return holder


async def _copy_with_a_reserved_slot(store) -> tuple[ConflictError | None, MagicMock, int]:
    """Copy FILE_ID to ``copy-1`` as the copy route does, slot reserved and released after."""
    user_id = await _create_user(store, file_quota=5)
    reservation = f"copy-{uuid.uuid4().hex[:8]}"
    await store.user_repo.try_reserve_file_slot(user_id, reservation, default_quota=-1)
    copying, _ = _dispatcher(store)
    chunks = _with_chunks(copying, FILE_ID)
    refusal = None
    try:
        await copying.copy_file(
            FILE_ID,
            {"file_id": "copy-1", "partition": PARTITION},
            PARTITION,
            {"id": user_id},
            quota_reservation_id=reservation,
        )
    except ConflictError as exc:
        refusal = exc
    # The route's teardown: a no-op once the copy's insert consumed the slot.
    await store.user_repo.release_file_slot(reservation)
    return refusal, chunks, user_id


@pytest.mark.parametrize("status", ["QUEUED", "SERIALIZING"])
async def test_a_copy_of_a_file_an_unfinished_queue_job_holds_is_refused_once_its_lease_ends(store, status):
    # A queued job renews nothing while it waits for a worker: its fence holds
    # on its job, not on its lease, for a copy as for any acquire.
    holder = await _source_held_by(store, lane="cpu", status=status, expired=True)

    refusal, chunks, user_id = await _copy_with_a_reserved_slot(store)

    assert refusal is not None
    assert (refusal.code, refusal.extra) == ("DOCUMENT_INDEXING_IN_PROGRESS", {"existing_task_id": holder})
    chunks.insert_entities.assert_not_awaited()
    assert not await store.pool.fetchval(
        "SELECT 1 FROM files WHERE partition_name = $1 AND file_id = 'copy-1'", PARTITION
    )
    assert await store.file_fence_repo.get(partition=PARTITION, file_id="copy-1") is None
    assert await _reservations(store, user_id) == 0
    assert await _file_count(store, user_id) == 0


@pytest.mark.parametrize(
    ("lane", "status", "expired", "refused"),
    [
        pytest.param(None, "SERIALIZING", True, False, id="expired-ray-holder"),
        pytest.param("cpu", "COMPLETED", True, False, id="expired-completed-queue-job"),
        pytest.param("cpu", "FAILED", True, False, id="expired-failed-queue-job"),
        pytest.param("cpu", "CANCELLED", True, False, id="expired-cancelled-queue-job"),
        pytest.param(None, "SERIALIZING", False, True, id="live-ray-holder"),
        pytest.param("cpu", "COMPLETED", False, True, id="live-completed-queue-job"),
        pytest.param("cpu", "QUEUED", False, True, id="live-queued-queue-job"),
    ],
)
async def test_a_copy_goes_ahead_once_no_holder_can_still_write(store, lane, status, expired, refused):
    await _source_held_by(store, lane=lane, status=status, expired=expired)

    refusal, chunks, user_id = await _copy_with_a_reserved_slot(store)

    assert (refusal is not None) == refused
    assert chunks.insert_entities.await_count == (0 if refused else 1)
    assert bool(
        await store.pool.fetchval("SELECT 1 FROM files WHERE partition_name = $1 AND file_id = 'copy-1'", PARTITION)
    ) == (not refused)
    assert await store.file_fence_repo.get(partition=PARTITION, file_id="copy-1") is None
    assert await _reservations(store, user_id) == 0
    assert await _file_count(store, user_id) == (0 if refused else 1)


@pytest.mark.parametrize(
    ("fences", "refusal"),
    [(False, PartitionNotFoundError), (True, FileFenceLostError)],
    ids=["ray", "postgres"],
)
async def test_a_copy_into_a_partition_deleted_meanwhile_does_not_create_it_again(store, fences, refusal):
    source_id = f"copy-source-{fences}"
    target = f"copy-target-{fences}"
    await store.document_repo.add_file_to_partition(file_id=source_id, partition=PARTITION)
    await store.partition_repo.create_partition(target)
    user = {"id": await _create_user(store)}
    copying, _ = _dispatcher(store, fences=fences)
    chunks = _with_chunks(copying, source_id)

    async def delete_target(*_args: Any, **_kwargs: Any) -> None:
        await store.pool.execute("DELETE FROM partitions WHERE partition = $1", target)

    chunks.insert_entities.side_effect = delete_target

    with pytest.raises(refusal):
        await copying.copy_file(source_id, {"file_id": "copy-1", "partition": target}, PARTITION, user)

    assert await store.pool.fetchval("SELECT 1 FROM partitions WHERE partition = $1", target) is None
    assert chunks.delete_by_filter.await_args.args[0]["file_id"] == "copy-1"


async def test_a_workspace_delete_during_a_replace_leaves_the_replace_nothing_to_commit(store):
    from services.orchestrators.workspace_service import WorkspaceService

    file_id = "orphaned-1"
    await store.workspace_repo.create_workspace_legacy("ws-1", PARTITION, None)
    await store.document_repo.add_file_to_partition(file_id=file_id, partition=PARTITION, independently_indexed=False)
    await store.workspace_repo.add_files_to_workspace(PARTITION, "ws-1", [file_id])
    replacing, pool = _dispatcher(store)
    await replacing.dispatch_indexing(
        path="/data/doc.txt",
        metadata={"file_id": file_id, "filename": "doc.txt"},
        partition=PARTITION,
        user=None,
        workspace_ids=None,
        replace=True,
    )
    holder = pool.submit.remote.call_args.kwargs["fence_holder_id"]
    vectors = MagicMock()
    vectors.query_ids_by_filter = AsyncMock(return_value=[])
    vectors.delete = AsyncMock(return_value=0)
    workspaces = WorkspaceService(
        workspace_repo=store.workspace_repo,
        document_repo=store.document_repo,
        vector_store=vectors,
        collection="default",
        file_fence_repo=store.file_fence_repo,
    )

    out = await workspaces.delete_workspace(PARTITION, "ws-1")

    assert out["orphaned_files_deleted"] == 1
    with pytest.raises(FileFenceLostError):
        await store.document_repo.update_file_in_partition(
            file_id=file_id, partition=PARTITION, chunk_count=1, fence_holder_id=holder
        )
    assert not await store.pool.fetchval(
        "SELECT 1 FROM files WHERE partition_name = $1 AND file_id = $2", PARTITION, file_id
    )
