from __future__ import annotations

import asyncio
import inspect
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, call, patch

import asyncpg
import pytest
from core.utils import object_keys
from core.utils.exceptions import (
    CatalogWriteNotStartedError,
    ConflictError,
    DocumentNotFoundError,
    FileFenceLostError,
    InvalidObjectKeyError,
    ObjectStoreError,
    OpenRAGError,
    ServiceUnavailableError,
    VDBInsertError,
)
from ray.exceptions import ActorUnavailableError
from services.storage.fs_object_store import FsObjectStore
from services.workers.task_state import PENDING_TASK_DETAILS, SUBMITTED_TASK_WITHOUT_REF


def _remote_mock(return_value: Any = None) -> MagicMock:
    method = MagicMock()
    method.remote = AsyncMock(return_value=return_value)
    return method


def _queue_admitted() -> dict[str, Any]:
    return {"accepted": True, "reason": None, "existing_task_id": None}


def _queue_refused(reason: str, existing_task_id: str | None = None) -> dict[str, Any]:
    return {"accepted": False, "reason": reason, "existing_task_id": existing_task_id}


def _pool_with_ref(ref: object) -> MagicMock:
    pool = MagicMock()
    # IndexerPool is a Ray actor; submit.remote() picks the least-loaded worker
    # and returns its ObjectRef wrapped in a one-element list (the dispatcher
    # awaits the call and takes element 0).
    pool.submit = _remote_mock([ref])
    return pool


# A delete budget no runner stall can use up before the check a test is about.
# With 0.01 s, a slow CI runner timed out the first task-state lookup instead.
_DELETE_BUDGET = 5.0


def _straight_to_final_check():
    """A wait interval above the budget sends the delete's first pass straight to
    its final check, so a test given ``_DELETE_BUDGET`` doesn't wait it out."""
    return patch("services.workers.task_cancellation._REF_WAIT_INTERVAL", 999)


def _settled_ref() -> asyncio.Future[None]:
    ref = asyncio.get_running_loop().create_future()
    ref.set_result(None)
    return ref


def _vector_store() -> MagicMock:
    store = MagicMock()
    store.query_ids_by_filter = AsyncMock(return_value=["1", "2"])
    store.query_chunks_by_filter = AsyncMock(
        return_value=[
            {
                "_id": 1,
                "text": "hello",
                "vector": [0.1, 0.2],
                "file_id": "file-1",
                "partition": "tenant-a",
                "page": 1,
                "section_id": 11,
                "title": "old",
            }
        ]
    )
    store.delete = AsyncMock()
    store.delete_by_filter = AsyncMock(return_value=2)
    store.collection_exists = AsyncMock(return_value=True)
    store.upsert_entities = AsyncMock()
    store.insert_entities = AsyncMock()
    return store


def _document_repo() -> MagicMock:
    repo = MagicMock()
    repo.claim_content_sha256 = AsyncMock(return_value=None)
    repo.get_recoverable_content_sha256_claim = AsyncMock(return_value=None)
    repo.release_recoverable_content_sha256_claim = AsyncMock(return_value=False)
    repo.renew_content_sha256_claim = AsyncMock(return_value=True)
    repo.release_content_sha256_claim = AsyncMock()
    repo.remove_file_from_partition = AsyncMock()
    repo.get_file_metadata = AsyncMock(
        return_value={
            "file_id": "file-1",
            "partition": "tenant-a",
            "title": "old",
            "indexed_at": "2000-01-01T00:00:00+00:00",
        }
    )
    repo.update_file_metadata_in_db = AsyncMock(return_value=True)
    repo.add_file_to_partition = AsyncMock(return_value=True)
    # A copy's target is new unless a test says otherwise.
    repo.file_exists_in_partition = AsyncMock(return_value=False)
    # The source's hash as the copy reads it again: unchanged since the caller read it.
    repo.get_content_sha256 = AsyncMock(return_value="abc123")
    repo.get_indexation_config = AsyncMock(return_value=None)
    return repo


def _workspace_repo() -> MagicMock:
    repo = MagicMock()
    repo.remove_file_from_all_workspaces = AsyncMock()
    return repo


def _task_state_manager() -> MagicMock:
    tsm = MagicMock()
    tsm.set_state = _remote_mock()
    tsm.set_failed_if_not_cancelled = _remote_mock()
    tsm.set_cancelled_if_active = _remote_mock(True)
    tsm.finish_cancellation = _remote_mock()
    tsm.set_details = _remote_mock()
    tsm.set_object_ref = _remote_mock()
    tsm.get_state = _remote_mock("SERIALIZING")
    tsm.get_error = _remote_mock("traceback")
    tsm.get_details = _remote_mock(None)
    tsm.get_object_ref = _remote_mock({"ref": object()})
    tsm.get_matching_active_task_refs_v2 = _remote_mock({})
    tsm.get_matching_active_task_refs = _remote_mock({})
    tsm.get_content_claim_task_ids = _remote_mock(set())
    tsm.get_active_indexing_task_for_file = _remote_mock(None)
    tsm.get_all_info = None
    tsm.set_queued_details = _remote_mock(True)
    tsm.set_queued_details_v2 = _remote_mock(_queue_admitted())
    tsm.begin_worker_submission = _remote_mock(True)
    tsm.begin_file_delete = _remote_mock()
    tsm.renew_file_delete = _remote_mock(True)
    tsm.end_file_delete = _remote_mock()
    return tsm


def _completion_tracker() -> MagicMock:
    tracker = MagicMock()
    tracker.track.remote.return_value = object()
    return tracker


def test_from_ray_namespace_does_not_require_legacy_indexer_actor() -> None:
    from services.workers.dispatcher import WorkerDispatcher, from_ray_namespace

    tsm = _task_state_manager()
    pool = _pool_with_ref(object())

    def fake_get_actor(name: str, namespace: str):
        assert namespace == "openrag"
        if name == "TaskStateManager":
            return tsm
        if name == "TaskCompletionTracker":
            return _completion_tracker()
        raise AssertionError(f"unexpected eager actor lookup: {name}")

    with (
        patch("ray.get_actor", side_effect=fake_get_actor),
        patch("services.workers.indexer_pool.build_indexer_pool", return_value=pool),
    ):
        dispatcher = from_ray_namespace(
            vector_store=_vector_store(),
            document_repo=_document_repo(),
            workspace_repo=_workspace_repo(),
            collection="default",
        )

    assert isinstance(dispatcher, WorkerDispatcher)


@pytest.mark.asyncio
async def test_job_lookup_maps_actor_submission_failure_to_unavailability() -> None:
    from services.workers.dispatcher import WorkerDispatcher

    tsm = _task_state_manager()
    tsm.get_state.remote = MagicMock(
        side_effect=ActorUnavailableError("actor is restarting", actor_id=None),
    )
    dispatcher = WorkerDispatcher(
        pool=_pool_with_ref(object()),
        task_state_manager=tsm,
        completion_tracker=_completion_tracker(),
        vector_store=_vector_store(),
        document_repo=_document_repo(),
        workspace_repo=_workspace_repo(),
        collection="default",
        timeout=0.01,
    )

    with pytest.raises(ServiceUnavailableError) as caught:
        await dispatcher.get_task_state("task-1")

    assert caught.value.status_code == 503
    assert caught.value.code == "RAY_ACTOR_UNAVAILABLE"


@pytest.mark.asyncio
async def test_dispatch_maps_queued_details_submission_failure_to_unavailability() -> None:
    from services.workers.dispatcher import WorkerDispatcher

    pool = _pool_with_ref(object())
    tsm = _task_state_manager()
    tsm.set_queued_details_v2.remote = MagicMock(
        side_effect=ActorUnavailableError("actor is restarting", actor_id=None),
    )
    dispatcher = WorkerDispatcher(
        pool=pool,
        task_state_manager=tsm,
        completion_tracker=_completion_tracker(),
        vector_store=_vector_store(),
        document_repo=_document_repo(),
        workspace_repo=_workspace_repo(),
        collection="default",
        timeout=0.01,
    )

    with pytest.raises(ServiceUnavailableError) as caught:
        await dispatcher.dispatch_indexing(
            path="/data/report.txt",
            metadata={"file_id": "file-1", "filename": "report.txt"},
            partition="tenant-a",
            user={"id": 42},
            workspace_ids=None,
            replace=False,
        )

    assert caught.value.status_code == 503
    assert caught.value.code == "RAY_ACTOR_UNAVAILABLE"
    pool.submit.remote.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("reject_if_file_active", [True, False])
async def test_queue_registration_warns_when_the_actor_predates_the_admission_fence(
    reject_if_file_active: bool,
) -> None:
    """Against a v1-only actor, admission is unfenced: accepted, and said out loud when it mattered."""
    from services.workers.dispatcher import WorkerDispatcher

    tsm = _task_state_manager()
    tsm._ray_actor_method_names = {"set_queued_details"}
    dispatcher = WorkerDispatcher(
        pool=_pool_with_ref(object()),
        task_state_manager=tsm,
        completion_tracker=_completion_tracker(),
        vector_store=_vector_store(),
        document_repo=_document_repo(),
        workspace_repo=_workspace_repo(),
        collection="default",
        timeout=1,
    )

    with patch("services.workers.dispatcher.logger") as mock_logger:
        admission = await dispatcher._set_queued_details(
            "task-1",
            file_id="file-1",
            partition="tenant-a",
            metadata={},
            user_id=42,
            reject_if_file_active=reject_if_file_active,
        )

    assert admission == _queue_admitted()
    tsm.set_queued_details.remote.assert_called_once()
    tsm.set_queued_details_v2.remote.assert_not_called()
    warning = mock_logger.bind.return_value.warning
    if reject_if_file_active:
        mock_logger.bind.assert_called_once_with(task_id="task-1", file_id="file-1", partition="tenant-a")
        assert "admission fence" in warning.call_args.args[0]
    else:
        warning.assert_not_called()


@pytest.mark.asyncio
async def test_queue_registration_warns_on_the_split_write_fallback() -> None:
    """Neither registration method: state and details go separately, unfenced, and the log says so."""
    from services.workers.dispatcher import WorkerDispatcher

    tsm = _task_state_manager()
    tsm._ray_actor_method_names = {"set_state", "set_details"}
    dispatcher = WorkerDispatcher(
        pool=_pool_with_ref(object()),
        task_state_manager=tsm,
        completion_tracker=_completion_tracker(),
        vector_store=_vector_store(),
        document_repo=_document_repo(),
        workspace_repo=_workspace_repo(),
        collection="default",
        timeout=1,
    )

    with patch("services.workers.dispatcher.logger") as mock_logger:
        admission = await dispatcher._set_queued_details(
            "task-1",
            file_id="file-1",
            partition="tenant-a",
            metadata={},
            user_id=42,
            reject_if_file_active=False,
        )

    assert admission == _queue_admitted()
    tsm.set_state.remote.assert_called_once_with("task-1", "QUEUED")
    tsm.set_details.remote.assert_called_once()
    mock_logger.bind.assert_called_once_with(task_id="task-1", file_id="file-1", partition="tenant-a")
    assert "admission fence" in mock_logger.bind.return_value.warning.call_args.args[0]


@pytest.mark.asyncio
async def test_queue_registration_retries_actor_reconstruction() -> None:
    from services.workers.dispatcher import WorkerDispatcher

    tsm = _task_state_manager()
    tsm.set_queued_details_v2.remote = AsyncMock(
        side_effect=[ActorUnavailableError("actor is restarting", actor_id=None), _queue_admitted()]
    )
    dispatcher = WorkerDispatcher(
        pool=_pool_with_ref(object()),
        task_state_manager=tsm,
        completion_tracker=_completion_tracker(),
        vector_store=_vector_store(),
        document_repo=_document_repo(),
        workspace_repo=_workspace_repo(),
        collection="default",
        timeout=1,
    )

    admission = await dispatcher._set_queued_details(
        "task-1",
        file_id="file-1",
        partition="tenant-a",
        metadata={},
        user_id=42,
    )
    assert admission["accepted"] is True
    assert tsm.set_queued_details_v2.remote.await_count == 2


@pytest.mark.asyncio
async def test_dispatch_indexing_relies_on_pool_worker_registration() -> None:
    from services.workers.dispatcher import WorkerDispatcher

    ref = object()
    pool = _pool_with_ref(ref)
    tsm = _task_state_manager()
    dispatcher = WorkerDispatcher(
        pool=pool,
        task_state_manager=tsm,
        completion_tracker=_completion_tracker(),
        vector_store=_vector_store(),
        document_repo=_document_repo(),
        workspace_repo=_workspace_repo(),
        collection="default",
    )

    with (
        patch("services.workers.dispatcher.uuid") as mock_uuid,
        patch("services.workers.dispatcher._utc_now_iso", return_value="2026-07-20T08:00:00+00:00"),
    ):
        mock_uuid.uuid4.return_value.hex = "task-1"
        task_id = await dispatcher.dispatch_indexing(
            path="/data/report.txt",
            metadata={
                "file_id": "file-1",
                "source": "/data/report.txt",
                "filename": "report.txt",
                "_openrag_job_created_at": "forged-created",
                "_openrag_job_finished_at": "forged-finished",
                "_openrag_job_outcome_pending": True,
            },
            partition="tenant-a",
            user={"id": 42},
            workspace_ids=["ws-1"],
            replace=True,
            indexation_config={"parsing_strategy": "pymupdf"},
            embedder_name="embed-fast",
            callback_url="https://cozy.example.com/callback",
            callback_token="jwt-token",
            require_existing_partition=True,
        )

    assert task_id == "task-1"
    tsm.set_queued_details_v2.remote.assert_called_once_with(
        "task-1",
        file_id="file-1",
        partition="tenant-a",
        metadata={
            "filename": "report.txt",
            "_openrag_job_created_at": "2026-07-20T08:00:00+00:00",
        },
        user_id=42,
        # replace=True: re-indexing an existing file is not a duplicate submission.
        reject_if_file_active=False,
    )
    tsm.set_state.remote.assert_not_called()
    tsm.set_details.remote.assert_not_called()
    sent = {
        "file_id": "file-1",
        "source": "/data/report.txt",
        "filename": "report.txt",
        "_openrag_job_created_at": "forged-created",
        "_openrag_job_finished_at": "forged-finished",
        "_openrag_job_outcome_pending": True,
    }
    pool.submit.remote.assert_called_once_with(
        task_id="task-1",
        path="/data/report.txt",
        # The replace keeps the stored title; the callback echoes the request.
        metadata={"title": "old", **sent},
        partition="tenant-a",
        user={"id": 42},
        workspace_ids=["ws-1"],
        replace=True,
        indexation_config={"parsing_strategy": "pymupdf"},
        embedder_name="embed-fast",
        callback_url="https://cozy.example.com/callback",
        callback_token="jwt-token",
        callback_metadata=sent,
        require_existing_partition=True,
    )
    tsm.set_object_ref.remote.assert_not_called()


@pytest.mark.asyncio
async def test_dispatch_indexing_registers_completion_with_detached_tracker() -> None:
    from services.workers.dispatcher import WorkerDispatcher

    ref = asyncio.get_running_loop().create_future()
    tsm = _task_state_manager()
    tracker = _completion_tracker()
    dispatcher = WorkerDispatcher(
        pool=_pool_with_ref(ref),
        task_state_manager=tsm,
        completion_tracker=tracker,
        vector_store=_vector_store(),
        document_repo=_document_repo(),
        workspace_repo=_workspace_repo(),
        collection="default",
    )

    with (
        patch("services.workers.dispatcher.uuid") as mock_uuid,
        patch("services.workers.dispatcher._utc_now_iso", return_value="2026-07-20T08:00:00+00:00"),
    ):
        mock_uuid.uuid4.return_value.hex = "task-1"
        await dispatcher.dispatch_indexing(
            path="/data/report.txt",
            metadata={"file_id": "file-1", "source": "/data/report.txt", "filename": "report.txt"},
            partition="tenant-a",
            user={"id": 42},
            workspace_ids=None,
            replace=False,
        )
    tracker.track.remote.assert_called_once_with("task-1", {"ref": ref})
    tsm.set_details.remote.assert_not_called()


@pytest.mark.asyncio
async def test_submit_reads_the_borrowed_worker_ref() -> None:
    """#1296: dropped unread, a failed ref makes Ray print an unhandled error in this process."""
    from services.workers.dispatcher import WorkerDispatcher

    ref = asyncio.get_running_loop().create_future()
    dispatcher = WorkerDispatcher(
        pool=_pool_with_ref(ref),
        task_state_manager=_task_state_manager(),
        completion_tracker=_completion_tracker(),
        vector_store=_vector_store(),
        document_repo=_document_repo(),
        workspace_repo=_workspace_repo(),
        collection="default",
    )

    with patch("services.workers.dispatcher.read_ref_when_settled") as read:
        assert await dispatcher._submit_indexing_task_once("task-1", {}) is ref

    read.assert_called_once_with(ref)


@pytest.mark.asyncio
async def test_dispatch_indexing_runs_under_a_caller_supplied_task_id() -> None:
    """A capped upload's task id is its file-slot reservation (#664): every
    store keys the task by it, and the worker's catalog insert consumes it."""
    from services.workers.dispatcher import WorkerDispatcher

    ref = object()
    pool = _pool_with_ref(ref)
    tsm = _task_state_manager()
    tracker = _completion_tracker()
    dispatcher = WorkerDispatcher(
        pool=pool,
        task_state_manager=tsm,
        completion_tracker=tracker,
        vector_store=_vector_store(),
        document_repo=_document_repo(),
        workspace_repo=_workspace_repo(),
        collection="default",
    )

    with patch("services.workers.dispatcher.uuid") as mock_uuid:
        mock_uuid.uuid4.return_value.hex = "minted"
        task_id = await dispatcher.dispatch_indexing(
            path="/data/report.txt",
            metadata={"file_id": "file-1", "source": "/data/report.txt", "filename": "report.txt"},
            partition="tenant-a",
            user={"id": 42},
            workspace_ids=None,
            replace=False,
            task_id="reservation-1",
        )

    assert task_id == "reservation-1"
    assert tsm.set_queued_details_v2.remote.call_args.args[0] == "reservation-1"
    assert pool.submit.remote.call_args.kwargs["task_id"] == "reservation-1"
    tracker.track.remote.assert_called_once_with("reservation-1", {"ref": ref})


@pytest.mark.asyncio
async def test_copy_file_hands_its_reservation_to_the_catalog_insert() -> None:
    from services.workers.dispatcher import WorkerDispatcher

    document_repo = _document_repo()
    dispatcher = WorkerDispatcher(
        pool=_pool_with_ref(object()),
        task_state_manager=_task_state_manager(),
        completion_tracker=_completion_tracker(),
        vector_store=_vector_store(),
        document_repo=document_repo,
        workspace_repo=_workspace_repo(),
        collection="default",
    )

    await dispatcher.copy_file(
        "file-1",
        {"file_id": "copy-1", "partition": "tenant-b"},
        "tenant-a",
        user={"id": 7},
        quota_reservation_id="reservation-1",
    )

    assert document_repo.add_file_to_partition.call_args.kwargs["quota_reservation_id"] == "reservation-1"


@pytest.mark.asyncio
async def test_dispatch_indexing_rejects_content_already_claimed() -> None:
    from core.utils.exceptions import ConflictError
    from services.workers.dispatcher import WorkerDispatcher

    repo = _document_repo()
    repo.claim_content_sha256.return_value = "existing-file"
    pool = _pool_with_ref(object())
    dispatcher = WorkerDispatcher(
        pool=pool,
        task_state_manager=_task_state_manager(),
        completion_tracker=_completion_tracker(),
        vector_store=_vector_store(),
        document_repo=repo,
        workspace_repo=_workspace_repo(),
        collection="default",
    )

    with pytest.raises(ConflictError) as exc:
        await dispatcher.dispatch_indexing(
            path="/data/report.txt",
            metadata={"file_id": "new-file", "content_sha256": "abc123"},
            partition="tenant-a",
            user={"id": 42},
            workspace_ids=None,
            replace=False,
        )

    assert exc.value.code == "DOCUMENT_CONTENT_EXISTS"
    assert exc.value.extra["existing_file_id"] == "existing-file"
    pool.submit.remote.assert_not_awaited()


@pytest.mark.asyncio
async def test_dispatch_indexing_passes_attempt_token_to_claim_and_worker() -> None:
    from core.models.catalog import CONTENT_CLAIM_TOKEN_METADATA_KEY
    from services.workers.dispatcher import WorkerDispatcher

    repo = _document_repo()
    pool = _pool_with_ref(object())
    dispatcher = WorkerDispatcher(
        pool=pool,
        task_state_manager=_task_state_manager(),
        completion_tracker=_completion_tracker(),
        vector_store=_vector_store(),
        document_repo=repo,
        workspace_repo=_workspace_repo(),
        collection="default",
    )

    with patch("services.workers.dispatcher.uuid") as mock_uuid:
        mock_uuid.uuid4.return_value.hex = "task-1"
        await dispatcher.dispatch_indexing(
            path="/data/report.txt",
            metadata={"file_id": "file-1", "content_sha256": "abc123"},
            partition="tenant-a",
            user={"id": 42},
            workspace_ids=None,
            replace=False,
        )

    repo.claim_content_sha256.assert_awaited_once_with(
        file_id="file-1",
        partition="tenant-a",
        content_sha256="abc123",
        claim_token="task:task-1",
        replace=False,
    )
    repo.renew_content_sha256_claim.assert_awaited_once_with(
        file_id="file-1",
        partition="tenant-a",
        content_sha256="abc123",
        claim_token="task:task-1",
    )
    assert pool.submit.remote.await_args.kwargs["metadata"][CONTENT_CLAIM_TOKEN_METADATA_KEY] == "task:task-1"


@pytest.mark.asyncio
@pytest.mark.parametrize("object_key", ["uploads/0123456789abcdef0123456789abcdef.txt", None])
async def test_dispatch_indexing_hands_the_worker_the_uploads_key(object_key) -> None:
    from services.workers.dispatcher import WorkerDispatcher

    pool = _pool_with_ref(object())
    dispatcher = WorkerDispatcher(
        pool=pool,
        task_state_manager=_task_state_manager(),
        completion_tracker=_completion_tracker(),
        vector_store=_vector_store(),
        document_repo=_document_repo(),
        workspace_repo=_workspace_repo(),
        collection="default",
    )
    metadata = {"file_id": "file-1"} | ({"object_key": object_key} if object_key else {})

    await dispatcher.dispatch_indexing(
        path="/data/uploads/report.txt",
        metadata=metadata,
        partition="tenant-a",
        user={"id": 42},
        workspace_ids=None,
        replace=False,
    )

    submitted = pool.submit.remote.await_args.kwargs
    assert submitted.get("object_key") == object_key
    assert submitted["path"] == "/data/uploads/report.txt"


@pytest.mark.asyncio
async def test_dispatch_indexing_rejects_lost_claim_before_worker_submission() -> None:
    from core.utils.exceptions import ConflictError
    from services.workers.dispatcher import WorkerDispatcher

    repo = _document_repo()
    repo.renew_content_sha256_claim.return_value = False
    pool = _pool_with_ref(object())
    tsm = _task_state_manager()
    dispatcher = WorkerDispatcher(
        pool=pool,
        task_state_manager=tsm,
        completion_tracker=_completion_tracker(),
        vector_store=_vector_store(),
        document_repo=repo,
        workspace_repo=_workspace_repo(),
        collection="default",
    )

    with patch("services.workers.dispatcher.uuid") as mock_uuid, pytest.raises(ConflictError) as exc:
        mock_uuid.uuid4.return_value.hex = "task-1"
        await dispatcher.dispatch_indexing(
            path="/data/report.txt",
            metadata={"file_id": "file-1", "content_sha256": "abc123"},
            partition="tenant-a",
            user={"id": 42},
            workspace_ids=None,
            replace=False,
        )

    assert exc.value.code == "DOCUMENT_CONTENT_CLAIM_LOST"
    pool.submit.remote.assert_not_awaited()
    tsm.set_failed_if_not_cancelled.remote.assert_awaited_once()
    repo.release_content_sha256_claim.assert_awaited_once_with(
        file_id="file-1",
        partition="tenant-a",
        content_sha256="abc123",
        claim_token="task:task-1",
    )


@pytest.mark.asyncio
async def test_dispatch_indexing_rejects_task_that_lost_submission_fence() -> None:
    from services.workers.dispatcher import WorkerDispatcher

    repo = _document_repo()
    pool = _pool_with_ref(object())
    tsm = _task_state_manager()
    tsm.begin_worker_submission.remote.return_value = False
    dispatcher = WorkerDispatcher(
        pool=pool,
        task_state_manager=tsm,
        completion_tracker=_completion_tracker(),
        vector_store=_vector_store(),
        document_repo=repo,
        workspace_repo=_workspace_repo(),
        collection="default",
    )

    with patch("services.workers.dispatcher.uuid") as mock_uuid:
        mock_uuid.uuid4.return_value.hex = "task-1"
        with pytest.raises(RuntimeError, match="rejected before worker submission"):
            await dispatcher.dispatch_indexing(
                path="/data/report.txt",
                metadata={"file_id": "file-1", "content_sha256": "abc123"},
                partition="tenant-a",
                user={"id": 42},
                workspace_ids=None,
                replace=False,
            )

    tsm.begin_worker_submission.remote.assert_awaited_once_with("task-1")
    pool.submit.remote.assert_not_awaited()
    tsm.set_failed_if_not_cancelled.remote.assert_awaited_once()
    repo.release_content_sha256_claim.assert_awaited_once_with(
        file_id="file-1",
        partition="tenant-a",
        content_sha256="abc123",
        claim_token="task:task-1",
    )


@pytest.mark.asyncio
async def test_dispatch_indexing_recovers_only_after_refreshing_claim_owners() -> None:
    from services.workers.dispatcher import WorkerDispatcher

    repo = _document_repo()
    lease = MagicMock(
        file_id="abandoned-file",
        claim_token="task:abandoned-task",
        expires_at=object(),
    )
    events: list[str] = []
    claim_results = iter(["abandoned-file", None])

    def claim(**_kwargs):
        events.append("claim")
        return next(claim_results)

    def inspect_lease(**_kwargs):
        events.append("inspect")
        return lease

    def release_lease(_lease):
        events.append("release")
        return True

    repo.claim_content_sha256.side_effect = claim
    repo.get_recoverable_content_sha256_claim.side_effect = inspect_lease
    repo.release_recoverable_content_sha256_claim.side_effect = release_lease
    tsm = _task_state_manager()

    def active_owners(**_kwargs):
        events.append("owners")
        return {"queued-task", "running-task", "cancelled-task"}

    tsm.get_content_claim_task_ids.remote.side_effect = active_owners
    dispatcher = WorkerDispatcher(
        pool=_pool_with_ref(object()),
        task_state_manager=tsm,
        completion_tracker=_completion_tracker(),
        vector_store=_vector_store(),
        document_repo=repo,
        workspace_repo=_workspace_repo(),
        collection="default",
    )

    with patch("services.workers.dispatcher.uuid") as mock_uuid:
        mock_uuid.uuid4.return_value.hex = "new-task"
        await dispatcher.dispatch_indexing(
            path="/data/report.txt",
            metadata={"file_id": "file-1", "content_sha256": "abc123"},
            partition="tenant-a",
            user={"id": 42},
            workspace_ids=None,
            replace=False,
        )

    assert repo.claim_content_sha256.await_count == 2
    assert all("active_claim_tokens" not in call.kwargs for call in repo.claim_content_sha256.await_args_list)
    repo.get_recoverable_content_sha256_claim.assert_awaited_once_with(
        partition="tenant-a",
        content_sha256="abc123",
    )
    tsm.get_content_claim_task_ids.remote.assert_awaited_once_with(partition="tenant-a")
    repo.release_recoverable_content_sha256_claim.assert_awaited_once_with(lease)
    assert events == ["claim", "inspect", "owners", "release", "claim"]


@pytest.mark.asyncio
async def test_dispatch_indexing_keeps_claim_when_its_owner_becomes_active() -> None:
    from core.utils.exceptions import ConflictError
    from services.workers.dispatcher import WorkerDispatcher

    repo = _document_repo()
    lease = MagicMock(
        file_id="active-file",
        claim_token="task:active-task",
        expires_at=object(),
    )
    repo.claim_content_sha256.return_value = "active-file"
    repo.get_recoverable_content_sha256_claim.return_value = lease
    tsm = _task_state_manager()
    tsm.get_content_claim_task_ids.remote.return_value = {"active-task"}
    dispatcher = WorkerDispatcher(
        pool=_pool_with_ref(object()),
        task_state_manager=tsm,
        completion_tracker=_completion_tracker(),
        vector_store=_vector_store(),
        document_repo=repo,
        workspace_repo=_workspace_repo(),
        collection="default",
    )

    with pytest.raises(ConflictError):
        await dispatcher.dispatch_indexing(
            path="/data/report.txt",
            metadata={"file_id": "file-1", "content_sha256": "abc123"},
            partition="tenant-a",
            user={"id": 42},
            workspace_ids=None,
            replace=False,
        )

    tsm.get_content_claim_task_ids.remote.assert_awaited_once_with(partition="tenant-a")
    repo.release_recoverable_content_sha256_claim.assert_not_awaited()
    assert repo.claim_content_sha256.await_count == 1


@pytest.mark.asyncio
async def test_dispatch_indexing_does_not_retry_when_claim_lease_changed() -> None:
    from core.utils.exceptions import ConflictError
    from services.workers.dispatcher import WorkerDispatcher

    repo = _document_repo()
    lease = MagicMock(
        file_id="active-file",
        claim_token="task:owner-not-yet-registered",
        expires_at=object(),
    )
    repo.claim_content_sha256.return_value = "active-file"
    repo.get_recoverable_content_sha256_claim.return_value = lease
    repo.release_recoverable_content_sha256_claim.return_value = False
    dispatcher = WorkerDispatcher(
        pool=_pool_with_ref(object()),
        task_state_manager=_task_state_manager(),
        completion_tracker=_completion_tracker(),
        vector_store=_vector_store(),
        document_repo=repo,
        workspace_repo=_workspace_repo(),
        collection="default",
    )

    with pytest.raises(ConflictError):
        await dispatcher.dispatch_indexing(
            path="/data/report.txt",
            metadata={"file_id": "file-1", "content_sha256": "abc123"},
            partition="tenant-a",
            user={"id": 42},
            workspace_ids=None,
            replace=False,
        )

    repo.release_recoverable_content_sha256_claim.assert_awaited_once_with(lease)
    assert repo.claim_content_sha256.await_count == 1


@pytest.mark.asyncio
async def test_dispatch_indexing_disables_claim_recovery_for_legacy_task_state_manager() -> None:
    from core.utils.exceptions import ConflictError
    from services.workers.dispatcher import WorkerDispatcher

    repo = _document_repo()
    repo.claim_content_sha256.return_value = "existing-file"
    repo.get_recoverable_content_sha256_claim.return_value = MagicMock(
        file_id="existing-file",
        claim_token="task:legacy-owner",
        expires_at=object(),
    )
    tsm = _task_state_manager()
    tsm.get_content_claim_task_ids = None
    dispatcher = WorkerDispatcher(
        pool=_pool_with_ref(object()),
        task_state_manager=tsm,
        completion_tracker=_completion_tracker(),
        vector_store=_vector_store(),
        document_repo=repo,
        workspace_repo=_workspace_repo(),
        collection="default",
    )

    with pytest.raises(ConflictError):
        await dispatcher.dispatch_indexing(
            path="/data/report.txt",
            metadata={"file_id": "file-1", "content_sha256": "abc123"},
            partition="tenant-a",
            user={"id": 42},
            workspace_ids=None,
            replace=False,
        )

    repo.get_recoverable_content_sha256_claim.assert_awaited_once_with(
        partition="tenant-a",
        content_sha256="abc123",
    )
    repo.release_recoverable_content_sha256_claim.assert_not_awaited()


@pytest.mark.asyncio
async def test_dispatch_indexing_releases_claim_when_queueing_fails() -> None:
    from services.workers.dispatcher import WorkerDispatcher

    repo = _document_repo()
    tsm = _task_state_manager()
    tsm.set_queued_details_v2.remote.side_effect = RuntimeError("queue unavailable")
    dispatcher = WorkerDispatcher(
        pool=_pool_with_ref(object()),
        task_state_manager=tsm,
        completion_tracker=_completion_tracker(),
        vector_store=_vector_store(),
        document_repo=repo,
        workspace_repo=_workspace_repo(),
        collection="default",
    )

    with pytest.raises(RuntimeError, match="queue unavailable"):
        await dispatcher.dispatch_indexing(
            path="/data/report.txt",
            metadata={"file_id": "new-file", "content_sha256": "abc123"},
            partition="tenant-a",
            user={"id": 42},
            workspace_ids=None,
            replace=False,
        )

    repo.release_content_sha256_claim.assert_awaited_once_with(
        file_id="new-file",
        partition="tenant-a",
        content_sha256="abc123",
        claim_token=repo.claim_content_sha256.await_args.kwargs["claim_token"],
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["catalog", "chunks"])
async def test_copy_file_refuses_missing_source_without_writing(missing) -> None:
    from services.workers.dispatcher import WorkerDispatcher

    repo = _document_repo()
    store = _vector_store()
    if missing == "catalog":
        repo.get_file_metadata.return_value = None
    else:
        store.query_chunks_by_filter.return_value = []
    dispatcher = WorkerDispatcher(
        pool=_pool_with_ref(object()),
        task_state_manager=_task_state_manager(),
        completion_tracker=_completion_tracker(),
        vector_store=store,
        document_repo=repo,
        workspace_repo=_workspace_repo(),
        collection="default",
    )

    with pytest.raises(DocumentNotFoundError) as exc:
        await dispatcher.copy_file(
            "file-1",
            {"file_id": "copy-1", "partition": "tenant-b", "content_sha256": "abc123"},
            "tenant-a",
            user=None,
        )

    assert exc.value.status_code == 404
    assert "file-1" in exc.value.message
    assert "tenant-a" in exc.value.message
    store.insert_entities.assert_not_awaited()
    repo.add_file_to_partition.assert_not_awaited()
    if missing == "catalog":
        store.query_chunks_by_filter.assert_not_awaited()
        repo.claim_content_sha256.assert_not_awaited()
    else:
        # An unsuccessful copy must release its reservation so a retry can proceed.
        repo.release_content_sha256_claim.assert_awaited_once_with(**repo.claim_content_sha256.await_args.kwargs)


@pytest.mark.asyncio
async def test_copy_file_uses_non_task_content_claim_token() -> None:
    from services.workers.dispatcher import WorkerDispatcher

    repo = _document_repo()
    dispatcher = WorkerDispatcher(
        pool=_pool_with_ref(object()),
        task_state_manager=_task_state_manager(),
        completion_tracker=_completion_tracker(),
        vector_store=_vector_store(),
        document_repo=repo,
        workspace_repo=_workspace_repo(),
        collection="default",
    )

    with patch("services.workers.file_operations.uuid") as mock_uuid:
        mock_uuid.uuid4.return_value.hex = "copy-attempt"
        await dispatcher.copy_file(
            "file-1",
            {
                "file_id": "copy-1",
                "partition": "tenant-b",
                "content_sha256": "abc123",
            },
            "tenant-a",
            user=None,
        )

    repo.claim_content_sha256.assert_awaited_once_with(
        file_id="copy-1",
        partition="tenant-b",
        content_sha256="abc123",
        claim_token="copy:copy-attempt",
    )
    repo.release_content_sha256_claim.assert_awaited_once_with(
        file_id="copy-1",
        partition="tenant-b",
        content_sha256="abc123",
        claim_token="copy:copy-attempt",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("replace", [False, True])
async def test_dispatch_indexing_refuses_a_file_being_deleted_with_409(replace: bool) -> None:
    """Not a 500: the client can retry once the delete is done (#1457)."""
    from core.utils.exceptions import ConflictError
    from services.workers.dispatcher import WorkerDispatcher

    pool = _pool_with_ref(object())
    tsm = _task_state_manager()
    tsm.set_queued_details_v2.remote = AsyncMock(return_value=_queue_refused("file_deleting"))
    dispatcher = WorkerDispatcher(
        pool=pool,
        task_state_manager=tsm,
        completion_tracker=_completion_tracker(),
        vector_store=_vector_store(),
        document_repo=_document_repo(),
        workspace_repo=_workspace_repo(),
        collection="default",
    )

    with (
        patch("services.workers.dispatcher.uuid") as mock_uuid,
        patch("services.workers.dispatcher._utc_now_iso", return_value="2026-07-20T08:00:00+00:00"),
    ):
        mock_uuid.uuid4.return_value.hex = "task-1"
        with pytest.raises(ConflictError) as caught:
            await dispatcher.dispatch_indexing(
                path="/data/report.txt",
                metadata={"file_id": "file-1", "source": "/data/report.txt", "filename": "report.txt"},
                partition="tenant-a",
                user={"id": 42},
                workspace_ids=["ws-1"],
                replace=replace,
            )

    assert caught.value.status_code == 409
    assert caught.value.code == "DOCUMENT_DELETE_IN_PROGRESS"
    pool.submit.remote.assert_not_called()
    tsm.set_object_ref.remote.assert_not_called()
    tsm.set_failed_if_not_cancelled.remote.assert_not_called()


@pytest.mark.asyncio
async def test_dispatch_indexing_returns_service_unavailable_when_capacity_is_full() -> None:
    from services.workers.dispatcher import WorkerDispatcher

    pool = _pool_with_ref(object())
    tsm = _task_state_manager()
    tsm.set_queued_details_v2.remote = AsyncMock(return_value=_queue_refused("outcome_backlog"))
    dispatcher = WorkerDispatcher(
        pool=pool,
        task_state_manager=tsm,
        completion_tracker=_completion_tracker(),
        vector_store=_vector_store(),
        document_repo=_document_repo(),
        workspace_repo=_workspace_repo(),
        collection="default",
    )

    with pytest.raises(ServiceUnavailableError) as caught:
        await dispatcher.dispatch_indexing(
            path="/data/report.txt",
            metadata={"file_id": "file-1", "source": "/data/report.txt", "filename": "report.txt"},
            partition="tenant-a",
            user={"id": 42},
            workspace_ids=["ws-1"],
            replace=True,
        )

    assert caught.value.code == "INDEXING_OUTCOME_BACKLOG"
    assert caught.value.message == (
        "Indexing is temporarily paused because task capacity is full "
        "(queued or running work and unsaved job outcomes). Please retry shortly."
    )
    pool.submit.remote.assert_not_called()
    tsm.set_object_ref.remote.assert_not_called()


@pytest.mark.asyncio
async def test_dispatch_indexing_refuses_a_duplicate_submission_for_a_file_being_indexed() -> None:
    """A retried POST must be turned away before the parse, not after it (#1046)."""
    from core.utils.exceptions import ConflictError
    from services.workers.dispatcher import WorkerDispatcher

    pool = _pool_with_ref(object())
    repo = _document_repo()
    tsm = _task_state_manager()
    tsm.set_queued_details_v2.remote = AsyncMock(return_value=_queue_refused("file_indexing", "task-running"))
    dispatcher = WorkerDispatcher(
        pool=pool,
        task_state_manager=tsm,
        completion_tracker=_completion_tracker(),
        vector_store=_vector_store(),
        document_repo=repo,
        workspace_repo=_workspace_repo(),
        collection="default",
    )

    with pytest.raises(ConflictError) as caught:
        await dispatcher.dispatch_indexing(
            path="/data/report.txt",
            metadata={"file_id": "file-1", "filename": "report.txt", "content_sha256": "abc123"},
            partition="tenant-a",
            user={"id": 42},
            workspace_ids=None,
            replace=False,
        )

    assert caught.value.status_code == 409
    assert caught.value.code == "DOCUMENT_INDEXING_IN_PROGRESS"
    assert caught.value.extra == {"existing_task_id": "task-running"}
    pool.submit.remote.assert_not_called()
    # The refused submission must not strand the content reservation it took.
    repo.release_content_sha256_claim.assert_awaited_once_with(
        file_id="file-1",
        partition="tenant-a",
        content_sha256="abc123",
        claim_token=repo.claim_content_sha256.await_args.kwargs["claim_token"],
    )


@pytest.mark.asyncio
async def test_dispatch_indexing_names_the_running_task_when_the_claim_refuses_a_same_bytes_retry() -> None:
    """A retry sends the same bytes under the same file_id, so the first task's
    own content claim turns it away before the admission fence runs."""
    from core.utils.exceptions import ConflictError
    from services.workers.dispatcher import WorkerDispatcher

    pool = _pool_with_ref(object())
    repo = _document_repo()
    repo.claim_content_sha256.return_value = "file-1"
    tsm = _task_state_manager()
    tsm.get_active_indexing_task_for_file = _remote_mock("task-running")
    dispatcher = WorkerDispatcher(
        pool=pool,
        task_state_manager=tsm,
        completion_tracker=_completion_tracker(),
        vector_store=_vector_store(),
        document_repo=repo,
        workspace_repo=_workspace_repo(),
        collection="default",
    )

    with pytest.raises(ConflictError) as caught:
        await dispatcher.dispatch_indexing(
            path="/data/report.txt",
            metadata={"file_id": "file-1", "filename": "report.txt", "content_sha256": "abc123"},
            partition="tenant-a",
            user={"id": 42},
            workspace_ids=None,
            replace=False,
        )

    assert caught.value.code == "DOCUMENT_INDEXING_IN_PROGRESS"
    assert caught.value.extra == {"existing_task_id": "task-running"}
    tsm.get_active_indexing_task_for_file.remote.assert_awaited_once_with(partition="tenant-a", file_id="file-1")
    tsm.set_queued_details_v2.remote.assert_not_called()
    pool.submit.remote.assert_not_called()
    # The claim was never taken, so there is nothing to release.
    repo.release_content_sha256_claim.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy_task_state_manager", [False, True])
async def test_dispatch_indexing_keeps_the_dedup_error_when_no_task_is_indexing_the_claimed_file(
    legacy_task_state_manager: bool,
) -> None:
    from core.utils.exceptions import ConflictError
    from services.workers.dispatcher import WorkerDispatcher

    repo = _document_repo()
    repo.claim_content_sha256.return_value = "file-1"
    tsm = _task_state_manager()
    if legacy_task_state_manager:
        tsm._ray_actor_method_names = {"set_queued_details_v2", "get_content_claim_task_ids"}
        tsm.get_active_indexing_task_for_file = _remote_mock("task-running")
    dispatcher = WorkerDispatcher(
        pool=_pool_with_ref(object()),
        task_state_manager=tsm,
        completion_tracker=_completion_tracker(),
        vector_store=_vector_store(),
        document_repo=repo,
        workspace_repo=_workspace_repo(),
        collection="default",
    )

    with pytest.raises(ConflictError) as caught:
        await dispatcher.dispatch_indexing(
            path="/data/report.txt",
            metadata={"file_id": "file-1", "content_sha256": "abc123"},
            partition="tenant-a",
            user={"id": 42},
            workspace_ids=None,
            replace=False,
        )

    assert caught.value.code == "DOCUMENT_CONTENT_EXISTS"
    assert caught.value.extra["existing_file_id"] == "file-1"
    if legacy_task_state_manager:
        tsm.get_active_indexing_task_for_file.remote.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "lookup_failure",
    [
        MagicMock(side_effect=ActorUnavailableError("actor is restarting", actor_id=None)),
        AsyncMock(side_effect=TimeoutError()),
    ],
    ids=["actor-unavailable", "timeout"],
)
async def test_dispatch_indexing_keeps_the_dedup_error_when_the_task_lookup_fails(lookup_failure: Any) -> None:
    """The lookup only picks the 409's label; its failure must not turn it into a 503 or a 500."""
    from core.utils.exceptions import ConflictError
    from services.workers.dispatcher import WorkerDispatcher

    repo = _document_repo()
    repo.claim_content_sha256.return_value = "file-1"
    tsm = _task_state_manager()
    tsm.get_active_indexing_task_for_file.remote = lookup_failure
    dispatcher = WorkerDispatcher(
        pool=_pool_with_ref(object()),
        task_state_manager=tsm,
        completion_tracker=_completion_tracker(),
        vector_store=_vector_store(),
        document_repo=repo,
        workspace_repo=_workspace_repo(),
        collection="default",
        timeout=1,
    )

    with pytest.raises(ConflictError) as caught:
        await dispatcher.dispatch_indexing(
            path="/data/report.txt",
            metadata={"file_id": "file-1", "content_sha256": "abc123"},
            partition="tenant-a",
            user={"id": 42},
            workspace_ids=None,
            replace=False,
        )

    assert caught.value.code == "DOCUMENT_CONTENT_EXISTS"
    assert caught.value.extra["existing_file_id"] == "file-1"
    lookup_failure.assert_called_once_with(partition="tenant-a", file_id="file-1")


@pytest.mark.asyncio
async def test_dispatch_indexing_keeps_the_dedup_error_for_a_replace_with_the_same_bytes() -> None:
    """A replace is not fenced, so the claim conflict is not relabelled for it either."""
    from core.utils.exceptions import ConflictError
    from services.workers.dispatcher import WorkerDispatcher

    repo = _document_repo()
    repo.claim_content_sha256.return_value = "file-1"
    tsm = _task_state_manager()
    tsm.get_active_indexing_task_for_file = _remote_mock("task-running")
    dispatcher = WorkerDispatcher(
        pool=_pool_with_ref(object()),
        task_state_manager=tsm,
        completion_tracker=_completion_tracker(),
        vector_store=_vector_store(),
        document_repo=repo,
        workspace_repo=_workspace_repo(),
        collection="default",
    )

    with pytest.raises(ConflictError) as caught:
        await dispatcher.dispatch_indexing(
            path="/data/report.txt",
            metadata={"file_id": "file-1", "content_sha256": "abc123"},
            partition="tenant-a",
            user={"id": 42},
            workspace_ids=None,
            replace=True,
        )

    assert caught.value.code == "DOCUMENT_CONTENT_EXISTS"
    assert caught.value.extra["existing_file_id"] == "file-1"
    tsm.get_active_indexing_task_for_file.remote.assert_not_called()


@pytest.mark.asyncio
async def test_dispatch_indexing_reports_a_cancelled_refusal_as_such() -> None:
    from services.workers.dispatcher import WorkerDispatcher

    tsm = _task_state_manager()
    tsm.set_queued_details_v2.remote = AsyncMock(return_value=_queue_refused("cancelled"))
    dispatcher = WorkerDispatcher(
        pool=_pool_with_ref(object()),
        task_state_manager=tsm,
        completion_tracker=_completion_tracker(),
        vector_store=_vector_store(),
        document_repo=_document_repo(),
        workspace_repo=_workspace_repo(),
        collection="default",
    )

    with pytest.raises(RuntimeError, match="cancelled before it queued"):
        await dispatcher.dispatch_indexing(
            path="/data/report.txt",
            metadata={"file_id": "file-1", "filename": "report.txt"},
            partition="tenant-a",
            user={"id": 42},
            workspace_ids=None,
            replace=False,
        )


@pytest.mark.asyncio
async def test_dispatch_indexing_fences_a_first_upload_but_not_a_replace() -> None:
    from services.workers.dispatcher import WorkerDispatcher

    tsm = _task_state_manager()
    dispatcher = WorkerDispatcher(
        pool=_pool_with_ref(object()),
        task_state_manager=tsm,
        completion_tracker=_completion_tracker(),
        vector_store=_vector_store(),
        document_repo=_document_repo(),
        workspace_repo=_workspace_repo(),
        collection="default",
    )

    for replace, expected in ((False, True), (True, False)):
        tsm.set_queued_details_v2.remote.reset_mock()
        await dispatcher.dispatch_indexing(
            path="/data/report.txt",
            metadata={"file_id": "file-1", "filename": "report.txt"},
            partition="tenant-a",
            user={"id": 42},
            workspace_ids=None,
            replace=replace,
        )
        assert tsm.set_queued_details_v2.remote.await_args.kwargs["reject_if_file_active"] is expected


@pytest.mark.asyncio
async def test_dispatch_indexing_uses_split_queue_registration_for_legacy_task_state_actor() -> None:
    from services.workers.dispatcher import WorkerDispatcher

    ref = object()
    pool = _pool_with_ref(ref)
    tsm = _task_state_manager()
    tsm._ray_actor_method_names = {"set_state", "set_details", "set_object_ref"}
    del tsm.set_queued_details
    dispatcher = WorkerDispatcher(
        pool=pool,
        task_state_manager=tsm,
        completion_tracker=_completion_tracker(),
        vector_store=_vector_store(),
        document_repo=_document_repo(),
        workspace_repo=_workspace_repo(),
        collection="default",
    )

    with (
        patch("services.workers.dispatcher.uuid") as mock_uuid,
        patch("services.workers.dispatcher._utc_now_iso", return_value="2026-07-20T08:00:00+00:00"),
    ):
        mock_uuid.uuid4.return_value.hex = "task-1"
        task_id = await dispatcher.dispatch_indexing(
            path="/data/report.txt",
            metadata={
                "file_id": "file-1",
                "source": "/data/report.txt",
                "object_key": "legacy/report.txt",
                "filename": "report.txt",
            },
            partition="tenant-a",
            user={"id": 42},
            workspace_ids=["ws-1"],
            replace=True,
            require_existing_partition=True,
        )

    assert task_id == "task-1"
    tsm.set_state.remote.assert_called_once_with("task-1", "QUEUED")
    # Where the file is stored is the server's: task details show neither.
    tsm.set_details.remote.assert_called_once_with(
        "task-1",
        file_id="file-1",
        partition="tenant-a",
        metadata={
            "filename": "report.txt",
            "_openrag_job_created_at": "2026-07-20T08:00:00+00:00",
        },
        user_id=42,
    )
    tsm.set_object_ref.remote.assert_not_called()


@pytest.mark.asyncio
async def test_dispatch_indexing_omits_false_require_existing_partition_for_legacy_actors() -> None:
    from services.workers.dispatcher import WorkerDispatcher

    ref = object()
    pool = _pool_with_ref(ref)
    tsm = _task_state_manager()
    dispatcher = WorkerDispatcher(
        pool=pool,
        task_state_manager=tsm,
        completion_tracker=_completion_tracker(),
        vector_store=_vector_store(),
        document_repo=_document_repo(),
        workspace_repo=_workspace_repo(),
        collection="default",
    )

    with (
        patch("services.workers.dispatcher.uuid") as mock_uuid,
        patch(
            "services.workers.dispatcher._utc_now_iso",
            side_effect=["2026-07-20T08:00:00+00:00", "2026-07-20T08:00:02+00:00"],
        ),
    ):
        mock_uuid.uuid4.return_value.hex = "task-1"
        task_id = await dispatcher.dispatch_indexing(
            path="/data/report.txt",
            metadata={"file_id": "file-1", "source": "/data/report.txt"},
            partition="tenant-a",
            user={"id": 42},
            workspace_ids=None,
            replace=False,
            require_existing_partition=False,
        )

    assert task_id == "task-1"
    assert "require_existing_partition" not in pool.submit.remote.call_args.kwargs
    tsm.set_object_ref.remote.assert_not_called()


@pytest.mark.asyncio
async def test_dispatch_indexing_retries_without_require_existing_partition_for_legacy_actor() -> None:
    from services.workers.dispatcher import WorkerDispatcher

    ref = object()
    legacy_error = RuntimeError("submit(task-1) failed")
    legacy_error.__cause__ = TypeError("process_file() got an unexpected keyword argument 'require_existing_partition'")
    pool = MagicMock()
    pool.submit = MagicMock()
    pool.submit.remote = AsyncMock(side_effect=[legacy_error, [ref]])
    tsm = _task_state_manager()
    dispatcher = WorkerDispatcher(
        pool=pool,
        task_state_manager=tsm,
        completion_tracker=_completion_tracker(),
        vector_store=_vector_store(),
        document_repo=_document_repo(),
        workspace_repo=_workspace_repo(),
        collection="default",
    )

    with patch("services.workers.dispatcher.uuid") as mock_uuid:
        mock_uuid.uuid4.return_value.hex = "task-1"
        task_id = await dispatcher.dispatch_indexing(
            path="/data/report.txt",
            metadata={"file_id": "file-1", "source": "/data/report.txt"},
            partition="tenant-a",
            user={"id": 42},
            workspace_ids=None,
            replace=False,
            require_existing_partition=True,
            allow_legacy_require_existing_partition_retry=True,
        )

    assert task_id == "task-1"
    first_call, second_call = pool.submit.remote.call_args_list
    assert first_call.kwargs["require_existing_partition"] is True
    assert "require_existing_partition" not in second_call.kwargs
    tsm.set_object_ref.remote.assert_not_called()
    tsm.set_failed_if_not_cancelled.remote.assert_not_called()


@pytest.mark.asyncio
async def test_dispatch_indexing_keeps_required_guard_and_preserves_unknown_submission() -> None:
    from services.workers.dispatcher import WorkerDispatcher

    legacy_error = RuntimeError("submit(task-1) failed")
    legacy_error.__cause__ = TypeError("process_file() got an unexpected keyword argument 'require_existing_partition'")
    pool = MagicMock()
    pool.submit = MagicMock()
    pool.submit.remote = AsyncMock(side_effect=legacy_error)
    tsm = _task_state_manager()
    dispatcher = WorkerDispatcher(
        pool=pool,
        task_state_manager=tsm,
        completion_tracker=_completion_tracker(),
        vector_store=_vector_store(),
        document_repo=_document_repo(),
        workspace_repo=_workspace_repo(),
        collection="default",
    )

    with patch("services.workers.dispatcher.uuid") as mock_uuid:
        mock_uuid.uuid4.return_value.hex = "task-1"
        with pytest.raises(RuntimeError, match="submit"):
            await dispatcher.dispatch_indexing(
                path="/data/report.txt",
                metadata={"file_id": "file-1", "source": "/data/report.txt"},
                partition="tenant-a",
                user={"id": 42},
                workspace_ids=None,
                replace=False,
                require_existing_partition=True,
            )

    pool.submit.remote.assert_called_once()
    assert pool.submit.remote.call_args.kwargs["require_existing_partition"] is True
    tsm.set_object_ref.remote.assert_not_called()
    tsm.set_failed_if_not_cancelled.remote.assert_not_called()


@pytest.mark.asyncio
async def test_dispatch_indexing_preserves_task_when_submit_outcome_is_unknown() -> None:
    from services.workers.dispatcher import WorkerDispatcher

    pool = MagicMock()
    pool.submit = MagicMock()
    pool.submit.remote = AsyncMock(side_effect=RuntimeError("submit failed"))
    tsm = _task_state_manager()
    dispatcher = WorkerDispatcher(
        pool=pool,
        task_state_manager=tsm,
        completion_tracker=_completion_tracker(),
        vector_store=_vector_store(),
        document_repo=_document_repo(),
        workspace_repo=_workspace_repo(),
        collection="default",
    )

    with (
        patch("services.workers.dispatcher.uuid") as mock_uuid,
        patch("services.workers.dispatcher._utc_now_iso", return_value="2026-07-20T08:00:00+00:00"),
    ):
        mock_uuid.uuid4.return_value.hex = "task-1"
        with pytest.raises(RuntimeError, match="submit failed"):
            await dispatcher.dispatch_indexing(
                path="/data/report.txt",
                metadata={"file_id": "file-1", "source": "/data/report.txt"},
                partition="tenant-a",
                user={"id": 42},
                workspace_ids=None,
                replace=False,
            )

    tsm.set_queued_details_v2.remote.assert_called_once()
    tsm.set_state.remote.assert_not_called()
    tsm.set_details.remote.assert_not_awaited()
    tsm.set_failed_if_not_cancelled.remote.assert_not_called()
    tsm.set_object_ref.remote.assert_not_called()


@pytest.mark.asyncio
async def test_dispatch_indexing_keeps_claim_when_submission_outcome_is_unknown() -> None:
    from services.workers.dispatcher import WorkerDispatcher

    repo = _document_repo()
    pool = MagicMock()
    pool.submit = MagicMock()
    pool.submit.remote = AsyncMock(side_effect=TimeoutError("submit timed out"))
    tsm = _task_state_manager()
    dispatcher = WorkerDispatcher(
        pool=pool,
        task_state_manager=tsm,
        completion_tracker=_completion_tracker(),
        vector_store=_vector_store(),
        document_repo=repo,
        workspace_repo=_workspace_repo(),
        collection="default",
    )

    with (
        patch("services.workers.dispatcher.uuid") as mock_uuid,
        patch("services.workers.ray_utils.ray.cancel"),
    ):
        mock_uuid.uuid4.return_value.hex = "task-1"
        with pytest.raises(TimeoutError, match=r"submit\(task-1\) timed out after"):
            await dispatcher.dispatch_indexing(
                path="/data/report.txt",
                metadata={"file_id": "file-1", "content_sha256": "abc123"},
                partition="tenant-a",
                user={"id": 42},
                workspace_ids=None,
                replace=False,
            )

    tsm.begin_worker_submission.remote.assert_awaited_once_with("task-1")
    tsm.set_details.remote.assert_not_awaited()
    tsm.set_failed_if_not_cancelled.remote.assert_not_awaited()
    repo.release_content_sha256_claim.assert_not_awaited()


@pytest.mark.asyncio
async def test_dispatch_indexing_preserves_unknown_submission_without_content_claim() -> None:
    from services.workers.dispatcher import WorkerDispatcher

    pool = MagicMock()
    pool.submit = MagicMock()
    pool.submit.remote = AsyncMock(side_effect=TimeoutError("submit timed out"))
    tsm = _task_state_manager()
    dispatcher = WorkerDispatcher(
        pool=pool,
        task_state_manager=tsm,
        completion_tracker=_completion_tracker(),
        vector_store=_vector_store(),
        document_repo=_document_repo(),
        workspace_repo=_workspace_repo(),
        collection="default",
    )

    with (
        patch("services.workers.dispatcher.uuid") as mock_uuid,
        patch("services.workers.ray_utils.ray.cancel"),
    ):
        mock_uuid.uuid4.return_value.hex = "task-1"
        with pytest.raises(TimeoutError, match=r"submit\(task-1\) timed out after"):
            await dispatcher.dispatch_indexing(
                path="/data/report.txt",
                metadata={"file_id": "file-1", "source": "/data/report.txt"},
                partition="tenant-a",
                user={"id": 42},
                workspace_ids=None,
                replace=False,
            )

    tsm.begin_worker_submission.remote.assert_awaited_once_with("task-1")
    tsm.set_details.remote.assert_not_awaited()
    tsm.set_failed_if_not_cancelled.remote.assert_not_awaited()


@pytest.mark.asyncio
async def test_dispatch_indexing_keeps_fast_finished_task_returned_by_pool() -> None:
    from services.workers.dispatcher import WorkerDispatcher

    ref = _settled_ref()
    pool = _pool_with_ref(ref)
    tsm = _task_state_manager()
    dispatcher = WorkerDispatcher(
        pool=pool,
        task_state_manager=tsm,
        completion_tracker=_completion_tracker(),
        vector_store=_vector_store(),
        document_repo=_document_repo(),
        workspace_repo=_workspace_repo(),
        collection="default",
    )

    with patch("services.workers.dispatcher.uuid") as mock_uuid, patch("ray.cancel") as cancel:
        mock_uuid.uuid4.return_value.hex = "task-1"
        task_id = await dispatcher.dispatch_indexing(
            path="/data/report.txt",
            metadata={"file_id": "file-1", "source": "/data/report.txt"},
            partition="tenant-a",
            user={"id": 42},
            workspace_ids=None,
            replace=False,
        )

    assert task_id == "task-1"
    cancel.assert_not_called()
    tsm.set_object_ref.remote.assert_not_called()
    tsm.set_failed_if_not_cancelled.remote.assert_not_called()


@pytest.mark.asyncio
async def test_worker_dispatcher_mutates_files_without_legacy_indexer() -> None:
    from services.workers.dispatcher import WorkerDispatcher

    vector_store = _vector_store()
    vector_store.query_chunks_by_filter.return_value[0]["_openrag_indexing_task_id"] = "task-1"
    vector_store.query_chunks_by_filter.return_value[0]["indexed_at"] = "2000-01-01T00:00:00+00:00"
    document_repo = _document_repo()
    workspace_repo = _workspace_repo()
    dispatcher = WorkerDispatcher(
        pool=_pool_with_ref(object()),
        task_state_manager=_task_state_manager(),
        completion_tracker=_completion_tracker(),
        vector_store=vector_store,
        document_repo=document_repo,
        workspace_repo=workspace_repo,
        collection="default",
    )

    await dispatcher.delete_file("file-1", "tenant-a")
    await dispatcher.update_file_metadata(
        "file-1",
        {"title": "new", "_openrag_indexing_task_id": "from-user-metadata"},
        "tenant-a",
        user={"id": 7},
    )
    before_copy = datetime.now(UTC)
    await dispatcher.copy_file(
        "file-1",
        {"file_id": "copy-1", "partition": "tenant-b", "indexed_at": "2000-01-01T00:00:00+00:00"},
        "tenant-b",
        user=None,
    )
    copied_at = document_repo.add_file_to_partition.call_args.kwargs["indexed_at"]
    assert before_copy <= copied_at <= datetime.now(UTC)
    assert all(
        entity["indexed_at"] == copied_at.isoformat() for entity in vector_store.insert_entities.call_args.args[0]
    )

    assert [call.args for call in vector_store.delete_by_filter.call_args_list] == [
        ({"partition": "tenant-a", "file_id": "file-1"},),
        ({"partition": "tenant-a", "file_id": "file-1"},),
    ]
    vector_store.delete.assert_not_called()
    workspace_repo.remove_file_from_all_workspaces.assert_called_once_with("file-1", "tenant-a")
    document_repo.remove_file_from_partition.assert_called_once_with(file_id="file-1", partition="tenant-a")
    document_repo.update_file_metadata_in_db.assert_called_once_with(
        "file-1",
        "tenant-a",
        {"title": "new"},
    )
    document_repo.add_file_to_partition.assert_called_once_with(
        file_id="copy-1",
        partition="tenant-b",
        file_metadata={
            "file_id": "copy-1",
            "partition": "tenant-b",
            "title": "old",
            "indexed_at": copied_at.isoformat(),
        },
        user_id=None,
        relationship_id=None,
        parent_id=None,
        content_sha256=None,
        indexed_at=copied_at,
        chunk_count=1,
        quota_reservation_id=None,
        recheck_quota_if_slot_gone=True,
        require_existing_partition=True,
    )
    vector_store.upsert_entities.assert_awaited_once()
    vector_store.insert_entities.assert_awaited_once()
    assert vector_store.upsert_entities.await_args.args[0][0]["_openrag_indexing_task_id"] == "task-1"
    # Not the source's task: the copy's own marker.
    assert vector_store.insert_entities.await_args.args[0][0]["_openrag_indexing_task_id"].startswith("copy:")


@pytest.mark.asyncio
async def test_metadata_update_writes_patch_instead_of_stale_catalog_snapshot() -> None:
    from services.workers.dispatcher import WorkerDispatcher

    document_repo = _document_repo()
    document_repo.get_file_metadata.return_value = {
        "file_id": "file-1",
        "partition": "tenant-a",
        "title": "old",
        "degraded_stages": ["caption", "topic_tag"],
    }
    vector_store = _vector_store()
    dispatcher = WorkerDispatcher(
        pool=_pool_with_ref(object()),
        task_state_manager=_task_state_manager(),
        completion_tracker=_completion_tracker(),
        vector_store=vector_store,
        document_repo=document_repo,
        workspace_repo=_workspace_repo(),
        collection="default",
    )

    await dispatcher.update_file_metadata("file-1", {"title": "new"}, "tenant-a", user={"id": 7})

    assert document_repo.update_file_metadata_in_db.await_args.args[2] == {"title": "new"}
    protected_metadata = vector_store.upsert_entities.await_args.kwargs["protected_metadata"]
    assert protected_metadata["title"] == "new"
    assert protected_metadata["degraded_stages"] == ["caption", "topic_tag"]


@pytest.mark.asyncio
@pytest.mark.parametrize("degraded_stages", [["caption"], []])
async def test_copy_inherits_catalog_degraded_stages(degraded_stages: list[str]) -> None:
    from services.workers.dispatcher import WorkerDispatcher

    document_repo = _document_repo()
    document_repo.get_file_metadata.return_value = {
        "file_id": "source",
        "partition": "tenant-a",
        "title": "Source",
        "degraded_stages": degraded_stages,
    }
    vector_store = _vector_store()
    dispatcher = WorkerDispatcher(
        pool=_pool_with_ref(object()),
        task_state_manager=_task_state_manager(),
        completion_tracker=_completion_tracker(),
        vector_store=vector_store,
        document_repo=document_repo,
        workspace_repo=_workspace_repo(),
        collection="default",
    )

    await dispatcher.copy_file(
        "source",
        {"file_id": "copy", "partition": "tenant-b", "title": "Copy"},
        "tenant-a",
        user={"id": 7},
    )

    copied_metadata = document_repo.add_file_to_partition.await_args.kwargs["file_metadata"]
    assert copied_metadata["file_id"] == "copy"
    assert copied_metadata["partition"] == "tenant-b"
    assert copied_metadata["title"] == "Copy"
    assert copied_metadata["degraded_stages"] == degraded_stages
    protected_metadata = vector_store.insert_entities.await_args.kwargs["protected_metadata"]
    assert protected_metadata["file_id"] == "copy"
    assert protected_metadata["partition"] == "tenant-b"
    assert protected_metadata["title"] == "Copy"
    assert protected_metadata["degraded_stages"] == degraded_stages
    assert "indexed_at" in protected_metadata


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["update", "copy"])
async def test_metadata_mutation_aborts_when_catalog_row_is_missing(operation: str) -> None:
    from services.workers.dispatcher import WorkerDispatcher

    document_repo = _document_repo()
    document_repo.get_file_metadata.return_value = None
    vector_store = _vector_store()
    dispatcher = WorkerDispatcher(
        pool=_pool_with_ref(object()),
        task_state_manager=_task_state_manager(),
        completion_tracker=_completion_tracker(),
        vector_store=vector_store,
        document_repo=document_repo,
        workspace_repo=_workspace_repo(),
        collection="default",
    )

    if operation == "update":
        await dispatcher.update_file_metadata("missing", {"title": "new"}, "tenant-a", user=None)
    else:
        with pytest.raises(DocumentNotFoundError):
            await dispatcher.copy_file(
                "missing",
                {"file_id": "copy", "partition": "tenant-b", "content_sha256": "abc123"},
                "tenant-a",
                user=None,
            )

    vector_store.query_chunks_by_filter.assert_not_awaited()
    vector_store.upsert_entities.assert_not_awaited()
    vector_store.insert_entities.assert_not_awaited()
    document_repo.update_file_metadata_in_db.assert_not_awaited()
    document_repo.add_file_to_partition.assert_not_awaited()
    document_repo.claim_content_sha256.assert_not_awaited()


@pytest.mark.asyncio
async def test_copy_receives_grace_before_catalog_write_and_matches_afterward() -> None:
    from services.storage.reconciliation import reconcile_partition
    from services.workers.dispatcher import WorkerDispatcher

    old = "2000-01-01T00:00:00+00:00"
    vectors = _vector_store()
    vectors.query_chunks_by_filter.return_value = [
        {"_id": index, "file_id": "source", "partition": "a", "indexed_at": old, "created_at": old}
        for index in range(2)
    ]
    catalog = _document_repo()
    entries = {}
    copied = []

    async def lookup(keys):
        return {key: entries[key] for key in keys if key in entries}

    async def list_documents(partition, *, before, after=None, limit=500):
        return sorted(
            f for (p, f), stamp in entries.items() if p == partition and stamp < before and (after is None or f > after)
        )[:limit]

    async def pages(collection, *, partition, file_ids=None, batch_size=500):
        rows = [r for r in copied if r["partition"] == partition and (file_ids is None or r["file_id"] in file_ids)]
        for offset in range(0, len(rows), batch_size):
            yield rows[offset : offset + batch_size]

    async def insert(entities, collection, *, protected_metadata):
        copied.extend({**entity, "_id": index + 10} for index, entity in enumerate(entities))
        events = [e async for e in reconcile_partition(catalog, vectors, collection, "b", repair=True)]
        assert events[-1]["recent_chunks_skipped"] == 2
        assert events[-1]["orphan_chunks"] == 0
        vectors.delete.assert_not_awaited()

    async def add(**kwargs):
        entries[kwargs["partition"], kwargs["file_id"]] = kwargs["indexed_at"]
        return True

    catalog.get_indexed_documents.side_effect = lookup
    catalog.list_indexed_documents = AsyncMock(side_effect=list_documents)
    catalog.add_file_to_partition.side_effect = add
    vectors.iter_chunk_metadata = pages
    vectors.insert_entities.side_effect = insert
    dispatcher = WorkerDispatcher(
        pool=_pool_with_ref(object()),
        task_state_manager=_task_state_manager(),
        completion_tracker=_completion_tracker(),
        vector_store=vectors,
        document_repo=catalog,
        workspace_repo=_workspace_repo(),
        collection="default",
    )
    await dispatcher.copy_file("source", {"file_id": "copy", "partition": "b", "indexed_at": old}, "a", None)
    stamp = entries["b", "copy"]
    assert all(r["indexed_at"] == stamp.isoformat() and r["created_at"] == old for r in copied)
    events = [e async for e in reconcile_partition(catalog, vectors, "default", "b", now=stamp + timedelta(hours=2))]
    assert len(events) == 1
    assert events[-1]["scanned_chunks"] == 2
    assert events[-1]["scanned_documents"] == 1
    assert events[-1]["timestamp_mismatches"] == 0
    assert events[-1]["missing_documents"] == 0


@pytest.mark.asyncio
async def test_cancel_task_uses_stored_pool_object_ref() -> None:
    from services.workers.dispatcher import WorkerDispatcher

    ref = object()
    tsm = _task_state_manager()
    tsm.get_object_ref.remote = AsyncMock(return_value={"ref": ref})
    dispatcher = WorkerDispatcher(
        pool=_pool_with_ref(object()),
        task_state_manager=tsm,
        completion_tracker=_completion_tracker(),
        vector_store=_vector_store(),
        document_repo=_document_repo(),
        workspace_repo=_workspace_repo(),
        collection="default",
    )

    with patch("ray.cancel") as cancel:
        result = await dispatcher.cancel_task("task-1")

    assert result is True
    tsm.set_cancelled_if_active.remote.assert_called_once_with("task-1")
    tsm.finish_cancellation.remote.assert_not_called()
    cancel.assert_called_once_with(ref, recursive=True)


@pytest.mark.asyncio
async def test_cancel_task_leaves_content_claim_for_task_settlement() -> None:
    from services.workers.dispatcher import WorkerDispatcher

    tsm = _task_state_manager()
    repo = _document_repo()
    dispatcher = WorkerDispatcher(
        pool=_pool_with_ref(object()),
        task_state_manager=tsm,
        completion_tracker=_completion_tracker(),
        vector_store=_vector_store(),
        document_repo=repo,
        workspace_repo=_workspace_repo(),
        collection="default",
    )

    with patch("ray.cancel"):
        assert await dispatcher.cancel_task("task-1") is True

    repo.release_content_sha256_claim.assert_not_awaited()
    tsm.get_details.remote.assert_not_awaited()


@pytest.mark.asyncio
async def test_cancel_task_does_not_cancel_terminal_task() -> None:
    from services.workers.dispatcher import WorkerDispatcher

    ref = object()
    tsm = _task_state_manager()
    tsm.get_object_ref.remote = AsyncMock(return_value={"ref": ref})
    tsm.set_cancelled_if_active.remote = AsyncMock(return_value=False)
    dispatcher = WorkerDispatcher(
        pool=_pool_with_ref(object()),
        task_state_manager=tsm,
        completion_tracker=_completion_tracker(),
        vector_store=_vector_store(),
        document_repo=_document_repo(),
        workspace_repo=_workspace_repo(),
        collection="default",
    )

    with patch("ray.cancel") as cancel, patch("services.workers.dispatcher.read_ref_when_settled") as read:
        result = await dispatcher.cancel_task("task-1")

    assert result is False
    tsm.set_cancelled_if_active.remote.assert_called_once_with("task-1")
    cancel.assert_not_called()
    # #1296: the ref was borrowed by the fetch and is dropped here unread.
    read.assert_called_once_with({"ref": ref})


@pytest.mark.asyncio
async def test_counting_active_tasks_reads_the_refs_it_fetched() -> None:
    """#1296: a replica that did not submit the task borrows its ref for the count, then drops it."""
    from services.workers.task_cancellation import count_active_indexing_tasks
    from services.workers.task_state import PENDING_TASK_DETAILS

    ref = object()
    tsm = _task_state_manager()
    tsm.get_matching_active_task_refs_v2 = _remote_mock({"task-1": {"ref": ref}, "task-2": PENDING_TASK_DETAILS})

    with patch("services.workers.task_cancellation.read_ref_when_settled") as read:
        assert await count_active_indexing_tasks(tsm, partition="p") == 2

    assert read.call_args_list == [call({"ref": ref}), call(PENDING_TASK_DETAILS)]


@pytest.mark.asyncio
async def test_cancel_task_retries_recovered_cancellation_without_finishing_it() -> None:
    from services.workers.dispatcher import WorkerDispatcher

    ref = object()
    tsm = _task_state_manager()
    tsm.get_object_ref.remote = AsyncMock(return_value={"ref": ref})
    tsm.set_cancelled_if_active.remote = AsyncMock(return_value=False)
    tsm.get_state.remote = AsyncMock(return_value="CANCELLED")
    dispatcher = WorkerDispatcher(
        pool=_pool_with_ref(object()),
        task_state_manager=tsm,
        completion_tracker=_completion_tracker(),
        vector_store=_vector_store(),
        document_repo=_document_repo(),
        workspace_repo=_workspace_repo(),
        collection="default",
    )

    with patch("ray.cancel") as cancel:
        assert await dispatcher.cancel_task("task-1") is True

    cancel.assert_called_once_with(ref, recursive=True)
    tsm.finish_cancellation.remote.assert_not_called()


@pytest.mark.asyncio
async def test_cancel_task_retries_live_cancellation_when_durable_state_is_stale() -> None:
    from core.models.catalog import DocumentStatus, IndexationJob
    from services.workers.dispatcher import WorkerDispatcher

    ref = object()
    tsm = _task_state_manager()
    tsm.get_object_ref.remote = AsyncMock(return_value={"ref": ref})
    tsm.set_cancelled_if_active.remote = AsyncMock(return_value=False)
    tsm.get_state.remote = AsyncMock(return_value="CANCELLED")
    job = IndexationJob(id="task-1", status=DocumentStatus.SERIALIZING, partition="tenant-a")
    dispatcher = WorkerDispatcher(
        pool=_pool_with_ref(object()),
        task_state_manager=tsm,
        completion_tracker=_completion_tracker(),
        vector_store=_vector_store(),
        document_repo=_document_repo(),
        workspace_repo=_workspace_repo(),
        collection="default",
        job_repo=_JobRepoSpy(job),
    )

    with patch("ray.cancel") as cancel:
        assert await dispatcher.cancel_task("task-1") is True

    cancel.assert_called_once_with(ref, recursive=True)


@pytest.mark.asyncio
async def test_delete_file_cleans_vector_store_before_database() -> None:
    from services.workers.dispatcher import WorkerDispatcher

    vector_store = _vector_store()
    document_repo = _document_repo()
    workspace_repo = _workspace_repo()

    dispatcher = WorkerDispatcher(
        pool=_pool_with_ref(object()),
        task_state_manager=_task_state_manager(),
        completion_tracker=_completion_tracker(),
        vector_store=vector_store,
        document_repo=document_repo,
        workspace_repo=workspace_repo,
        collection="default",
    )

    call_order = []
    workspace_repo.remove_file_from_all_workspaces = AsyncMock(
        side_effect=lambda *a, **k: call_order.append("workspace")
    )
    document_repo.remove_file_from_partition = AsyncMock(side_effect=lambda *a, **k: call_order.append("document"))
    vector_store.delete_by_filter = AsyncMock(side_effect=lambda *a, **k: call_order.append("delete_by_filter") or 2)

    await dispatcher.delete_file("file-1", "tenant-a")

    assert call_order == ["delete_by_filter", "workspace", "document", "delete_by_filter"]


@pytest.mark.asyncio
async def test_delete_file_holds_file_delete_fence_around_cleanup() -> None:
    from services.workers.dispatcher import WorkerDispatcher

    call_order = []
    tsm = _task_state_manager()
    tsm.begin_file_delete.remote = AsyncMock(side_effect=lambda **kwargs: call_order.append("begin"))
    tsm.get_matching_active_task_refs_v2.remote = AsyncMock(
        side_effect=lambda **kwargs: call_order.append("lookup") or {}
    )
    tsm.end_file_delete.remote = AsyncMock(side_effect=lambda **kwargs: call_order.append("end"))
    vector_store = _vector_store()
    vector_store.collection_exists = AsyncMock(side_effect=lambda collection: call_order.append("exists") or True)
    vector_store.delete_by_filter = AsyncMock(side_effect=lambda *args, **kwargs: call_order.append("delete") or 2)
    workspace_repo = _workspace_repo()
    workspace_repo.remove_file_from_all_workspaces = AsyncMock(
        side_effect=lambda *args, **kwargs: call_order.append("workspace")
    )
    document_repo = _document_repo()
    document_repo.remove_file_from_partition = AsyncMock(
        side_effect=lambda *args, **kwargs: call_order.append("document")
    )
    dispatcher = WorkerDispatcher(
        pool=_pool_with_ref(object()),
        task_state_manager=tsm,
        completion_tracker=_completion_tracker(),
        vector_store=vector_store,
        document_repo=document_repo,
        workspace_repo=workspace_repo,
        collection="default",
    )

    await dispatcher.delete_file("file-1", "tenant-a")

    assert call_order == ["begin", "lookup", "exists", "delete", "workspace", "document", "delete", "end"]
    begin_kwargs = tsm.begin_file_delete.remote.await_args.kwargs
    end_kwargs = tsm.end_file_delete.remote.await_args.kwargs
    assert begin_kwargs["partition"] == "tenant-a"
    assert begin_kwargs["file_id"] == "file-1"
    assert end_kwargs == begin_kwargs


@pytest.mark.asyncio
async def test_delete_file_renews_fence_during_slow_cleanup(monkeypatch) -> None:
    from services.workers import dispatcher as dispatcher_module
    from services.workers.dispatcher import WorkerDispatcher

    renewed = asyncio.Event()
    tsm = _task_state_manager()
    tsm.renew_file_delete.remote = AsyncMock(side_effect=lambda **kwargs: renewed.set() or True)
    vector_store = _vector_store()

    async def wait_for_renewal(_collection: str) -> bool:
        await renewed.wait()
        return False

    vector_store.collection_exists = AsyncMock(side_effect=wait_for_renewal)
    dispatcher = WorkerDispatcher(
        pool=_pool_with_ref(object()),
        task_state_manager=tsm,
        completion_tracker=_completion_tracker(),
        vector_store=vector_store,
        document_repo=_document_repo(),
        workspace_repo=_workspace_repo(),
        collection="default",
    )
    monkeypatch.setattr(dispatcher_module, "_FILE_DELETE_FENCE_RENEW_INTERVAL_SECONDS", 0)

    await dispatcher.delete_file("file-1", "tenant-a")

    tsm.renew_file_delete.remote.assert_awaited()


@pytest.mark.asyncio
async def test_delete_file_stops_cleanup_if_fence_renewal_is_lost(monkeypatch) -> None:
    from services.workers import dispatcher as dispatcher_module
    from services.workers.dispatcher import WorkerDispatcher

    cleanup_cancelled = asyncio.Event()
    tsm = _task_state_manager()
    tsm.renew_file_delete.remote = AsyncMock(return_value=False)
    vector_store = _vector_store()

    async def block_cleanup(_collection: str) -> bool:
        try:
            await asyncio.Event().wait()
        finally:
            cleanup_cancelled.set()

    vector_store.collection_exists = AsyncMock(side_effect=block_cleanup)
    dispatcher = WorkerDispatcher(
        pool=_pool_with_ref(object()),
        task_state_manager=tsm,
        completion_tracker=_completion_tracker(),
        vector_store=vector_store,
        document_repo=_document_repo(),
        workspace_repo=_workspace_repo(),
        collection="default",
    )
    monkeypatch.setattr(dispatcher_module, "_FILE_DELETE_FENCE_RENEW_INTERVAL_SECONDS", 0)

    with pytest.raises(RuntimeError, match="lease was lost"):
        await dispatcher.delete_file("file-1", "tenant-a")

    assert cleanup_cancelled.is_set()
    tsm.end_file_delete.remote.assert_awaited_once()


@pytest.mark.asyncio
async def test_delete_file_releases_file_delete_fence_when_cleanup_fails() -> None:
    from services.workers.dispatcher import WorkerDispatcher

    tsm = _task_state_manager()
    vector_store = _vector_store()
    vector_store.delete_by_filter = AsyncMock(side_effect=Exception("Milvus connection failed"))
    workspace_repo = _workspace_repo()
    document_repo = _document_repo()
    dispatcher = WorkerDispatcher(
        pool=_pool_with_ref(object()),
        task_state_manager=tsm,
        completion_tracker=_completion_tracker(),
        vector_store=vector_store,
        document_repo=document_repo,
        workspace_repo=workspace_repo,
        collection="default",
    )

    with pytest.raises(Exception, match="Milvus connection failed"):
        await dispatcher.delete_file("file-1", "tenant-a")

    tsm.end_file_delete.remote.assert_awaited_once()
    assert tsm.end_file_delete.remote.await_args.kwargs["partition"] == "tenant-a"
    assert tsm.end_file_delete.remote.await_args.kwargs["file_id"] == "file-1"
    workspace_repo.remove_file_from_all_workspaces.assert_not_called()
    document_repo.remove_file_from_partition.assert_not_called()


@pytest.mark.asyncio
async def test_delete_file_fails_closed_when_file_delete_fence_is_missing() -> None:
    from services.workers.dispatcher import WorkerDispatcher

    tsm = _task_state_manager()
    del tsm.begin_file_delete
    vector_store = _vector_store()
    workspace_repo = _workspace_repo()
    document_repo = _document_repo()
    dispatcher = WorkerDispatcher(
        pool=_pool_with_ref(object()),
        task_state_manager=tsm,
        completion_tracker=_completion_tracker(),
        vector_store=vector_store,
        document_repo=document_repo,
        workspace_repo=workspace_repo,
        collection="default",
    )

    with pytest.raises(RuntimeError, match="file delete fencing"):
        await dispatcher.delete_file("file-1", "tenant-a")

    vector_store.delete_by_filter.assert_not_called()
    workspace_repo.remove_file_from_all_workspaces.assert_not_called()
    document_repo.remove_file_from_partition.assert_not_called()


@pytest.mark.asyncio
async def test_delete_file_cancels_active_matching_indexing_task_before_cleanup() -> None:
    from services.workers.dispatcher import WorkerDispatcher

    ref = _settled_ref()
    tsm = _task_state_manager()
    tsm.get_matching_active_task_refs_v2 = _remote_mock({"task-1": {"ref": ref}})
    dispatcher = WorkerDispatcher(
        pool=_pool_with_ref(object()),
        task_state_manager=tsm,
        completion_tracker=_completion_tracker(),
        vector_store=_vector_store(),
        document_repo=_document_repo(),
        workspace_repo=_workspace_repo(),
        collection="default",
    )

    with patch("ray.cancel") as cancel:
        await dispatcher.delete_file("file-1", "tenant-a")

    tsm.get_matching_active_task_refs_v2.remote.assert_called_once_with(partition="tenant-a", file_id="file-1")
    cancel.assert_called_once_with(ref, recursive=True)
    tsm.set_cancelled_if_active.remote.assert_any_call("task-1")
    tsm.finish_cancellation.remote.assert_awaited_once_with("task-1")


@pytest.mark.asyncio
async def test_delete_file_waits_for_matching_task_ref_before_cleanup() -> None:
    from services.workers.dispatcher import WorkerDispatcher

    ref = _settled_ref()
    tsm = _task_state_manager()
    tsm.get_matching_active_task_refs_v2.remote = AsyncMock(
        side_effect=[
            {"task-1": {"ref": None}},
            {"task-1": {"ref": ref}},
        ]
    )
    vector_store = _vector_store()
    dispatcher = WorkerDispatcher(
        pool=_pool_with_ref(object()),
        task_state_manager=tsm,
        completion_tracker=_completion_tracker(),
        vector_store=vector_store,
        document_repo=_document_repo(),
        workspace_repo=_workspace_repo(),
        collection="default",
    )

    with patch("services.workers.task_cancellation._REF_WAIT_INTERVAL", 0), patch("ray.cancel") as cancel:
        await dispatcher.delete_file("file-1", "tenant-a")

    assert tsm.get_matching_active_task_refs_v2.remote.call_count == 2
    cancel.assert_called_once_with(ref, recursive=True)
    tsm.set_cancelled_if_active.remote.assert_any_call("task-1")
    assert vector_store.delete_by_filter.await_count == 2


@pytest.mark.asyncio
async def test_delete_file_rechecks_ref_less_task_before_marking_stale() -> None:
    from services.workers.dispatcher import WorkerDispatcher

    ref = _settled_ref()
    tsm = _task_state_manager()
    tsm.get_matching_active_task_refs_v2.remote = AsyncMock(
        side_effect=[
            {"task-1": {"ref": None}},
            {"task-1": {"ref": ref}},
        ]
    )
    vector_store = _vector_store()
    dispatcher = WorkerDispatcher(
        pool=_pool_with_ref(object()),
        task_state_manager=tsm,
        completion_tracker=_completion_tracker(),
        vector_store=vector_store,
        document_repo=_document_repo(),
        workspace_repo=_workspace_repo(),
        collection="default",
        timeout=_DELETE_BUDGET,
    )

    with _straight_to_final_check(), patch("ray.cancel") as cancel:
        await dispatcher.delete_file("file-1", "tenant-a")

    assert tsm.get_matching_active_task_refs_v2.remote.call_count == 2
    cancel.assert_called_once_with(ref, recursive=True)
    tsm.set_failed_if_not_cancelled.remote.assert_not_called()
    tsm.set_cancelled_if_active.remote.assert_any_call("task-1")
    assert vector_store.delete_by_filter.await_count == 2


@pytest.mark.asyncio
async def test_delete_file_rechecks_pending_task_details_before_cleanup() -> None:
    from services.workers.dispatcher import WorkerDispatcher

    tsm = _task_state_manager()
    tsm.get_matching_active_task_refs_v2.remote = AsyncMock(
        side_effect=[
            {"task-1": PENDING_TASK_DETAILS},
            {},
        ]
    )
    vector_store = _vector_store()
    dispatcher = WorkerDispatcher(
        pool=_pool_with_ref(object()),
        task_state_manager=tsm,
        completion_tracker=_completion_tracker(),
        vector_store=vector_store,
        document_repo=_document_repo(),
        workspace_repo=_workspace_repo(),
        collection="default",
    )

    with patch("services.workers.task_cancellation._REF_WAIT_INTERVAL", 0), patch("ray.cancel") as cancel:
        await dispatcher.delete_file("file-1", "tenant-a")

    assert tsm.get_matching_active_task_refs_v2.remote.call_count == 2
    cancel.assert_not_called()
    tsm.set_failed_if_not_cancelled.remote.assert_not_called()
    tsm.set_state.remote.assert_not_called()
    assert vector_store.delete_by_filter.await_count == 2


@pytest.mark.asyncio
async def test_delete_file_fails_closed_when_pending_task_details_do_not_settle() -> None:
    from services.workers.dispatcher import WorkerDispatcher

    tsm = _task_state_manager()
    tsm.get_matching_active_task_refs_v2.remote = AsyncMock(return_value={"task-1": PENDING_TASK_DETAILS})
    vector_store = _vector_store()
    document_repo = _document_repo()
    workspace_repo = _workspace_repo()
    dispatcher = WorkerDispatcher(
        pool=_pool_with_ref(object()),
        task_state_manager=tsm,
        completion_tracker=_completion_tracker(),
        vector_store=vector_store,
        document_repo=document_repo,
        workspace_repo=workspace_repo,
        collection="default",
        timeout=5.0,
    )

    # The interval above the timeout sends the first pass straight to the final
    # check, so the test doesn't wait out the deadline, and each lookup gets the
    # whole budget: with 0.01 s a slow CI runner timed out the first lookup
    # instead, before the routing-details check.
    with (
        pytest.raises(TimeoutError, match="routing details"),
        patch("services.workers.task_cancellation._REF_WAIT_INTERVAL", 999),
        patch("ray.cancel") as cancel,
    ):
        await dispatcher.delete_file("file-1", "tenant-a")

    cancel.assert_not_called()
    tsm.set_failed_if_not_cancelled.remote.assert_not_called()
    tsm.set_state.remote.assert_not_called()
    vector_store.delete_by_filter.assert_not_called()
    workspace_repo.remove_file_from_all_workspaces.assert_not_called()
    document_repo.remove_file_from_partition.assert_not_called()


@pytest.mark.asyncio
async def test_delete_file_fails_closed_for_submitted_task_without_ref() -> None:
    from services.workers.dispatcher import WorkerDispatcher

    tsm = _task_state_manager()
    tsm.get_matching_active_task_refs_v2.remote = AsyncMock(return_value={"task-1": SUBMITTED_TASK_WITHOUT_REF})
    vector_store = _vector_store()
    document_repo = _document_repo()
    workspace_repo = _workspace_repo()
    dispatcher = WorkerDispatcher(
        pool=_pool_with_ref(object()),
        task_state_manager=tsm,
        completion_tracker=_completion_tracker(),
        vector_store=vector_store,
        document_repo=document_repo,
        workspace_repo=workspace_repo,
        collection="default",
        timeout=_DELETE_BUDGET,
    )

    with (
        pytest.raises(TimeoutError, match="expose worker references or settle"),
        _straight_to_final_check(),
        patch("ray.cancel") as cancel,
    ):
        await dispatcher.delete_file("file-1", "tenant-a")

    cancel.assert_not_called()
    tsm.set_failed_if_not_cancelled.remote.assert_not_called()
    tsm.set_state.remote.assert_not_called()
    vector_store.delete_by_filter.assert_not_called()
    workspace_repo.remove_file_from_all_workspaces.assert_not_called()
    document_repo.remove_file_from_partition.assert_not_called()


@pytest.mark.asyncio
async def test_delete_file_final_ref_recheck_stays_within_delete_timeout() -> None:
    from services.workers.dispatcher import WorkerDispatcher

    tsm = _task_state_manager()
    tsm.get_matching_active_task_refs_v2.remote = AsyncMock(return_value={"task-1": {"ref": None}})
    vector_store = _vector_store()
    dispatcher = WorkerDispatcher(
        pool=_pool_with_ref(object()),
        task_state_manager=tsm,
        completion_tracker=_completion_tracker(),
        vector_store=vector_store,
        document_repo=_document_repo(),
        workspace_repo=_workspace_repo(),
        collection="default",
        timeout=0.5,
    )
    timeouts: list[tuple[str, float]] = []

    async def bounded_call(*, submit: Any, timeout: float, task_description: str) -> Any:
        timeouts.append((task_description, timeout))
        return await submit()

    with (
        patch("services.workers.task_cancellation._REF_WAIT_INTERVAL", 999),
        patch("services.workers.task_cancellation.call_ray_actor_method_with_timeout", side_effect=bounded_call),
    ):
        await dispatcher.delete_file("file-1", "tenant-a")

    assert all(0 < timeout <= 0.5 for _, timeout in timeouts)
    assert any("final" in description for description, _ in timeouts)
    tsm.set_failed_if_not_cancelled.remote.assert_called_once()
    assert vector_store.delete_by_filter.await_count == 2


@pytest.mark.asyncio
async def test_delete_file_waits_for_cancelled_task_to_settle_before_cleanup() -> None:
    from services.workers.dispatcher import WorkerDispatcher

    settled = asyncio.Event()
    ref = asyncio.create_task(settled.wait())
    tsm = _task_state_manager()
    tsm.get_matching_active_task_refs_v2 = _remote_mock({"task-1": {"ref": ref}})
    vector_store = _vector_store()
    dispatcher = WorkerDispatcher(
        pool=_pool_with_ref(object()),
        task_state_manager=tsm,
        completion_tracker=_completion_tracker(),
        vector_store=vector_store,
        document_repo=_document_repo(),
        workspace_repo=_workspace_repo(),
        collection="default",
    )

    with patch("ray.cancel") as cancel:
        delete_task = asyncio.create_task(dispatcher.delete_file("file-1", "tenant-a"))
        await asyncio.sleep(0)
        assert vector_store.delete_by_filter.await_count == 0
        settled.set()
        await delete_task

    cancel.assert_called_once_with(ref, recursive=True)
    tsm.set_cancelled_if_active.remote.assert_any_call("task-1")
    assert vector_store.delete_by_filter.await_count == 2


@pytest.mark.asyncio
async def test_delete_file_fails_closed_when_active_task_lookup_missing() -> None:
    from services.workers.dispatcher import WorkerDispatcher

    tsm = _task_state_manager()
    del tsm.get_matching_active_task_refs_v2
    vector_store = _vector_store()
    document_repo = _document_repo()
    workspace_repo = _workspace_repo()
    dispatcher = WorkerDispatcher(
        pool=_pool_with_ref(object()),
        task_state_manager=tsm,
        completion_tracker=_completion_tracker(),
        vector_store=vector_store,
        document_repo=document_repo,
        workspace_repo=workspace_repo,
        collection="default",
    )

    with pytest.raises(RuntimeError, match="active-task lookup"):
        await dispatcher.delete_file("file-1", "tenant-a")

    vector_store.delete_by_filter.assert_not_called()
    workspace_repo.remove_file_from_all_workspaces.assert_not_called()
    document_repo.remove_file_from_partition.assert_not_called()


@pytest.mark.asyncio
async def test_delete_file_uses_legacy_task_state_lookup_when_matching_api_missing() -> None:
    from services.workers.dispatcher import WorkerDispatcher

    ref = _settled_ref()
    tsm = _task_state_manager()
    del tsm.get_matching_active_task_refs_v2
    tsm.get_all_info = _remote_mock(
        {
            "task-1": {
                "state": "SERIALIZING",
                "details": {"partition": "tenant-a", "file_id": "file-1"},
            },
            "other-partition": {
                "state": "SERIALIZING",
                "details": {"partition": "tenant-b", "file_id": "file-1"},
            },
            "completed": {
                "state": "COMPLETED",
                "details": {"partition": "tenant-a", "file_id": "file-1"},
            },
        }
    )
    tsm.get_object_ref = _remote_mock({"ref": ref})
    vector_store = _vector_store()
    dispatcher = WorkerDispatcher(
        pool=_pool_with_ref(object()),
        task_state_manager=tsm,
        completion_tracker=_completion_tracker(),
        vector_store=vector_store,
        document_repo=_document_repo(),
        workspace_repo=_workspace_repo(),
        collection="default",
    )

    with patch("ray.cancel") as cancel:
        await dispatcher.delete_file("file-1", "tenant-a")

    tsm.get_all_info.remote.assert_called_once_with()
    tsm.get_object_ref.remote.assert_called_once_with("task-1")
    cancel.assert_called_once_with(ref, recursive=True)
    tsm.set_cancelled_if_active.remote.assert_any_call("task-1")
    assert vector_store.delete_by_filter.await_count == 2


@pytest.mark.asyncio
async def test_delete_file_ignores_unsafe_legacy_matching_api_when_v2_missing() -> None:
    from services.workers.dispatcher import WorkerDispatcher

    ref = _settled_ref()
    tsm = _task_state_manager()
    tsm._ray_actor_method_names = {
        "begin_file_delete",
        "end_file_delete",
        "renew_file_delete",
        "get_matching_active_task_refs",
        "get_all_info",
        "get_object_ref",
        "set_state",
    }
    tsm.get_matching_active_task_refs = _remote_mock({"unsafe-task": {"ref": ref}})
    tsm.get_all_info = _remote_mock({})
    vector_store = _vector_store()
    dispatcher = WorkerDispatcher(
        pool=_pool_with_ref(object()),
        task_state_manager=tsm,
        completion_tracker=_completion_tracker(),
        vector_store=vector_store,
        document_repo=_document_repo(),
        workspace_repo=_workspace_repo(),
        collection="default",
    )

    with patch("ray.cancel") as cancel:
        await dispatcher.delete_file("file-1", "tenant-a")

    tsm.get_matching_active_task_refs.remote.assert_not_called()
    tsm.get_all_info.remote.assert_called_once_with()
    cancel.assert_not_called()
    assert vector_store.delete_by_filter.await_count == 2


@pytest.mark.asyncio
async def test_delete_file_legacy_lookup_blocks_detail_less_active_task() -> None:
    from services.workers.dispatcher import WorkerDispatcher

    tsm = _task_state_manager()
    del tsm.get_matching_active_task_refs_v2
    tsm.get_all_info = _remote_mock(
        {
            "task-1": {
                "state": "QUEUED",
                "details": {},
            },
            "other-partition": {
                "state": "SERIALIZING",
                "details": {"partition": "tenant-b", "file_id": "file-1"},
            },
        }
    )
    vector_store = _vector_store()
    dispatcher = WorkerDispatcher(
        pool=_pool_with_ref(object()),
        task_state_manager=tsm,
        completion_tracker=_completion_tracker(),
        vector_store=vector_store,
        document_repo=_document_repo(),
        workspace_repo=_workspace_repo(),
        collection="default",
        timeout=_DELETE_BUDGET,
    )

    with (
        pytest.raises(TimeoutError, match="routing details"),
        _straight_to_final_check(),
        patch("ray.cancel") as cancel,
    ):
        await dispatcher.delete_file("file-1", "tenant-a")

    assert tsm.get_all_info.remote.call_count == 2
    tsm.get_object_ref.remote.assert_not_called()
    cancel.assert_not_called()
    tsm.set_failed_if_not_cancelled.remote.assert_not_called()
    tsm.set_state.remote.assert_not_called()
    vector_store.delete_by_filter.assert_not_called()


@pytest.mark.asyncio
async def test_delete_file_legacy_lookup_blocks_submitted_task_without_ref() -> None:
    from services.workers.dispatcher import WorkerDispatcher

    tsm = _task_state_manager()
    del tsm.get_matching_active_task_refs_v2
    tsm.get_all_info = _remote_mock(
        {
            "task-1": {
                "state": "CANCELLED",
                "details": {"partition": "tenant-a", "file_id": "file-1"},
                "worker_submitted": False,
                "submission_started_at": 100.0,
            }
        }
    )
    tsm.get_object_ref = _remote_mock(None)
    vector_store = _vector_store()
    dispatcher = WorkerDispatcher(
        pool=_pool_with_ref(object()),
        task_state_manager=tsm,
        completion_tracker=_completion_tracker(),
        vector_store=vector_store,
        document_repo=_document_repo(),
        workspace_repo=_workspace_repo(),
        collection="default",
        timeout=_DELETE_BUDGET,
    )

    with (
        pytest.raises(TimeoutError, match="expose worker references or settle"),
        _straight_to_final_check(),
        patch("ray.cancel") as cancel,
    ):
        await dispatcher.delete_file("file-1", "tenant-a")

    cancel.assert_not_called()
    tsm.set_failed_if_not_cancelled.remote.assert_not_called()
    tsm.set_state.remote.assert_not_called()
    vector_store.delete_by_filter.assert_not_called()


@pytest.mark.asyncio
async def test_delete_file_does_not_cleanup_when_cancelled_task_does_not_settle() -> None:
    from services.workers.dispatcher import WorkerDispatcher

    ref = asyncio.get_running_loop().create_future()
    tsm = _task_state_manager()
    tsm.get_matching_active_task_refs_v2 = _remote_mock({"task-1": {"ref": ref}})
    vector_store = _vector_store()
    document_repo = _document_repo()
    workspace_repo = _workspace_repo()
    dispatcher = WorkerDispatcher(
        pool=_pool_with_ref(object()),
        task_state_manager=tsm,
        completion_tracker=_completion_tracker(),
        vector_store=vector_store,
        document_repo=document_repo,
        workspace_repo=workspace_repo,
        collection="default",
        # The ref never settles, so the test waits the whole budget out: 0.5 s
        # leaves a stalled runner time to reach that wait at all.
        timeout=0.5,
    )

    with pytest.raises(TimeoutError, match="settle after cancellation request"), patch("ray.cancel") as cancel:
        await dispatcher.delete_file("file-1", "tenant-a")

    assert cancel.call_count >= 1
    tsm.set_state.remote.assert_not_called()
    vector_store.delete_by_filter.assert_not_called()
    workspace_repo.remove_file_from_all_workspaces.assert_not_called()
    document_repo.remove_file_from_partition.assert_not_called()


def _owner_died_ref() -> asyncio.Future[None]:
    from ray.exceptions import OwnerDiedError

    ref = asyncio.get_running_loop().create_future()
    ref.set_exception(OwnerDiedError("00" * 28, owner_address=None, call_site=""))
    return ref


@pytest.mark.asyncio
async def test_delete_file_waits_for_an_orphaned_worker_to_settle_before_cleanup() -> None:
    """ray.cancel cannot reach a worker whose ref lost its owner: it would write the file back after the delete."""
    from services.workers.dispatcher import WorkerDispatcher

    tsm = _task_state_manager()
    tsm.get_matching_active_task_refs_v2 = _remote_mock({"task-1": {"ref": _owner_died_ref()}})
    calls: list[str] = []
    tsm.set_cancelled_if_active.remote.side_effect = lambda task_id: calls.append("set_cancelled_if_active")
    settled = iter([False, False, True])
    tsm.has_worker_settled = _remote_mock()
    tsm.has_worker_settled.remote.side_effect = lambda task_id: calls.append("has_worker_settled") or next(settled)
    vector_store = _vector_store()
    vector_store.delete_by_filter.side_effect = lambda *_a, **_k: calls.append("delete_chunks")
    dispatcher = WorkerDispatcher(
        pool=_pool_with_ref(object()),
        task_state_manager=tsm,
        completion_tracker=_completion_tracker(),
        vector_store=vector_store,
        document_repo=_document_repo(),
        workspace_repo=_workspace_repo(),
        collection="default",
    )

    with patch("services.workers.task_cancellation._ORPHANED_WORKER_POLL_SECONDS", 0), patch("ray.cancel"):
        await dispatcher.delete_file("file-1", "tenant-a")

    # Cancelled first, so the worker reads it on its next lease renewal and stops.
    assert calls[:4] == ["set_cancelled_if_active", "has_worker_settled", "has_worker_settled", "has_worker_settled"]
    assert calls.index("delete_chunks") > 3
    tsm.has_worker_settled.remote.assert_called_with("task-1")
    tsm.finish_cancellation.remote.assert_awaited_once_with("task-1")


@pytest.mark.asyncio
async def test_delete_file_does_not_cleanup_while_an_orphaned_worker_still_runs() -> None:
    from services.workers.dispatcher import WorkerDispatcher

    tsm = _task_state_manager()
    tsm.get_matching_active_task_refs_v2 = _remote_mock({"task-1": {"ref": _owner_died_ref()}})
    tsm.has_worker_settled = _remote_mock(False)
    vector_store = _vector_store()
    document_repo = _document_repo()
    dispatcher = WorkerDispatcher(
        pool=_pool_with_ref(object()),
        task_state_manager=tsm,
        completion_tracker=_completion_tracker(),
        vector_store=vector_store,
        document_repo=document_repo,
        workspace_repo=_workspace_repo(),
        collection="default",
        timeout=_DELETE_BUDGET,
    )

    with (
        # A poll interval above the budget raises on the first unsettled answer,
        # so the test doesn't wait the budget out.
        patch("services.workers.task_cancellation._ORPHANED_WORKER_POLL_SECONDS", 999),
        pytest.raises(TimeoutError, match="settle after cancellation request"),
        patch("ray.cancel"),
    ):
        await dispatcher.delete_file("file-1", "tenant-a")

    tsm.set_cancelled_if_active.remote.assert_called_once_with("task-1")
    tsm.set_state.remote.assert_not_called()
    assert tsm.has_worker_settled.remote.await_count >= 1
    tsm.finish_cancellation.remote.assert_not_called()
    vector_store.delete_by_filter.assert_not_called()
    document_repo.remove_file_from_partition.assert_not_called()


@pytest.mark.asyncio
async def test_orphaned_worker_wait_keeps_the_state_of_a_task_that_completed_meanwhile() -> None:
    from time import monotonic

    from services.workers import task_cancellation

    tsm = _task_state_manager()
    tsm.set_cancelled_if_active = _remote_mock(False)
    tsm.has_worker_settled = _remote_mock(True)

    await task_cancellation._wait_for_orphaned_worker_to_settle(
        tsm, task_id="task-1", deadline=monotonic() + 5, partition="tenant-a", file_id="file-1"
    )

    tsm.set_cancelled_if_active.remote.assert_awaited_once_with("task-1")
    tsm.set_state.remote.assert_not_called()
    tsm.has_worker_settled.remote.assert_awaited_with("task-1")


@pytest.mark.asyncio
async def test_orphaned_worker_wait_warns_that_an_older_task_state_manager_needs_a_ray_restart() -> None:
    from time import monotonic

    from services.workers import task_cancellation

    tsm = MagicMock()
    tsm._ray_actor_method_names = frozenset({"set_state"})
    with patch.object(task_cancellation, "logger") as logger:
        await task_cancellation._wait_for_orphaned_worker_to_settle(
            tsm, task_id="task-1", deadline=monotonic() + 5, partition="tenant-a", file_id="file-1"
        )

    logger.warning.assert_called_once()
    assert "restart the Ray cluster" in logger.warning.call_args.args[0]
    tsm.set_state.remote.assert_not_called()


@pytest.mark.asyncio
async def test_delete_file_marks_stale_ref_less_task_failed_before_cleanup() -> None:
    from services.workers.dispatcher import WorkerDispatcher

    tsm = _task_state_manager()
    tsm.get_matching_active_task_refs_v2.remote = AsyncMock(return_value={"task-1": {"ref": None}})
    vector_store = _vector_store()
    document_repo = _document_repo()
    workspace_repo = _workspace_repo()
    dispatcher = WorkerDispatcher(
        pool=_pool_with_ref(object()),
        task_state_manager=tsm,
        completion_tracker=_completion_tracker(),
        vector_store=vector_store,
        document_repo=document_repo,
        workspace_repo=workspace_repo,
        collection="default",
        timeout=_DELETE_BUDGET,
    )

    with _straight_to_final_check(), patch("ray.cancel") as cancel:
        await dispatcher.delete_file("file-1", "tenant-a")

    cancel.assert_not_called()
    tsm.set_failed_if_not_cancelled.remote.assert_called_once()
    assert tsm.set_failed_if_not_cancelled.remote.call_args.args[0] == "task-1"
    assert vector_store.delete_by_filter.await_count == 2
    workspace_repo.remove_file_from_all_workspaces.assert_called_once_with("file-1", "tenant-a")
    document_repo.remove_file_from_partition.assert_called_once_with(file_id="file-1", partition="tenant-a")


@pytest.mark.asyncio
async def test_delete_file_does_not_cleanup_when_matching_task_cancel_fails() -> None:
    from services.workers.dispatcher import WorkerDispatcher

    ref = _settled_ref()
    tsm = _task_state_manager()
    tsm.get_matching_active_task_refs_v2.remote = AsyncMock(return_value={"task-1": {"ref": ref}})
    vector_store = _vector_store()
    document_repo = _document_repo()
    workspace_repo = _workspace_repo()
    dispatcher = WorkerDispatcher(
        pool=_pool_with_ref(object()),
        task_state_manager=tsm,
        completion_tracker=_completion_tracker(),
        vector_store=vector_store,
        document_repo=document_repo,
        workspace_repo=workspace_repo,
        collection="default",
    )

    with pytest.raises(RuntimeError, match="Failed to cancel"), patch("ray.cancel", side_effect=RuntimeError("boom")):
        await dispatcher.delete_file("file-1", "tenant-a")

    tsm.set_state.remote.assert_not_called()
    vector_store.delete_by_filter.assert_not_called()
    workspace_repo.remove_file_from_all_workspaces.assert_not_called()
    document_repo.remove_file_from_partition.assert_not_called()


@pytest.mark.asyncio
async def test_delete_file_does_not_remove_database_row_if_vector_store_delete_fails() -> None:
    from services.workers.dispatcher import WorkerDispatcher

    vector_store = _vector_store()
    document_repo = _document_repo()
    workspace_repo = _workspace_repo()

    dispatcher = WorkerDispatcher(
        pool=_pool_with_ref(object()),
        task_state_manager=_task_state_manager(),
        completion_tracker=_completion_tracker(),
        vector_store=vector_store,
        document_repo=document_repo,
        workspace_repo=workspace_repo,
        collection="default",
    )

    vector_store.delete_by_filter = AsyncMock(side_effect=Exception("Milvus connection failed"))

    with pytest.raises(Exception, match="Milvus connection failed"):
        await dispatcher.delete_file("file-1", "tenant-a")

    workspace_repo.remove_file_from_all_workspaces.assert_not_called()
    document_repo.remove_file_from_partition.assert_not_called()


@pytest.mark.asyncio
async def test_delete_file_reports_failure_when_post_delete_cleanup_fails() -> None:
    from services.workers.dispatcher import WorkerDispatcher

    vector_store = _vector_store()
    document_repo = _document_repo()
    workspace_repo = _workspace_repo()

    dispatcher = WorkerDispatcher(
        pool=_pool_with_ref(object()),
        task_state_manager=_task_state_manager(),
        completion_tracker=_completion_tracker(),
        vector_store=vector_store,
        document_repo=document_repo,
        workspace_repo=workspace_repo,
        collection="default",
    )

    vector_store.delete_by_filter = AsyncMock(side_effect=[2, Exception("Milvus connection failed")])

    with pytest.raises(Exception, match="Milvus connection failed"):
        await dispatcher.delete_file("file-1", "tenant-a")

    workspace_repo.remove_file_from_all_workspaces.assert_called_once_with("file-1", "tenant-a")
    document_repo.remove_file_from_partition.assert_called_once_with(file_id="file-1", partition="tenant-a")
    assert vector_store.delete_by_filter.await_count == 2


@pytest.mark.asyncio
async def test_dispatch_indexing_marks_unknown_submission_so_upload_is_kept() -> None:
    """An unknown submit outcome must tell the caller to keep the uploaded file.

    The pool launches ``process_file`` before ``submit`` returns, so the worker
    may still be waiting on ref registration and has not read the path yet.
    """
    from core.utils.exceptions import indexing_worker_may_be_running
    from services.workers.dispatcher import WorkerDispatcher

    pool = MagicMock()
    pool.submit = MagicMock()
    pool.submit.remote = AsyncMock(side_effect=TimeoutError("submit timed out"))
    dispatcher = WorkerDispatcher(
        pool=pool,
        task_state_manager=_task_state_manager(),
        completion_tracker=_completion_tracker(),
        vector_store=_vector_store(),
        document_repo=_document_repo(),
        workspace_repo=_workspace_repo(),
        collection="default",
    )

    with (
        patch("services.workers.dispatcher.uuid") as mock_uuid,
        patch("services.workers.ray_utils.ray.cancel"),
    ):
        mock_uuid.uuid4.return_value.hex = "task-1"
        with pytest.raises(TimeoutError) as excinfo:
            await dispatcher.dispatch_indexing(
                path="/data/report.txt",
                metadata={"file_id": "file-1", "content_sha256": "abc123"},
                partition="tenant-a",
                user={"id": 42},
                workspace_ids=None,
                replace=False,
            )

    assert indexing_worker_may_be_running(excinfo.value) is True


@pytest.mark.parametrize(
    "cancel_error",
    [RuntimeError("ray.cancel failed"), TimeoutError("cancel wait timed out")],
    ids=["cancel-raises", "cancel-times-out"],
)
@pytest.mark.asyncio
async def test_dispatch_indexing_marks_a_failed_cancel_after_submission(cancel_error) -> None:
    """A cancel that raises never confirmed the submitted worker stopped (#664).

    Its error is what reaches the upload route, so it must carry the marker:
    otherwise the route deletes the upload and releases the quota slot while
    the worker may still insert the file.
    """
    from core.utils.exceptions import indexing_worker_may_be_running
    from services.workers.dispatcher import WorkerDispatcher

    tracker = _completion_tracker()
    tracker.track.remote.side_effect = RuntimeError("tracker unreachable")
    dispatcher = WorkerDispatcher(
        pool=_pool_with_ref(object()),
        task_state_manager=_task_state_manager(),
        completion_tracker=tracker,
        vector_store=_vector_store(),
        document_repo=_document_repo(),
        workspace_repo=_workspace_repo(),
        collection="default",
    )

    with (
        patch("services.workers.dispatcher.uuid") as mock_uuid,
        patch("services.workers.dispatcher.read_ref_when_settled"),
        patch.object(dispatcher, "_cancel_submitted_task", AsyncMock(side_effect=cancel_error)),
    ):
        mock_uuid.uuid4.return_value.hex = "task-1"
        with pytest.raises(type(cancel_error)) as excinfo:
            await dispatcher.dispatch_indexing(
                path="/data/report.txt",
                metadata={"file_id": "file-1", "content_sha256": "abc123"},
                partition="tenant-a",
                user={"id": 42},
                workspace_ids=None,
                replace=False,
            )

    assert excinfo.value is cancel_error
    assert indexing_worker_may_be_running(excinfo.value) is True


@pytest.mark.asyncio
async def test_dispatch_indexing_does_not_mark_failure_before_worker_submission() -> None:
    """A failure before the worker was submitted leaves no worker to protect."""
    from core.utils.exceptions import indexing_worker_may_be_running
    from services.workers.dispatcher import WorkerDispatcher

    tsm = _task_state_manager()
    tsm.begin_worker_submission.remote = AsyncMock(return_value=False)
    dispatcher = WorkerDispatcher(
        pool=MagicMock(),
        task_state_manager=tsm,
        completion_tracker=_completion_tracker(),
        vector_store=_vector_store(),
        document_repo=_document_repo(),
        workspace_repo=_workspace_repo(),
        collection="default",
    )

    with (
        patch("services.workers.dispatcher.uuid") as mock_uuid,
        patch("services.workers.ray_utils.ray.cancel"),
    ):
        mock_uuid.uuid4.return_value.hex = "task-1"
        with pytest.raises(RuntimeError) as excinfo:
            await dispatcher.dispatch_indexing(
                path="/data/report.txt",
                metadata={"file_id": "file-1", "content_sha256": "abc123"},
                partition="tenant-a",
                user={"id": 42},
                workspace_ids=None,
                replace=False,
            )

    assert indexing_worker_may_be_running(excinfo.value) is False


class _JobRepoSpy:
    def __init__(self, job=None):
        self.saved: list[Any] = []
        self._job = job

    async def upsert_job(self, job):
        self.saved.append(job)
        return job

    async def get_job(self, job_id):
        return self._job


def _dispatcher_with_job_repo(tsm, job_repo):
    from services.workers.dispatcher import WorkerDispatcher

    return WorkerDispatcher(
        pool=_pool_with_ref(object()),
        task_state_manager=tsm,
        completion_tracker=_completion_tracker(),
        vector_store=_vector_store(),
        document_repo=_document_repo(),
        workspace_repo=_workspace_repo(),
        collection="default",
        job_repo=job_repo,
        timeout=0.01,
    )


class _QueueCancelJobs:
    """A job repository holding one job, answering ``cancel_job`` with a canned outcome."""

    def __init__(self, job, outcome="requested", read_error: Exception | None = None) -> None:
        self._job, self._outcome, self._read_error = job, outcome, read_error
        self.cancelled: list[str] = []

    async def get_job(self, job_id):
        if self._read_error is not None:
            raise self._read_error
        return self._job

    async def cancel_job(self, job_id):
        self.cancelled.append(job_id)
        return self._outcome


def _queue_job(lane="cpu"):
    from core.models.catalog import DocumentStatus, IndexationJob

    return IndexationJob(id="task-1", status=DocumentStatus.QUEUED, partition="tenant-a", lane=lane)


def _tsm_without_ref():
    tsm = _task_state_manager()
    tsm.get_object_ref.remote = AsyncMock(return_value=None)
    return tsm


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["cancelled", "requested"])
async def test_cancel_task_cancels_a_queue_job_that_has_no_ray_ref(outcome) -> None:
    """The default Ray path still serves a job left in the queue after a rollback: with no ref, the repository's
    ``cancel_job`` is what cancels it (returning False here would leave it running)."""
    jobs = _QueueCancelJobs(_queue_job(), outcome)

    assert await _dispatcher_with_job_repo(_tsm_without_ref(), jobs).cancel_task("task-1") is True
    assert jobs.cancelled == ["task-1"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "counted"), [("cancelled", ["CANCELLED"]), ("requested", []), ("already_terminal", []), ("unknown", [])]
)
async def test_a_cancel_counts_the_queue_job_it_ended_and_no_other(monkeypatch, outcome, counted) -> None:
    """#1601: no task-state actor sees a queue job end. A queued one ends here; a running one ("requested") is
    counted by the worker that stops it."""
    import services.workers.dispatcher as ray_module
    import services.workers.queue_dispatcher as queue_module
    from services.workers.queue_dispatcher import QueueDispatcher

    seen: list[str] = []
    monkeypatch.setattr(ray_module, "record_document_terminal", seen.append)
    monkeypatch.setattr(queue_module, "record_document_terminal", seen.append)

    await _dispatcher_with_job_repo(_tsm_without_ref(), _QueueCancelJobs(_queue_job(), outcome)).cancel_task("task-1")
    queue = QueueDispatcher(
        job_repo=_QueueCancelJobs(_queue_job(), outcome),
        file_fence_repo=MagicMock(),
        settings=MagicMock(),
        vector_store=MagicMock(),
        document_repo=_document_repo(),
        workspace_repo=_workspace_repo(),
        collection="default",
        partition_repo=MagicMock(),
    )
    await queue.cancel_task("task-1")

    assert seen == counted * 2


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["already_terminal", "unknown"])
async def test_cancel_task_reports_nothing_cancelled_for_a_settled_queue_job(outcome) -> None:
    jobs = _QueueCancelJobs(_queue_job(), outcome)

    assert await _dispatcher_with_job_repo(_tsm_without_ref(), jobs).cancel_task("task-1") is False


@pytest.mark.asyncio
async def test_cancel_task_refuses_to_cancel_a_committed_queue_job() -> None:
    from core.utils.exceptions import ConflictError

    jobs = _QueueCancelJobs(_queue_job(), "committed")

    with pytest.raises(ConflictError) as raised:
        await _dispatcher_with_job_repo(_tsm_without_ref(), jobs).cancel_task("task-1")
    assert raised.value.code == "INDEXING_ALREADY_COMMITTED"


@pytest.mark.asyncio
@pytest.mark.parametrize("job", [None, _queue_job(lane=None)])
async def test_cancel_task_leaves_a_ray_or_unknown_job_with_no_ref_alone(job) -> None:
    """No ref and no queue lane: nothing here to cancel, and ``cancel_job`` must not be called."""
    jobs = _QueueCancelJobs(job)

    assert await _dispatcher_with_job_repo(_tsm_without_ref(), jobs).cancel_task("task-1") is False
    assert jobs.cancelled == []


@pytest.mark.asyncio
async def test_cancel_task_asks_for_a_retry_when_the_queue_cannot_be_read() -> None:
    from core.utils.exceptions import ServiceUnavailableError

    jobs = _QueueCancelJobs(None, read_error=RuntimeError("postgres down"))

    with pytest.raises(ServiceUnavailableError) as raised:
        await _dispatcher_with_job_repo(_tsm_without_ref(), jobs).cancel_task("task-1")
    assert raised.value.code == "INDEXING_QUEUE_UNAVAILABLE"


@pytest.mark.asyncio
async def test_task_state_falls_back_to_the_durable_job() -> None:
    from core.models.catalog import DocumentStatus, IndexationJob

    tsm = _task_state_manager()
    tsm.get_state = _remote_mock(None)
    tsm.get_error = _remote_mock(None)
    job = IndexationJob(id="task-1", status=DocumentStatus.FAILED, partition="tenant-a", error="boom")
    dispatcher = _dispatcher_with_job_repo(tsm, _JobRepoSpy(job))

    assert await dispatcher.get_task_state("task-1") == "FAILED"
    assert await dispatcher.get_task_error("task-1") == "boom"


@pytest.mark.asyncio
async def test_task_state_prefers_live_terminal_state_over_stale_durable_active_job() -> None:
    from core.models.catalog import DocumentStatus, IndexationJob

    tsm = _task_state_manager()
    tsm.get_state = _remote_mock("COMPLETED")
    job = IndexationJob(id="task-1", status=DocumentStatus.SERIALIZING, partition="tenant-a")
    dispatcher = _dispatcher_with_job_repo(tsm, _JobRepoSpy(job))

    assert await dispatcher.get_task_state("task-1") == "COMPLETED"


@pytest.mark.asyncio
async def test_task_error_falls_back_to_live_actor_while_durable_job_is_active() -> None:
    from core.models.catalog import DocumentStatus, IndexationJob

    tsm = _task_state_manager()
    tsm.get_error = _remote_mock("actor traceback")
    job = IndexationJob(id="task-1", status=DocumentStatus.SERIALIZING, partition="tenant-a")
    dispatcher = _dispatcher_with_job_repo(tsm, _JobRepoSpy(job))

    assert await dispatcher.get_task_error("task-1") == "actor traceback"


@pytest.mark.asyncio
async def test_task_error_reason_falls_back_to_the_durable_job() -> None:
    from core.models.catalog import DocumentStatus, IndexationJob

    tsm = _task_state_manager()
    tsm._ray_actor_method_names = {"get_error"}
    job = IndexationJob(
        id="task-1",
        status=DocumentStatus.FAILED,
        partition="tenant-a",
        error="traceback",
        error_reason="RuntimeError: durable failure",
    )
    dispatcher = _dispatcher_with_job_repo(tsm, _JobRepoSpy(job))

    assert await dispatcher.get_task_error_reason("task-1") == "RuntimeError: durable failure"


@pytest.mark.asyncio
async def test_task_error_reason_falls_back_to_live_actor_while_durable_job_is_active() -> None:
    from core.models.catalog import DocumentStatus, IndexationJob

    tsm = _task_state_manager()
    tsm._ray_actor_method_names = {"get_error_reason"}
    tsm.get_error_reason = _remote_mock("RuntimeError: actor failure")
    job = IndexationJob(id="task-1", status=DocumentStatus.SERIALIZING, partition="tenant-a")
    dispatcher = _dispatcher_with_job_repo(tsm, _JobRepoSpy(job))

    assert await dispatcher.get_task_error_reason("task-1") == "RuntimeError: actor failure"


@pytest.mark.asyncio
async def test_submit_failure_captures_reason_with_new_task_state_actor() -> None:
    tsm = _task_state_manager()
    set_failed = AsyncMock(return_value=True)
    tsm._ray_actor_method_names = {
        "set_failed_if_not_cancelled",
        "set_failed_with_reason_if_not_cancelled",
    }
    tsm.set_failed_with_reason_if_not_cancelled = MagicMock()
    tsm.set_failed_with_reason_if_not_cancelled.remote = set_failed
    dispatcher = _dispatcher_with_job_repo(tsm, _JobRepoSpy())

    await dispatcher._mark_submit_failed(
        "task-1",
        "traceback",
        "RuntimeError: submission failed",
    )

    set_failed.assert_awaited_once_with(
        "task-1",
        "traceback",
        "RuntimeError: submission failed",
    )
    tsm.set_failed_if_not_cancelled.remote.assert_not_awaited()


@pytest.mark.asyncio
async def test_durable_job_state_overrides_live_actor_state() -> None:
    from core.models.catalog import DocumentStatus, IndexationJob

    tsm = _task_state_manager()
    job = IndexationJob(id="task-1", status=DocumentStatus.COMPLETED, partition="tenant-a")
    dispatcher = _dispatcher_with_job_repo(tsm, _JobRepoSpy(job))

    assert await dispatcher.get_task_state("task-1") == "COMPLETED"


@pytest.mark.asyncio
async def test_unknown_task_stays_unknown_without_a_durable_job() -> None:
    tsm = _task_state_manager()
    tsm.get_state = _remote_mock(None)
    dispatcher = _dispatcher_with_job_repo(tsm, _JobRepoSpy(None))

    assert await dispatcher.get_task_state("task-1") is None


@pytest.mark.asyncio
async def test_a_durable_read_failure_does_not_break_the_status_routes() -> None:
    """A history-store outage must degrade the answer, not turn it into a 500.

    The status routes are exactly what gets looked at while Postgres is down.
    """
    tsm = _task_state_manager()
    tsm.get_state = _remote_mock(None)
    tsm.get_error = _remote_mock(None)
    repo = _JobRepoSpy()
    repo.get_job = AsyncMock(side_effect=RuntimeError("postgres is unreachable"))
    dispatcher = _dispatcher_with_job_repo(tsm, repo)

    assert await dispatcher.get_task_state("task-1") is None
    assert await dispatcher.get_task_error("task-1") is None


@pytest.mark.asyncio
async def test_recording_a_job_never_breaks_dispatch() -> None:
    from core.models.catalog import DocumentStatus

    repo = _JobRepoSpy()
    repo.upsert_job = AsyncMock(side_effect=RuntimeError("jobs table is missing"))
    dispatcher = _dispatcher_with_job_repo(_task_state_manager(), repo)

    await dispatcher._record_job("task-1", status=DocumentStatus.QUEUED, partition="tenant-a")


@pytest.mark.asyncio
async def test_dispatch_records_the_job_before_the_worker_runs() -> None:
    from core.models.catalog import DocumentStatus

    repo = _JobRepoSpy()
    tsm = _task_state_manager()
    tsm.set_queued_details_v2 = _remote_mock(_queue_admitted())
    dispatcher = _dispatcher_with_job_repo(tsm, repo)

    await dispatcher.dispatch_indexing(
        path="/data/report.txt",
        metadata={"file_id": "file-1", "filename": "report.txt"},
        partition="tenant-a",
        user={"id": 42},
        workspace_ids=None,
        replace=False,
    )

    assert len(repo.saved) == 1
    job = repo.saved[0]
    assert (job.status, job.partition, job.file_id, job.user_id) == (
        DocumentStatus.QUEUED,
        "tenant-a",
        "file-1",
        42,
    )
    assert job.filename == "report.txt"


class _CallbackJobRepoSpy(_JobRepoSpy):
    """Records the job writes and the kept callbacks, in the order they happen."""

    def __init__(self, job=None, *, record_error: Exception | None = None):
        super().__init__(job)
        self.writes: list[str] = []
        self.callbacks: list[dict[str, Any]] = []
        self._record_error = record_error

    async def upsert_job(self, job):
        self.writes.append(f"upsert:{job.status.value}")
        return await super().upsert_job(job)

    async def record_ray_callback(self, job_id, *, callback_url, callback_token, metadata):
        self.writes.append("callback")
        if self._record_error is not None:
            raise self._record_error
        self.callbacks.append(
            {"job_id": job_id, "callback_url": callback_url, "callback_token": callback_token, "metadata": metadata}
        )
        return True


def _message_with_extras(messages: list[str]):
    """A loguru sink keeping each line's text and its bound fields, where a leaked secret would be."""
    return lambda message: messages.append(f"{message.record['message']} {message.record['extra']}")


async def _dispatch_with_callback(dispatcher, **kwargs) -> str:
    return await dispatcher.dispatch_indexing(
        path="/data/report.txt",
        metadata={"file_id": "file-1", "filename": "report.txt", "source": "/data/report.txt", "doc_rev": "7"},
        partition="tenant-a",
        user={"id": 42},
        workspace_ids=None,
        replace=False,
        **kwargs,
    )


@pytest.fixture
def callback_key(monkeypatch):
    from cryptography.fernet import Fernet

    monkeypatch.setenv("INDEXING_SECRETS_KEY", Fernet.generate_key().decode())


@pytest.fixture
def no_callback_key(monkeypatch):
    import services.workers.dispatcher as module

    monkeypatch.delenv("INDEXING_SECRETS_KEY", raising=False)
    monkeypatch.setattr(module, "_warned_callback_token_without_key", False)


@pytest.mark.asyncio
async def test_dispatch_keeps_the_callback_on_the_row_for_a_restart_to_report(callback_key) -> None:
    """#1535: a restart takes the task's arguments with its worker; the row keeps the callback."""
    repo = _CallbackJobRepoSpy()
    tsm = _task_state_manager()
    tsm.set_queued_details_v2 = _remote_mock(_queue_admitted())
    dispatcher = _dispatcher_with_job_repo(tsm, repo)

    task_id = await _dispatch_with_callback(
        dispatcher, callback_url="https://client.example/cb", callback_token="client-secret"
    )

    # On the row the QUEUED write created, before the worker can settle it.
    assert repo.writes[:2] == ["upsert:QUEUED", "callback"]
    assert repo.callbacks == [
        {
            "job_id": task_id,
            "callback_url": "https://client.example/cb",
            # The repository encrypts it, as it does a queued upload's.
            "callback_token": "client-secret",
            # What the worker's callback echoes: the server's keys never leave.
            "metadata": {"doc_rev": "7"},
        }
    ]


@pytest.mark.asyncio
async def test_the_callback_is_kept_before_the_task_is_submitted(callback_key) -> None:
    """A worker that settles the task before the write would leave it kept on a settled row, owed by no one."""
    repo = _CallbackJobRepoSpy()
    tsm = _task_state_manager()
    tsm.set_queued_details_v2 = _remote_mock(_queue_admitted())
    dispatcher = _dispatcher_with_job_repo(tsm, repo)

    def submitted(**_kwargs):
        repo.writes.append("submit")
        return [object()]

    dispatcher._pool.submit.remote.side_effect = submitted

    await _dispatch_with_callback(dispatcher, callback_url="https://client.example/cb", callback_token="client-secret")

    assert repo.writes.index("callback") < repo.writes.index("submit")


@pytest.mark.asyncio
async def test_without_a_secrets_key_only_the_callback_url_is_kept(no_callback_key) -> None:
    from loguru import logger

    repo = _CallbackJobRepoSpy()
    tsm = _task_state_manager()
    tsm.set_queued_details_v2 = _remote_mock(_queue_admitted())
    dispatcher = _dispatcher_with_job_repo(tsm, repo)
    messages: list[str] = []
    sink = logger.add(_message_with_extras(messages), level="WARNING")
    try:
        await _dispatch_with_callback(
            dispatcher, callback_url="https://client.example/cb?sig=abc", callback_token="client-secret"
        )
        await _dispatch_with_callback(
            dispatcher,
            callback_url="https://client.example/cb?sig=abc",
            callback_token="client-secret",
            task_id="task-2",
        )
    finally:
        logger.remove(sink)

    assert [(c["callback_url"], c["callback_token"]) for c in repo.callbacks] == [
        ("https://client.example/cb?sig=abc", None),
        ("https://client.example/cb?sig=abc", None),
    ]
    warnings = [message for message in messages if "INDEXING_SECRETS_KEY" in message]
    assert len(warnings) == 1  # once per process
    assert "client-secret" not in warnings[0] and "client.example" not in warnings[0]


@pytest.mark.asyncio
async def test_a_replace_keeps_the_requests_metadata_not_the_merged_one(callback_key) -> None:
    """What the worker's callback echoes on a replace (``callback_metadata``): the previous
    version's kept keys go to the worker, not back to the client."""
    repo = _CallbackJobRepoSpy()
    tsm = _task_state_manager()
    tsm.set_queued_details_v2 = _remote_mock(_queue_admitted())
    dispatcher = _dispatcher_with_job_repo(tsm, repo)

    await dispatcher.dispatch_indexing(
        path="/data/report.txt",
        metadata={"file_id": "file-1", "filename": "report.txt", "source": "/data/report.txt", "doc_rev": "8"},
        partition="tenant-a",
        user={"id": 42},
        workspace_ids=None,
        replace=True,
        callback_url="https://client.example/cb",
    )

    submitted = dispatcher._pool.submit.remote.call_args.kwargs
    assert submitted["metadata"]["title"] == "old"  # the worker gets the kept keys
    [kept] = repo.callbacks
    assert kept["metadata"] == {"doc_rev": "8"}
    assert "title" not in submitted["callback_metadata"]  # as the worker's own callback


@pytest.mark.asyncio
async def test_without_a_callback_url_nothing_is_kept(callback_key) -> None:
    repo = _CallbackJobRepoSpy()
    tsm = _task_state_manager()
    tsm.set_queued_details_v2 = _remote_mock(_queue_admitted())
    dispatcher = _dispatcher_with_job_repo(tsm, repo)

    await _dispatch_with_callback(dispatcher, callback_token="client-secret")

    assert "callback" not in repo.writes
    assert repo.callbacks == []


@pytest.mark.asyncio
async def test_a_failing_callback_write_does_not_fail_the_dispatch(callback_key) -> None:
    from loguru import logger

    repo = _CallbackJobRepoSpy(record_error=RuntimeError("https://client.example/cb client-secret"))
    tsm = _task_state_manager()
    tsm.set_queued_details_v2 = _remote_mock(_queue_admitted())
    dispatcher = _dispatcher_with_job_repo(tsm, repo)
    messages: list[str] = []
    sink = logger.add(_message_with_extras(messages), level="WARNING")
    try:
        task_id = await _dispatch_with_callback(
            dispatcher, callback_url="https://client.example/cb", callback_token="client-secret"
        )
    finally:
        logger.remove(sink)

    dispatcher._pool.submit.remote.assert_called_once()
    assert dispatcher._pool.submit.remote.call_args.kwargs["callback_url"] == "https://client.example/cb"
    assert task_id
    # The error's text is left out: it may carry the URL or the token.
    assert not any("client-secret" in message or "client.example" in message for message in messages)


@pytest.mark.asyncio
async def test_a_cancelled_callback_write_is_not_swallowed(callback_key) -> None:
    repo = _CallbackJobRepoSpy(record_error=asyncio.CancelledError())
    tsm = _task_state_manager()
    tsm.set_queued_details_v2 = _remote_mock(_queue_admitted())
    dispatcher = _dispatcher_with_job_repo(tsm, repo)

    with pytest.raises(asyncio.CancelledError):
        await _dispatch_with_callback(dispatcher, callback_url="https://client.example/cb")

    dispatcher._pool.submit.remote.assert_not_called()


@pytest.mark.asyncio
async def test_dispatch_failure_settles_the_durable_job() -> None:
    """Nothing else settles this row: the completion tracker never saw the task."""
    from core.models.catalog import DocumentStatus

    repo = _JobRepoSpy()
    tsm = _task_state_manager()
    tsm.begin_worker_submission.remote = AsyncMock(return_value=False)
    dispatcher = _dispatcher_with_job_repo(tsm, repo)

    with pytest.raises(RuntimeError, match="rejected before worker submission"):
        await dispatcher.dispatch_indexing(
            path="/data/report.txt",
            metadata={"file_id": "file-1"},
            partition="tenant-a",
            user={"id": 42},
            workspace_ids=None,
            replace=False,
        )

    assert [job.status for job in repo.saved] == [DocumentStatus.QUEUED, DocumentStatus.FAILED]
    settled = repo.saved[-1]
    assert (settled.partition, settled.file_id, settled.user_id) == ("tenant-a", "file-1", 42)
    assert settled.completed_at is not None
    assert "rejected before worker submission" in settled.error


@pytest.mark.asyncio
async def test_uncertain_submission_leaves_the_durable_job_queued() -> None:
    """The worker may be running, so the row must not be settled as failed."""
    from core.models.catalog import DocumentStatus

    repo = _JobRepoSpy()
    dispatcher = _dispatcher_with_job_repo(_task_state_manager(), repo)
    dispatcher._pool.submit.remote = AsyncMock(side_effect=RuntimeError("pool is gone"))

    with pytest.raises(RuntimeError, match="pool is gone"):
        await dispatcher.dispatch_indexing(
            path="/data/report.txt",
            metadata={"file_id": "file-1"},
            partition="tenant-a",
            user={"id": 42},
            workspace_ids=None,
            replace=False,
        )

    assert [job.status for job in repo.saved] == [DocumentStatus.QUEUED]


# ---------------------------------------------------------------------------
# Copy into a partition on another embedder
# ---------------------------------------------------------------------------


class _CopyEmbedder:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    async def embed(self, texts: list[str]) -> list[list[float]]:
        self.calls.append(texts)
        return [[1.0, 2.0, 3.0] for _ in texts]


async def _copy(rows: list[dict], embedder: _CopyEmbedder, repo: MagicMock | None = None, **destination):
    from services.workers.dispatcher import WorkerDispatcher

    store = _vector_store()
    store.query_chunks_by_filter = AsyncMock(return_value=rows)
    store.ensure_vector_field = AsyncMock(return_value=False)
    store.insert_entities = AsyncMock(return_value=len(rows))
    dispatcher = WorkerDispatcher(
        pool=_pool_with_ref(object()),
        task_state_manager=_task_state_manager(),
        completion_tracker=_completion_tracker(),
        vector_store=store,
        document_repo=repo or _document_repo(),
        workspace_repo=_workspace_repo(),
        collection="default",
    )
    await dispatcher.copy_file(
        "file-1",
        {"file_id": "copy-1", "partition": "b"},
        "a",
        user=None,
        vector_field="vector_bge_m3",
        embedder=embedder,
        **destination,
    )
    return store


@pytest.mark.asyncio
async def test_a_copy_re_embeds_chunks_into_the_target_embedders_field() -> None:
    rows = [
        {"_id": 1, "text": "hello", "vector_e5": [0.1, 0.2], "file_id": "file-1", "partition": "a"},
        {"_id": 2, "text": "world", "vector_e5": [0.3, 0.4], "file_id": "file-1", "partition": "a"},
    ]
    embedder = _CopyEmbedder()

    store = await _copy(rows, embedder)

    assert embedder.calls == [["hello", "world"]]
    store.ensure_vector_field.assert_awaited_once_with("vector_bge_m3", 3)
    inserted = store.insert_entities.await_args.args[0]
    assert [row["vector_bge_m3"] for row in inserted] == [[1.0, 2.0, 3.0], [1.0, 2.0, 3.0]]
    assert all("vector_e5" not in row for row in inserted)


@pytest.mark.asyncio
async def test_a_copy_between_partitions_on_the_same_embedder_keeps_its_vectors() -> None:
    rows = [{"_id": 1, "text": "hello", "vector_bge_m3": [0.5, 0.5, 0.5], "file_id": "file-1", "partition": "a"}]
    embedder = _CopyEmbedder()

    store = await _copy(rows, embedder)

    assert embedder.calls == []
    assert store.insert_entities.await_args.args[0][0]["vector_bge_m3"] == [0.5, 0.5, 0.5]


_SOURCE_CONFIG = {"chunk_size": 512, "embedder": "e5", "embedder_model_name": "intfloat/e5", "embedder_dimension": 2}
_TARGET_FINGERPRINT = {"endpoint": "http://bge/v1", "model_name": "BAAI/bge-m3"}


@pytest.mark.asyncio
async def test_a_re_embedded_copy_records_the_target_embedder_and_is_checked_against_it() -> None:
    rows = [{"_id": 1, "text": "hello", "vector_e5": [0.1, 0.2], "file_id": "file-1", "partition": "a"}]
    embedder = _CopyEmbedder()
    embedder.model_name, embedder.endpoint = "BAAI/bge-m3", "http://bge/v1"
    repo = _document_repo()
    repo.get_indexation_config = AsyncMock(return_value=dict(_SOURCE_CONFIG))

    await _copy(rows, embedder, repo, embedder_reference="bge-m3", embedder_fingerprint=_TARGET_FINGERPRINT)

    repo.get_indexation_config.assert_awaited_once_with("file-1", "a")
    catalog = repo.add_file_to_partition.await_args.kwargs
    # Chunked like the source, embedded by the target: the dimension comes from the vectors it made.
    assert catalog["indexation_config"] == {
        "chunk_size": 512,
        "embedder": "bge-m3",
        "embedder_model_name": "BAAI/bge-m3",
        "embedder_endpoint": "http://bge/v1",
        "embedder_dimension": 3,
        "embedder_vector_field": "vector_bge_m3",
    }
    assert catalog["embedder_fingerprint"] == _TARGET_FINGERPRINT


@pytest.mark.asyncio
async def test_a_copy_that_keeps_its_vectors_keeps_the_source_record() -> None:
    rows = [{"_id": 1, "text": "hello", "vector_bge_m3": [0.5, 0.5, 0.5], "file_id": "file-1", "partition": "a"}]
    repo = _document_repo()
    repo.get_indexation_config = AsyncMock(return_value=dict(_SOURCE_CONFIG))

    await _copy(rows, _CopyEmbedder(), repo, embedder_reference="bge-m3", embedder_fingerprint=_TARGET_FINGERPRINT)

    catalog = repo.add_file_to_partition.await_args.kwargs
    assert catalog["indexation_config"] == _SOURCE_CONFIG
    # Nothing was embedded now, so there is no run to check against the endpoint.
    assert "embedder_fingerprint" not in catalog


@pytest.mark.asyncio
async def test_a_copy_of_a_swapped_file_re_embeds_rather_than_reuse_the_old_fields_vectors() -> None:
    """The file's partition moved from bge-m3 to e5: its chunks keep their old
    bge-m3 vectors, and its record names the e5 field. Copied as they are, those
    vectors may come from a model the endpoint was edited away from since, under
    a record that names e5 — and with e5's own vectors stripped, a later swap of
    the target to e5 would skip the file, then complete with it out of search."""
    rows = [
        {
            "_id": 1,
            "text": "hello",
            "vector_bge_m3": [0.5, 0.5, 0.5],
            "vector_e5": [0.1, 0.2],
            "file_id": "file-1",
            "partition": "a",
        }
    ]
    embedder = _CopyEmbedder()
    embedder.model_name, embedder.endpoint = "BAAI/bge-m3", "http://bge/v1"
    repo = _document_repo()
    repo.get_indexation_config = AsyncMock(return_value={**_SOURCE_CONFIG, "embedder_vector_field": "vector_e5"})

    store = await _copy(rows, embedder, repo, embedder_reference="bge-m3", embedder_fingerprint=_TARGET_FINGERPRINT)

    assert embedder.calls == [["hello"]]
    inserted = store.insert_entities.await_args.args[0]
    assert inserted[0]["vector_bge_m3"] == [1.0, 2.0, 3.0]
    assert "vector_e5" not in inserted[0]
    catalog = repo.add_file_to_partition.await_args.kwargs
    assert catalog["indexation_config"]["embedder_vector_field"] == "vector_bge_m3"
    assert catalog["embedder_fingerprint"] == _TARGET_FINGERPRINT


@pytest.mark.asyncio
async def test_a_copy_of_a_file_recorded_in_the_target_field_keeps_its_vectors() -> None:
    rows = [
        {
            "_id": 1,
            "text": "hello",
            "vector_bge_m3": [0.5, 0.5, 0.5],
            "vector_e5": [0.1, 0.2],
            "file_id": "file-1",
            "partition": "a",
        }
    ]
    source_config = {**_SOURCE_CONFIG, "embedder_vector_field": "vector_bge_m3"}
    embedder = _CopyEmbedder()
    repo = _document_repo()
    repo.get_indexation_config = AsyncMock(return_value=dict(source_config))

    store = await _copy(rows, embedder, repo, embedder_reference="bge-m3", embedder_fingerprint=_TARGET_FINGERPRINT)

    assert embedder.calls == []
    inserted = store.insert_entities.await_args.args[0]
    assert inserted[0]["vector_bge_m3"] == [0.5, 0.5, 0.5]
    assert "vector_e5" not in inserted[0]
    assert repo.add_file_to_partition.await_args.kwargs["indexation_config"] == source_config


@pytest.mark.asyncio
async def test_a_copy_the_catalog_refuses_leaves_none_of_its_chunks() -> None:
    from core.utils.exceptions import ConflictError
    from services.workers.dispatcher import WorkerDispatcher
    from services.workers.stages.store import INDEXING_TASK_ID_METADATA_KEY

    store = _vector_store()
    store.query_chunks_by_filter = AsyncMock(
        return_value=[{"_id": 1, "text": "hello", "vector_e5": [0.1, 0.2], "file_id": "file-1", "partition": "a"}]
    )
    store.ensure_vector_field = AsyncMock(return_value=False)
    repo = _document_repo()
    repo.add_file_to_partition = AsyncMock(side_effect=ConflictError("edited", code="EMBEDDER_CHANGED_DURING_INDEXING"))
    dispatcher = WorkerDispatcher(
        pool=_pool_with_ref(object()),
        task_state_manager=_task_state_manager(),
        completion_tracker=_completion_tracker(),
        vector_store=store,
        document_repo=repo,
        workspace_repo=_workspace_repo(),
        collection="default",
    )

    with pytest.raises(ConflictError, match="edited"):
        await dispatcher.copy_file(
            "file-1",
            {"file_id": "copy-1", "partition": "b"},
            "a",
            user=None,
            vector_field="vector_bge_m3",
            embedder=_CopyEmbedder(),
            embedder_reference="bge-m3",
            embedder_fingerprint=_TARGET_FINGERPRINT,
        )

    # Only this copy's chunks: the marker is unique to it.
    marker = store.insert_entities.await_args.args[0][0][INDEXING_TASK_ID_METADATA_KEY]
    assert marker.startswith("copy:")
    store.delete_by_filter.assert_awaited_once_with(
        {"partition": "b", "file_id": "copy-1", INDEXING_TASK_ID_METADATA_KEY: marker}
    )


@pytest.mark.parametrize(
    "interruption",
    [
        VDBInsertError("Milvus raw entity insert failed (batch 2 of 3)"),
        # Not an Exception: a cleanup under ``except Exception`` would let it through.
        asyncio.CancelledError(),
    ],
    ids=["refused", "cancelled"],
)
async def test_a_copy_whose_insert_stops_partway_leaves_none_of_its_chunks(interruption: BaseException) -> None:
    from services.workers.dispatcher import WorkerDispatcher
    from services.workers.stages.store import INDEXING_TASK_ID_METADATA_KEY

    # A large file is inserted in several requests; the ones before the failed one landed.
    store = _vector_store()
    store.insert_entities = AsyncMock(side_effect=interruption)
    repo = _document_repo()
    steps = MagicMock()
    steps.attach_mock(store.delete_by_filter, "delete_by_filter")
    steps.attach_mock(repo.release_content_sha256_claim, "release_content_sha256_claim")
    dispatcher = WorkerDispatcher(
        pool=_pool_with_ref(object()),
        task_state_manager=_task_state_manager(),
        completion_tracker=_completion_tracker(),
        vector_store=store,
        document_repo=repo,
        workspace_repo=_workspace_repo(),
        collection="default",
    )

    with pytest.raises(type(interruption)):
        await dispatcher.copy_file(
            "file-1", {"file_id": "copy-1", "partition": "b", "content_sha256": "abc123"}, "tenant-a", user=None
        )

    marker = store.insert_entities.await_args.args[0][0][INDEXING_TASK_ID_METADATA_KEY]
    store.delete_by_filter.assert_awaited_once_with(
        {"partition": "b", "file_id": "copy-1", INDEXING_TASK_ID_METADATA_KEY: marker}
    )
    repo.add_file_to_partition.assert_not_awaited()
    # Removed before the claim goes: a retry admitted by the released claim
    # finds none of this copy's chunks.
    assert [name for name, _, _ in steps.mock_calls] == ["delete_by_filter", "release_content_sha256_claim"]


@pytest.mark.parametrize(
    "interruption",
    [VDBInsertError("Milvus raw entity upsert failed (batch 2 of 2)"), asyncio.CancelledError()],
    ids=["refused", "cancelled"],
)
async def test_a_metadata_change_stopped_after_its_first_batch_puts_the_rows_back(
    interruption: BaseException,
) -> None:
    from services.workers.dispatcher import WorkerDispatcher

    rows = [
        {"_id": i, "text": f"t{i}", "vector": [0.1], "file_id": "file-1", "partition": "tenant-a", "title": "old"}
        for i in range(4)
    ]
    milvus = {row["_id"]: dict(row) for row in rows}
    writes = 0

    async def upsert_entities(entities, collection="default", *, protected_metadata=None):
        # The change's first batch lands, its second one fails.
        nonlocal writes
        writes += 1
        for entity in entities if writes > 1 else entities[:2]:
            milvus[entity["_id"]] = dict(entity)
        if writes == 1:
            raise interruption
        return len(entities)

    store = _vector_store()
    store.query_chunks_by_filter = AsyncMock(return_value=[dict(row) for row in rows])
    store.upsert_entities = AsyncMock(side_effect=upsert_entities)
    repo = _document_repo()
    catalog_metadata = repo.get_file_metadata.return_value
    dispatcher = WorkerDispatcher(
        pool=_pool_with_ref(object()),
        task_state_manager=_task_state_manager(),
        completion_tracker=_completion_tracker(),
        vector_store=store,
        document_repo=repo,
        workspace_repo=_workspace_repo(),
        collection="default",
    )

    with pytest.raises(type(interruption)):
        await dispatcher.update_file_metadata("file-1", {"title": "new"}, "tenant-a", user={"id": 7})

    # Every chunk agrees with the catalog again, which kept the old metadata.
    assert [milvus[row["_id"]] for row in rows] == rows
    assert store.upsert_entities.await_args.kwargs["protected_metadata"] == catalog_metadata
    repo.update_file_metadata_in_db.assert_not_awaited()


async def test_a_metadata_change_whose_restore_fails_still_raises_its_own_error() -> None:
    from services.workers.dispatcher import WorkerDispatcher

    refused = VDBInsertError("Milvus raw entity upsert failed (batch 2 of 2)")
    store = _vector_store()
    store.upsert_entities = AsyncMock(side_effect=[refused, VDBInsertError("Milvus is down")])
    repo = _document_repo()
    dispatcher = WorkerDispatcher(
        pool=_pool_with_ref(object()),
        task_state_manager=_task_state_manager(),
        completion_tracker=_completion_tracker(),
        vector_store=store,
        document_repo=repo,
        workspace_repo=_workspace_repo(),
        collection="default",
    )

    with pytest.raises(VDBInsertError) as raised:
        await dispatcher.update_file_metadata("file-1", {"title": "new"}, "tenant-a", user={"id": 7})

    assert raised.value is refused
    assert store.upsert_entities.await_count == 2
    repo.update_file_metadata_in_db.assert_not_awaited()


async def test_a_copy_cancelled_during_its_catalog_write_keeps_its_chunks() -> None:
    from services.workers.dispatcher import WorkerDispatcher

    # The COMMIT may have landed before the cancellation reached the caller:
    # deleting the chunks then would leave a registered file with none.
    store = _vector_store()
    repo = _document_repo()
    source_record = repo.get_file_metadata.return_value
    committed: dict[str, str] = {}

    async def commit_then_cancel(**kwargs) -> None:
        committed["indexed_at"] = kwargs["indexed_at"].isoformat()
        raise asyncio.CancelledError()

    async def read_metadata(file_id, _partition) -> dict | None:
        if file_id == "copy-1":
            return {"file_id": "copy-1", "indexed_at": committed["indexed_at"]} if committed else None
        return source_record

    repo.add_file_to_partition = AsyncMock(side_effect=commit_then_cancel)
    repo.get_file_metadata = AsyncMock(side_effect=read_metadata)
    dispatcher = WorkerDispatcher(
        pool=_pool_with_ref(object()),
        task_state_manager=_task_state_manager(),
        completion_tracker=_completion_tracker(),
        vector_store=store,
        document_repo=repo,
        workspace_repo=_workspace_repo(),
        collection="default",
    )

    with pytest.raises(asyncio.CancelledError):
        await dispatcher.copy_file(
            "file-1", {"file_id": "copy-1", "partition": "b", "content_sha256": "abc123"}, "tenant-a", user=None
        )

    store.insert_entities.assert_awaited_once()
    store.delete_by_filter.assert_not_awaited()
    repo.release_content_sha256_claim.assert_awaited_once()


def _ref_failed_on_its_own_timeout() -> asyncio.Future[None]:
    """A task ref whose task already failed with a TimeoutError it raised itself
    (a parse bound, say), shaped the way Ray hands it back to the caller."""
    from ray.exceptions import RayTaskError

    ref = asyncio.get_running_loop().create_future()
    ref.set_exception(
        RayTaskError(
            "IndexerWorker.process_file", "traceback", TimeoutError("parse timed out after 3600s for 'f.pdf'")
        ).as_instanceof_cause()
    )
    return ref


@pytest.mark.asyncio
async def test_cancel_submitted_task_treats_a_task_raised_timeout_as_settled() -> None:
    from services.workers.dispatcher import WorkerDispatcher

    dispatcher = WorkerDispatcher(
        pool=_pool_with_ref(object()),
        task_state_manager=_task_state_manager(),
        completion_tracker=_completion_tracker(),
        vector_store=_vector_store(),
        document_repo=_document_repo(),
        workspace_repo=_workspace_repo(),
        collection="default",
        timeout=5,
    )

    with patch("ray.cancel"):
        cancelled = await dispatcher._cancel_submitted_task("task-1", _ref_failed_on_its_own_timeout())

    assert cancelled is False


@pytest.mark.asyncio
async def test_cancel_submitted_task_still_times_out_on_its_own_wait() -> None:
    from services.workers.dispatcher import WorkerDispatcher

    dispatcher = WorkerDispatcher(
        pool=_pool_with_ref(object()),
        task_state_manager=_task_state_manager(),
        completion_tracker=_completion_tracker(),
        vector_store=_vector_store(),
        document_repo=_document_repo(),
        workspace_repo=_workspace_repo(),
        collection="default",
        timeout=0.01,
    )
    never_settles = asyncio.get_running_loop().create_future()

    with patch("ray.cancel"), pytest.raises(TimeoutError, match="to settle after dispatch failure"):
        await dispatcher._cancel_submitted_task("task-1", never_settles)


@pytest.mark.asyncio
async def test_wait_for_task_to_settle_treats_a_task_raised_timeout_as_settled() -> None:
    from time import monotonic

    from services.workers.task_cancellation import _wait_for_task_to_settle

    with patch("ray.cancel") as cancel:
        await _wait_for_task_to_settle(
            MagicMock(),
            _ref_failed_on_its_own_timeout(),
            task_id="task-1",
            deadline=monotonic() + 5,
            partition="tenant-a",
            file_id="file-1",
        )

    cancel.assert_not_called()


@pytest.mark.asyncio
async def test_wait_for_task_to_settle_still_times_out_on_its_own_wait() -> None:
    from time import monotonic

    from services.workers.task_cancellation import _wait_for_task_to_settle

    never_settles = asyncio.get_running_loop().create_future()

    with patch("ray.cancel"), pytest.raises(TimeoutError, match="to settle after cancellation request"):
        await _wait_for_task_to_settle(
            MagicMock(),
            never_settles,
            task_id="task-1",
            deadline=monotonic() + 0.01,
            partition="tenant-a",
            file_id="file-1",
        )


class _RecordingCleaner:
    """Stands for OriginalsCleaner and logs its delete into the dispatcher's call order."""

    def __init__(self, call_order: list[str], source: str | None = "/data/1_report.pdf"):
        self.call_order = call_order
        self.source = source
        self.read: list[tuple[str, str]] = []
        self.deleted: list[list[str]] = []

    async def original_of(self, file_id: str, partition: str) -> str | None:
        self.read.append((file_id, partition))
        return self.source

    async def delete_unreferenced(self, sources) -> int:
        self.call_order.append("originals")
        self.deleted.append(list(sources))
        return 1


def _dispatcher_recording_delete(cleaner_source: str | None = "/data/1_report.pdf"):
    from services.workers.dispatcher import WorkerDispatcher

    vector_store = _vector_store()
    document_repo = _document_repo()
    workspace_repo = _workspace_repo()
    call_order: list[str] = []
    cleaner = _RecordingCleaner(call_order, cleaner_source)
    dispatcher = WorkerDispatcher(
        pool=_pool_with_ref(object()),
        task_state_manager=_task_state_manager(),
        completion_tracker=_completion_tracker(),
        vector_store=vector_store,
        document_repo=document_repo,
        workspace_repo=workspace_repo,
        collection="default",
        originals_cleaner=cleaner,
    )
    workspace_repo.remove_file_from_all_workspaces = AsyncMock(
        side_effect=lambda *a, **k: call_order.append("workspace")
    )
    document_repo.remove_file_from_partition = AsyncMock(side_effect=lambda *a, **k: call_order.append("document"))
    vector_store.delete_by_filter = AsyncMock(side_effect=lambda *a, **k: call_order.append("delete_by_filter") or 2)
    return dispatcher, cleaner, call_order, document_repo, vector_store


@pytest.mark.asyncio
async def test_delete_file_deletes_the_original_right_after_its_row() -> None:
    dispatcher, cleaner, call_order, _, _ = _dispatcher_recording_delete()

    await dispatcher.delete_file("file-1", "tenant-a")

    assert cleaner.read == [("file-1", "tenant-a")]
    assert cleaner.deleted == [["/data/1_report.pdf"]]
    assert call_order == ["delete_by_filter", "workspace", "document", "originals", "delete_by_filter"]


@pytest.mark.asyncio
async def test_delete_file_without_a_source_deletes_no_original() -> None:
    dispatcher, cleaner, call_order, _, _ = _dispatcher_recording_delete(cleaner_source=None)

    await dispatcher.delete_file("file-1", "tenant-a")

    assert cleaner.deleted == []
    assert call_order == ["delete_by_filter", "workspace", "document", "delete_by_filter"]


@pytest.mark.asyncio
async def test_a_failed_row_removal_keeps_the_original() -> None:
    dispatcher, cleaner, _, document_repo, _ = _dispatcher_recording_delete()
    document_repo.remove_file_from_partition = AsyncMock(side_effect=RuntimeError("database unavailable"))

    with pytest.raises(RuntimeError, match="database unavailable"):
        await dispatcher.delete_file("file-1", "tenant-a")

    assert cleaner.deleted == []


@pytest.mark.asyncio
async def test_the_original_goes_even_when_the_leftover_vector_cleanup_fails() -> None:
    dispatcher, cleaner, _, _, vector_store = _dispatcher_recording_delete()
    vector_store.delete_by_filter = AsyncMock(side_effect=[2, RuntimeError("milvus down")])

    with pytest.raises(RuntimeError, match="milvus down"):
        await dispatcher.delete_file("file-1", "tenant-a")

    # Its retry would find no row, hence no source: the original had to go now.
    assert cleaner.deleted == [["/data/1_report.pdf"]]


# --- a copy gets its own object of the original ----------------------------------------------------


def _copying_dispatcher(store, *, document_repo=None, vector_store=None):
    from services.workers.dispatcher import WorkerDispatcher

    return WorkerDispatcher(
        pool=_pool_with_ref(object()),
        task_state_manager=_task_state_manager(),
        completion_tracker=_completion_tracker(),
        vector_store=vector_store or _vector_store(),
        document_repo=document_repo or _document_repo(),
        workspace_repo=_workspace_repo(),
        collection="default",
        upload_store=store,
    )


async def _source_row(store, document_repo, *, key: str | None = None, data: bytes = b"%PDF original") -> str:
    """Store the source file's original and point its catalog row at it; return its key."""
    key = key or object_keys.original_key("tenant-a", "file-1", object_keys.new_upload_id(), ".pdf")
    await store.put_bytes(key, data)
    document_repo.get_file_metadata.return_value = {
        **document_repo.get_file_metadata.return_value,
        "source": store.source_for(key),
    }
    return key


async def _copy_into_tenant_b(dispatcher) -> None:
    await dispatcher.copy_file("file-1", {"file_id": "copy-1", "partition": "tenant-b"}, "tenant-a", user={"id": 7})


@pytest.mark.asyncio
async def test_a_copy_gets_its_own_object_named_on_its_row_and_chunks(memory_object_store) -> None:
    document_repo, vector_store = _document_repo(), _vector_store()
    source_key = await _source_row(memory_object_store, document_repo)

    await _copy_into_tenant_b(
        _copying_dispatcher(memory_object_store, document_repo=document_repo, vector_store=vector_store)
    )

    (copy_key,) = set(memory_object_store.objects) - {source_key}
    parsed = object_keys.parse_key(copy_key)
    assert (parsed.prefix, parsed.partition, parsed.file_id, parsed.suffix) == (
        "originals",
        "tenant-b",
        "copy-1",
        ".pdf",
    )
    assert memory_object_store.objects[copy_key][0] == b"%PDF original"
    copy_source = memory_object_store.source_for(copy_key)
    copy_row = document_repo.add_file_to_partition.call_args.kwargs["file_metadata"]
    assert (copy_row["object_key"], copy_row["source"]) == (copy_key, copy_source)
    entities = vector_store.insert_entities.call_args.args[0]
    assert {(entity["object_key"], entity["source"]) for entity in entities} == {(copy_key, copy_source)}
    # Deleting either file now never takes the other's original.
    await memory_object_store.delete(copy_key)
    assert source_key in memory_object_store.objects


@pytest.mark.asyncio
async def test_a_copy_of_a_file_stored_before_the_object_store_keeps_its_suffix(tmp_path) -> None:
    store = FsObjectStore(tmp_path / "data")
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "1713700000000_a1b2_report.pdf").write_bytes(b"%PDF legacy")
    document_repo = _document_repo()
    document_repo.get_file_metadata.return_value = {
        **document_repo.get_file_metadata.return_value,
        "source": str((tmp_path / "data").resolve() / "1713700000000_a1b2_report.pdf"),
    }

    await _copy_into_tenant_b(_copying_dispatcher(store, document_repo=document_repo))

    copy_source = document_repo.add_file_to_partition.call_args.kwargs["file_metadata"]["source"]
    copy_key = store.key_for_source(copy_source)
    assert object_keys.parse_key(copy_key).suffix == ".pdf"
    assert Path(copy_source).read_bytes() == b"%PDF legacy"
    assert (tmp_path / "data" / "1713700000000_a1b2_report.pdf").exists()


@pytest.mark.parametrize("source", ["gone", "outside", None], ids=["object-gone", "not-in-the-store", "no-source"])
@pytest.mark.asyncio
async def test_a_copy_of_a_file_with_no_original_keeps_its_source(memory_object_store, source) -> None:
    # SAVE_UPLOADED_FILES=false deletes the original once the file is indexed.
    document_repo, vector_store = _document_repo(), _vector_store()
    sources = {
        "gone": memory_object_store.source_for(
            object_keys.original_key("tenant-a", "file-1", object_keys.new_upload_id(), ".pdf")
        ),
        "outside": "/srv/old-data-dir/1713700000000_a1b2_report.pdf",
    }
    if source is not None:
        document_repo.get_file_metadata.return_value = {
            **document_repo.get_file_metadata.return_value,
            "source": sources[source],
        }

    await _copy_into_tenant_b(
        _copying_dispatcher(memory_object_store, document_repo=document_repo, vector_store=vector_store)
    )

    assert memory_object_store.objects == {}
    assert document_repo.add_file_to_partition.call_args.kwargs["file_metadata"].get("source") == sources.get(source)
    assert all("source" not in entity for entity in vector_store.insert_entities.call_args.args[0])


@pytest.mark.asyncio
async def test_a_copy_of_an_upload_not_kept_names_it_and_keeps_no_original(memory_object_store) -> None:
    # SAVE_UPLOADED_FILES=false: the source's upload goes once its job ends,
    # and a copy made just before must not keep one for good.
    document_repo, vector_store = _document_repo(), _vector_store()
    upload = object_keys.upload_key(object_keys.new_upload_id(), ".pdf")
    source_key = await _source_row(memory_object_store, document_repo, key=upload)

    await _copy_into_tenant_b(
        _copying_dispatcher(memory_object_store, document_repo=document_repo, vector_store=vector_store)
    )

    assert set(memory_object_store.objects) == {source_key}
    copy_row = document_repo.add_file_to_partition.call_args.kwargs["file_metadata"]
    assert copy_row["source"] == memory_object_store.source_for(source_key)
    assert all("source" not in entity for entity in vector_store.insert_entities.call_args.args[0])


@pytest.mark.asyncio
async def test_a_copy_finds_its_sources_original_by_key_wherever_its_source_points(memory_object_store) -> None:
    document_repo, vector_store = _document_repo(), _vector_store()
    source_key = await _source_row(memory_object_store, document_repo)
    document_repo.get_file_metadata.return_value = {
        **document_repo.get_file_metadata.return_value,
        "object_key": source_key,
        "source": "/old/mount/report.pdf",
    }

    await _copy_into_tenant_b(
        _copying_dispatcher(memory_object_store, document_repo=document_repo, vector_store=vector_store)
    )

    (copy_key,) = set(memory_object_store.objects) - {source_key}
    assert document_repo.add_file_to_partition.call_args.kwargs["file_metadata"]["object_key"] == copy_key


# Failures of the catalog write. Whatever the failure, the copy reads its row
# back: none, or another write's, means nothing of this copy was written.
_CATALOG_WRITE_FAILURES = {
    "fence-lost": FileFenceLostError("copy-1", "tenant-b"),
    "quota": OpenRAGError("File quota exceeded.", code="FILE_QUOTA_EXCEEDED", status_code=403),
    "deadlock": asyncpg.DeadlockDetectedError("deadlock detected"),
    "no-connection": CatalogWriteNotStartedError("The catalog could not be reached to begin the write."),
    "connection-lost": asyncpg.ConnectionDoesNotExistError("connection was closed in the middle of operation"),
    # Cancelled waiting for a connection of an exhausted pool, or once it began.
    "cancelled": asyncio.CancelledError(),
}


@pytest.mark.parametrize("where", ["chunks", *_CATALOG_WRITE_FAILURES])
@pytest.mark.asyncio
async def test_a_copy_that_fails_before_its_row_is_in_deletes_its_object_and_chunks(memory_object_store, where) -> None:
    document_repo, vector_store = _document_repo(), _vector_store()
    source_key = await _source_row(memory_object_store, document_repo)
    if where == "chunks":
        failure = vector_store.insert_entities.side_effect = RuntimeError("milvus down")
    else:
        failure = document_repo.add_file_to_partition.side_effect = _CATALOG_WRITE_FAILURES[where]

    with pytest.raises(type(failure)):
        await _copy_into_tenant_b(
            _copying_dispatcher(memory_object_store, document_repo=document_repo, vector_store=vector_store)
        )

    assert set(memory_object_store.objects) == {source_key}
    vector_store.delete_by_filter.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["chunks", "catalog"])
async def test_a_copy_whose_catalog_write_never_began_cleans_up_without_reading_its_row(
    memory_object_store, where
) -> None:
    # The database is still down when the copy would read its row back: the
    # write that never began is known to have written nothing all the same.
    document_repo, vector_store = _document_repo(), _vector_store()
    source_key = await _source_row(memory_object_store, document_repo)
    failure = ConnectionError("insert failed") if where == "chunks" else CatalogWriteNotStartedError("no connection")
    if where == "chunks":
        vector_store.insert_entities.side_effect = failure
    else:
        document_repo.add_file_to_partition.side_effect = failure
    source_row = document_repo.get_file_metadata.return_value

    async def read_back(file_id, _partition):
        if file_id == "copy-1":
            raise ConnectionError("database unreachable")
        return source_row

    document_repo.get_file_metadata.side_effect = read_back

    with pytest.raises(type(failure)):
        await _copy_into_tenant_b(
            _copying_dispatcher(memory_object_store, document_repo=document_repo, vector_store=vector_store)
        )

    assert set(memory_object_store.objects) == {source_key}
    vector_store.delete_by_filter.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_copy_onto_an_id_another_file_holds_is_refused_and_leaves_nothing(memory_object_store) -> None:
    # Another file took the id after the copy checked it: the catalog declines
    # the row, and the copy answers 409, not 201, taking away its own object
    # and the chunks it marked, never the other file's.
    from services.workers.stages.store import INDEXING_TASK_ID_METADATA_KEY

    document_repo, vector_store = _document_repo(), _vector_store()
    source_key = await _source_row(memory_object_store, document_repo)
    document_repo.add_file_to_partition.return_value = False
    document_repo.file_exists_in_partition.side_effect = [False, True]

    with pytest.raises(ConflictError) as refused:
        await _copy_into_tenant_b(
            _copying_dispatcher(memory_object_store, document_repo=document_repo, vector_store=vector_store)
        )

    assert refused.value.status_code == 409
    assert set(memory_object_store.objects) == {source_key}
    (claim_token,) = {
        entity[INDEXING_TASK_ID_METADATA_KEY] for entity in vector_store.insert_entities.call_args.args[0]
    }
    vector_store.delete_by_filter.assert_awaited_once_with(
        {"partition": "tenant-b", "file_id": "copy-1", INDEXING_TASK_ID_METADATA_KEY: claim_token}
    )


@pytest.mark.parametrize(
    "interruption",
    [asyncio.CancelledError(), ObjectStoreError("Filesystem error on the copy.")],
    ids=["cancelled", "failed"],
)
@pytest.mark.asyncio
async def test_a_copy_interrupted_once_its_object_is_written_deletes_it(memory_object_store, interruption) -> None:
    # A filesystem copy cancelled midway runs to its end in its thread, then
    # raises: the object is written, and copy_file never learns its key.
    document_repo = _document_repo()
    source_key = await _source_row(memory_object_store, document_repo)
    copy = memory_object_store.copy

    async def copy_then_interrupt(src: str, dst: str) -> Any:
        await copy(src, dst)
        raise interruption

    memory_object_store.copy = copy_then_interrupt

    with pytest.raises(type(interruption)):
        await _copy_into_tenant_b(_copying_dispatcher(memory_object_store, document_repo=document_repo))

    assert set(memory_object_store.objects) == {source_key}
    document_repo.add_file_to_partition.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_copy_does_not_copy_an_original_stored_for_another_file(memory_object_store) -> None:
    # A key a client could set before the upgrade: another file's original.
    document_repo = _document_repo()
    other = object_keys.original_key("tenant-c", "secret", object_keys.new_upload_id(), ".pdf")
    await _source_row(memory_object_store, document_repo, key=other)

    await _copy_into_tenant_b(_copying_dispatcher(memory_object_store, document_repo=document_repo))

    assert set(memory_object_store.objects) == {other}


@pytest.mark.asyncio
async def test_a_copy_cancelled_by_an_anyio_scope_still_removes_what_it_wrote(memory_object_store) -> None:
    # An MCP tool call runs in an anyio cancel scope, which cancels every await
    # of the task once it is cancelled, the copy's own clean-up included.
    import anyio

    document_repo, vector_store = _document_repo(), _vector_store()
    source_key = await _source_row(memory_object_store, document_repo)
    source_row = document_repo.get_file_metadata.return_value

    async def read_row(file_id: str, _partition: str, *, wait_for_insert: bool = False) -> dict | None:
        assert wait_for_insert == (file_id == "copy-1")
        await asyncio.sleep(0)
        return None if file_id == "copy-1" else source_row

    document_repo.get_file_metadata.side_effect = read_row
    dispatcher = _copying_dispatcher(memory_object_store, document_repo=document_repo, vector_store=vector_store)

    with anyio.CancelScope() as scope:

        async def insert_then_cancel(*_args: Any, **_kwargs: Any) -> None:
            scope.cancel()
            await asyncio.sleep(0)

        document_repo.add_file_to_partition.side_effect = insert_then_cancel
        await _copy_into_tenant_b(dispatcher)

    assert scope.cancelled_caught
    assert set(memory_object_store.objects) == {source_key}
    vector_store.delete_by_filter.assert_awaited_once()


@pytest.mark.parametrize(
    "lost",
    [
        asyncpg.ConnectionDoesNotExistError("connection was closed in the middle of operation"),
        ServiceUnavailableError("catalog unavailable"),
        asyncio.CancelledError(),
    ],
    ids=["connection-lost", "wrapped-503", "cancelled"],
)
@pytest.mark.asyncio
async def test_a_copy_whose_row_is_in_despite_the_error_keeps_its_object_and_chunks(memory_object_store, lost) -> None:
    # The database applied the COMMIT, then the connection failed, or the
    # caller was cancelled, before its answer came back: the row is in, and
    # must not name a deleted object nor count chunks that are gone.
    document_repo, vector_store = _document_repo(), _vector_store()
    source_key = await _source_row(memory_object_store, document_repo)
    source_row = document_repo.get_file_metadata.return_value
    committed: dict[str, Any] = {}

    async def commit_then_lose_the_connection(**row: Any) -> bool:
        committed.update(row)
        raise lost

    async def read_row(file_id: str, _partition: str, *, wait_for_insert: bool = False) -> dict | None:
        assert wait_for_insert == (file_id == "copy-1")
        if file_id == "copy-1":
            return {"file_id": "copy-1", "indexed_at": committed["indexed_at"].isoformat()} if committed else None
        return source_row

    document_repo.add_file_to_partition.side_effect = commit_then_lose_the_connection
    document_repo.get_file_metadata = AsyncMock(side_effect=read_row)

    with pytest.raises(type(lost)):
        await _copy_into_tenant_b(
            _copying_dispatcher(memory_object_store, document_repo=document_repo, vector_store=vector_store)
        )

    copy_key = committed["file_metadata"]["object_key"]
    assert copy_key not in (None, source_key)
    assert set(memory_object_store.objects) == {source_key, copy_key}
    assert committed["chunk_count"] == len(vector_store.insert_entities.await_args.args[0])
    vector_store.delete_by_filter.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_failed_copy_cancelled_while_its_object_is_deleted_still_deletes_it(memory_object_store) -> None:
    # The client goes away while the failed copy's object is being deleted.
    document_repo, vector_store = _document_repo(), _vector_store()
    source_key = await _source_row(memory_object_store, document_repo)
    vector_store.insert_entities.side_effect = RuntimeError("milvus down")
    deleting, release = asyncio.Event(), asyncio.Event()
    delete = memory_object_store.delete

    async def slow_delete(key: str) -> None:
        deleting.set()
        await release.wait()
        await delete(key)

    memory_object_store.delete = slow_delete
    copy = asyncio.create_task(
        _copy_into_tenant_b(
            _copying_dispatcher(memory_object_store, document_repo=document_repo, vector_store=vector_store)
        )
    )
    await deleting.wait()
    copy.cancel()
    await asyncio.sleep(0)
    release.set()

    with pytest.raises(asyncio.CancelledError):
        await copy
    assert set(memory_object_store.objects) == {source_key}


@pytest.mark.parametrize("with_original", [True, False])
@pytest.mark.asyncio
async def test_a_copy_target_no_key_can_hold_is_refused_before_anything_is_written(
    memory_object_store, with_original
) -> None:
    document_repo, vector_store = _document_repo(), _vector_store()
    source_key = await _source_row(memory_object_store, document_repo) if with_original else None
    dispatcher = _copying_dispatcher(memory_object_store, document_repo=document_repo, vector_store=vector_store)

    with pytest.raises(InvalidObjectKeyError) as exc:
        await dispatcher.copy_file(
            "file-1", {"file_id": "c" * 192, "partition": "tenant-b"}, "tenant-a", user={"id": 7}
        )

    assert exc.value.status_code == 400
    assert set(memory_object_store.objects) == ({source_key} if with_original else set())
    vector_store.insert_entities.assert_not_called()
    document_repo.add_file_to_partition.assert_not_called()


@pytest.mark.asyncio
async def test_copy_excludes_stale_task_chunks_before_reembedding() -> None:
    row = {"file_id": "file-1", "partition": "a", "indexed_at": "1999-01-01T00:00:00Z", "vector_e5": [0.1, 0.2]}
    rows = [
        {**row, "_id": 1, "text": "legacy"},
        {**row, "_id": 2, "text": "stale", "_openrag_indexing_task_id": "old"},
        {**row, "_id": 3, "text": "live", "_openrag_indexing_task_id": "new", "indexed_at": "2000-01-01T00:00:00Z"},
        {**row, "_id": 4, "text": "current unmarked", "indexed_at": "2000-01-01T00:00:00Z"},
    ]
    embedder = _CopyEmbedder()
    store = await _copy(rows, embedder)
    assert embedder.calls == [["live", "current unmarked"]]
    assert [r["text"] for r in store.insert_entities.await_args.args[0]] == ["live", "current unmarked"]


@pytest.mark.asyncio
async def test_copy_keeps_unmarked_chunks_when_none_carries_the_source_stamp() -> None:
    # A backfilled catalog time matches none of an older file's chunks.
    row = {"file_id": "file-1", "partition": "a", "vector_e5": [0.1, 0.2]}
    rows = [
        {**row, "_id": 1, "text": "first", "indexed_at": "1999-01-01T00:00:00Z"},
        {**row, "_id": 2, "text": "second", "indexed_at": "1999-01-01T00:00:01Z"},
        {**row, "_id": 3, "text": "stale", "_openrag_indexing_task_id": "old", "indexed_at": "1999-01-01T00:00:02Z"},
    ]
    store = await _copy(rows, _CopyEmbedder())
    assert [r["text"] for r in store.insert_entities.await_args.args[0]] == ["first", "second"]


@pytest.mark.asyncio
async def test_copy_keeps_marked_chunks_when_source_stamp_is_invalid() -> None:
    repo = _document_repo()
    repo.get_file_metadata.return_value["indexed_at"] = "bad date"
    row = {
        "file_id": "file-1",
        "partition": "a",
        "indexed_at": "1999-01-01T00:00:00Z",
        "vector_e5": [0.1, 0.2],
        "_openrag_indexing_task_id": "old",
        "text": "legacy",
        "_id": 1,
    }
    store = await _copy([row], _CopyEmbedder(), repo=repo)
    assert [r["text"] for r in store.insert_entities.await_args.args[0]] == ["legacy"]


def _replaced_file_repo() -> MagicMock:
    repo = _document_repo()
    repo.get_file_metadata = AsyncMock(
        return_value={
            "file_id": "file-1",
            "partition": "tenant-a",
            "indexed_at": "2024-03-01T00:05:00+00:00",
            "filename": "report-v1.pdf",
            "mimetype": "application/pdf",
            "created_at": "2024-03-01T00:00:00+00:00",
            "title": "Annual report",
            "doc_rev": "3-abc",
            "relationship_id": "thread-7",
        }
    )
    return repo


async def _dispatch_replace(repo: MagicMock, metadata: dict[str, Any], *, replace: bool = True, tsm=None):
    from services.workers.dispatcher import WorkerDispatcher

    pool = _pool_with_ref(object())
    tsm = tsm or _task_state_manager()
    dispatcher = WorkerDispatcher(
        pool=pool,
        task_state_manager=tsm,
        completion_tracker=_completion_tracker(),
        vector_store=_vector_store(),
        document_repo=repo,
        workspace_repo=_workspace_repo(),
        collection="default",
    )
    await dispatcher.dispatch_indexing(
        path="/data/report-v2.docx",
        metadata=metadata,
        partition="tenant-a",
        user={"id": 42},
        workspace_ids=None,
        replace=replace,
    )
    return pool.submit.remote.await_args.kwargs, tsm.set_queued_details_v2.remote.await_args.kwargs


@pytest.mark.asyncio
async def test_a_replace_indexes_the_previous_versions_metadata_under_the_requests() -> None:
    request = {"file_id": "file-1", "filename": "report-v2.docx", "title": "Annual report, revised"}
    repo = _replaced_file_repo()

    submitted, _queued = await _dispatch_replace(repo, request)

    repo.get_file_metadata.assert_awaited_once_with("file-1", "tenant-a")
    # relationship_id is a catalog column too: the worker writes it from this metadata.
    assert submitted["metadata"] == {
        "created_at": "2024-03-01T00:00:00+00:00",
        "doc_rev": "3-abc",
        "relationship_id": "thread-7",
        "file_id": "file-1",
        "filename": "report-v2.docx",
        "title": "Annual report, revised",
    }


@pytest.mark.asyncio
async def test_a_replace_echoes_and_records_only_the_metadata_the_caller_sent() -> None:
    request = {"file_id": "file-1", "filename": "report-v2.docx", "author": "alice"}

    submitted, queued = await _dispatch_replace(_replaced_file_repo(), request)

    # A revision marker the replace didn't send is the previous version's: the
    # callback must not echo it back as this one's.
    assert submitted["callback_metadata"] == request
    assert "doc_rev" not in queued["metadata"]
    assert queued["metadata"]["author"] == "alice"


@pytest.mark.asyncio
async def test_a_replace_with_nothing_to_keep_sends_the_worker_the_request_alone() -> None:
    repo = _document_repo()
    repo.get_file_metadata = AsyncMock(return_value={"file_id": "file-1", "partition": "tenant-a"})
    request = {"file_id": "file-1", "filename": "report-v2.docx"}

    submitted, _queued = await _dispatch_replace(repo, request)

    assert submitted["metadata"] == request
    assert "callback_metadata" not in submitted


@pytest.mark.asyncio
async def test_an_upload_does_not_read_the_catalog_for_metadata_to_keep() -> None:
    repo = _replaced_file_repo()

    submitted, _queued = await _dispatch_replace(repo, {"file_id": "file-1"}, replace=False)

    repo.get_file_metadata.assert_not_awaited()
    assert submitted["metadata"] == {"file_id": "file-1"}
    assert "callback_metadata" not in submitted


@pytest.mark.asyncio
async def test_a_replace_reads_the_metadata_it_keeps_only_once_admitted() -> None:
    """Read before admission, the row could be deleted and its file_id reused unseen by the delete."""
    repo = _replaced_file_repo()
    tsm = _task_state_manager()
    steps = MagicMock()
    steps.attach_mock(tsm.set_queued_details_v2.remote, "admit")
    steps.attach_mock(repo.get_file_metadata, "read")
    steps.attach_mock(tsm.begin_worker_submission.remote, "submit")

    await _dispatch_replace(repo, {"file_id": "file-1"}, tsm=tsm)

    assert [name for name, _, _ in steps.mock_calls] == ["admit", "read", "submit"]


@pytest.mark.asyncio
async def test_a_replace_refused_at_admission_reads_nothing() -> None:
    from services.workers.task_state import QUEUE_REFUSED_FILE_DELETING

    repo = _replaced_file_repo()
    tsm = _task_state_manager()
    tsm.set_queued_details_v2.remote.return_value = _queue_refused(QUEUE_REFUSED_FILE_DELETING)

    with pytest.raises(ConflictError) as caught:
        await _dispatch_replace(repo, {"file_id": "file-1"}, tsm=tsm)

    assert caught.value.code == "DOCUMENT_DELETE_IN_PROGRESS"
    repo.get_file_metadata.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_replace_whose_read_fails_settles_its_admitted_task() -> None:
    from core.models.catalog import DocumentStatus
    from core.utils.exceptions import indexing_worker_may_be_running
    from services.workers.dispatcher import WorkerDispatcher

    repo = _document_repo()
    repo.get_file_metadata = AsyncMock(side_effect=OSError("catalog down"))
    tsm = _task_state_manager()
    jobs = _JobRepoSpy()
    pool = _pool_with_ref(object())
    dispatcher = WorkerDispatcher(
        pool=pool,
        task_state_manager=tsm,
        completion_tracker=_completion_tracker(),
        vector_store=_vector_store(),
        document_repo=repo,
        workspace_repo=_workspace_repo(),
        collection="default",
        job_repo=jobs,
    )

    with pytest.raises(OSError, match="catalog down") as caught:
        await dispatcher.dispatch_indexing(
            path="/data/report.txt",
            metadata={"file_id": "file-1", "content_sha256": "abc123"},
            partition="tenant-a",
            user={"id": 42},
            workspace_ids=None,
            replace=True,
            task_id="task-1",
        )

    pool.submit.remote.assert_not_awaited()
    # Nothing else settles the admitted task: the completion tracker never saw it.
    assert tsm.set_failed_if_not_cancelled.remote.await_args.args[0] == "task-1"
    assert [job.status for job in jobs.saved] == [DocumentStatus.QUEUED, DocumentStatus.FAILED]
    repo.release_content_sha256_claim.assert_awaited_once_with(
        file_id="file-1",
        partition="tenant-a",
        content_sha256="abc123",
        claim_token="task:task-1",
    )
    # No worker can run: the router may discard the upload.
    assert indexing_worker_may_be_running(caught.value) is False


class _InProcessActor:
    """A Ray actor class run in this process, behind a handle's ``method.remote(...)``."""

    def __init__(self, instance: Any) -> None:
        self.instance = instance
        self._ray_actor_method_names = frozenset(
            name for name in dir(type(instance)) if not name.startswith("_") and callable(getattr(instance, name))
        )

    def __getattr__(self, name: str) -> Any:
        method = getattr(self.instance, name)

        async def remote(*args: Any, **kwargs: Any) -> Any:
            result = method(*args, **kwargs)
            return await result if inspect.isawaitable(result) else result

        return MagicMock(remote=remote)


@pytest.mark.asyncio
async def test_a_replace_whose_file_is_deleted_once_admitted_never_reaches_the_catalog() -> None:
    """Without Postgres fences, a delete stops the admitted replace before its worker runs.

    The replace read the row before the delete removed it. Had it read before
    admission, the delete would not have seen it, and its worker would have
    written that row's metadata (``relationship_id`` among it) onto whatever file
    took the ``file_id`` next.
    """
    from services.workers.dispatcher import WorkerDispatcher
    from services.workers.task_state import TaskStateManager

    manager = TaskStateManager.__ray_metadata__.modified_class()
    repo = _replaced_file_repo()
    stored = await repo.get_file_metadata("file-1", "tenant-a")
    pool = _pool_with_ref(object())
    dispatcher = WorkerDispatcher(
        pool=pool,
        task_state_manager=_InProcessActor(manager),
        completion_tracker=_completion_tracker(),
        vector_store=_vector_store(),
        document_repo=repo,
        workspace_repo=_workspace_repo(),
        collection="default",
        timeout=_DELETE_BUDGET,
    )

    async def read_then_delete(file_id: str, partition: str) -> dict[str, Any]:
        await dispatcher.delete_file(file_id, partition)
        return stored

    repo.get_file_metadata = AsyncMock(side_effect=read_then_delete)

    with _straight_to_final_check(), pytest.raises(RuntimeError, match="rejected before worker submission"):
        await dispatcher.dispatch_indexing(
            path="/data/report-v2.docx",
            metadata={"file_id": "file-1", "filename": "report-v2.docx"},
            partition="tenant-a",
            user={"id": 42},
            workspace_ids=None,
            replace=True,
            task_id="task-1",
        )

    repo.remove_file_from_partition.assert_awaited_once_with(file_id="file-1", partition="tenant-a")
    pool.submit.remote.assert_not_awaited()
    assert await manager.get_state("task-1") == "FAILED"


class _DroppingJobRepo(_JobRepoSpy):
    """Records each drop of a file's kept callbacks, in the order of the delete's steps."""

    def __init__(self, events: list[str], *, drop_error: Exception | None = None):
        super().__init__()
        self.events = events
        self.drops: list[tuple[str, str | None]] = []
        self._drop_error = drop_error

    async def drop_ray_callbacks_for(self, partition, file_id=None):
        self.drops.append((partition, file_id))
        self.events.append("drop")
        if self._drop_error is not None:
            raise self._drop_error
        return 1


def _recording_delete(monkeypatch, events: list[str], jobs) -> Any:
    """A dispatcher whose delete records its fences, its cancel, its drops and its row delete in *events*."""
    import services.workers.dispatcher as module

    async def cancel(_tsm, *, partition, file_id, timeout):
        events.append("cancel")
        return 0

    def recording(name: str, result: Any = None) -> MagicMock:
        return _remote_mock_with(lambda **_: events.append(name) or result)

    monkeypatch.setattr(module, "cancel_active_indexing_tasks", cancel)
    tsm = _task_state_manager()
    tsm.begin_file_delete = recording("begin_file_delete")
    tsm.end_file_delete = recording("end_file_delete")
    dispatcher = _dispatcher_with_job_repo(tsm, jobs)
    fences = dispatcher._file_fences
    acquire, release = fences.acquire_for_delete, fences.release

    async def acquire_for_delete(**kwargs):
        events.append("acquire_fence")
        return await acquire(**kwargs)

    async def release_fence(**kwargs):
        events.append("release_fence")
        return await release(**kwargs)

    fences.acquire_for_delete, fences.release = acquire_for_delete, release_fence
    dispatcher._document_repo.remove_file_from_partition = AsyncMock(side_effect=lambda *a, **k: events.append("row"))
    return dispatcher


def _remote_mock_with(side_effect) -> MagicMock:
    method = MagicMock()
    method.remote = AsyncMock(side_effect=side_effect)
    return method


# Both fences are held from before the first drop to after the second.
_FENCED_DELETE = [
    "begin_file_delete",
    "acquire_fence",
    "drop",
    "cancel",
    "drop",
    "row",
    "release_fence",
    "end_file_delete",
]


@pytest.mark.asyncio
async def test_delete_file_drops_the_files_kept_callbacks_around_the_cancel(monkeypatch) -> None:
    """A file's delete sends no callback for its tasks (#1535), whatever the cancel did to them: inside both fences."""
    events: list[str] = []
    jobs = _DroppingJobRepo(events)
    dispatcher = _recording_delete(monkeypatch, events, jobs)

    await dispatcher.delete_file("file-1", "tenant-a")

    assert events == _FENCED_DELETE
    assert jobs.drops == [("tenant-a", "file-1"), ("tenant-a", "file-1")]


@pytest.mark.asyncio
async def test_delete_file_still_deletes_when_dropping_its_callbacks_fails(monkeypatch) -> None:
    """Best effort, like every job-history write: the delete must not fail on it."""
    events: list[str] = []
    dispatcher = _recording_delete(
        monkeypatch, events, _DroppingJobRepo(events, drop_error=RuntimeError("postgres is down"))
    )

    with patch("services.workers.dispatcher.logger") as mock_logger:
        await dispatcher.delete_file("file-1", "tenant-a")

    assert events == _FENCED_DELETE
    warnings = [c.args[0] for c in mock_logger.warning.call_args_list]
    assert warnings.count("Failed to drop a deleted file's kept indexing callbacks") == 2
