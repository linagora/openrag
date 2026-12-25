"""The add-file and replace routes: where the upload goes, and what a rejection leaves.

``store_upload`` raises ``ValidationError`` (e.g. 413 for an oversize upload)
which is an ``OpenRAGError``. Regression guard: the route's broad ``except
Exception`` must not mask that as a 500 — the OpenRAGError handler should map
it to its real status. A store that fails is a generic 500 that names no path.
"""

import hashlib
import io
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from api.dependencies.auth import check_user_file_quota, require_partition_editor
from api.dependencies.files import validate_file_format, validate_file_id, validate_metadata
from api.error_handlers import register_error_handlers
from api.routers.admin.indexing import router as indexer_router
from core.utils import object_keys
from core.utils.exceptions import (
    ConflictError,
    ObjectStoreError,
    ObjectStoreUnavailableError,
    mark_indexing_worker_may_be_running,
)
from di.providers import get_auth_service, get_config, get_indexing_service, get_job_service, get_upload_store
from fastapi import FastAPI, UploadFile
from services.orchestrators.auth_service import AuthService
from services.orchestrators.indexing_service import IndexingService
from services.storage.fs_object_store import FsObjectStore


class _FakeIndexingService:
    async def file_exists(self, file_id: str, partition: str) -> bool:
        return False

    async def add_file(self, **_kwargs):
        raise ConflictError(
            "This document already exists in partition 'p1'.",
            code="DOCUMENT_CONTENT_EXISTS",
            existing_file_id="existing-file",
        )

    async def get_workspace(self, _partition: str, _workspace_id: str):
        return None


class _FileIndexingService(_FakeIndexingService):
    async def add_file(self, **_kwargs):
        raise ConflictError(
            "File 'f1' is already being indexed in partition 'p1'.",
            code="DOCUMENT_INDEXING_IN_PROGRESS",
            existing_task_id="task-running",
        )


class _FileDeletingService(_FakeIndexingService):
    async def add_file(self, **_kwargs):
        raise ConflictError(
            "File 'f1' is being deleted from partition 'p1'.",
            code="DOCUMENT_DELETE_IN_PROGRESS",
        )


class _DispatchFailureService(_FakeIndexingService):
    async def add_file(self, **_kwargs):
        raise RuntimeError("dispatcher unavailable")


class _RecordingService(_FakeIndexingService):
    """Queues the task and records what the route handed it."""

    def __init__(self, *, exists: bool = False) -> None:
        self.exists = exists
        self.calls: list[dict] = []

    async def file_exists(self, file_id: str, partition: str) -> bool:
        return self.exists

    async def add_file(self, **kwargs):
        self.calls.append(kwargs)
        return "task-1"


class _ExistingFileService(_FakeIndexingService):
    def __init__(self) -> None:
        super().__init__()
        self.dispatched = False

    async def file_exists(self, file_id: str, partition: str) -> bool:
        return True

    async def add_file(self, **_kwargs):
        self.dispatched = True
        return "unexpected-task"


class _FakeJobService:
    """Owns the running task the fence names, unless told the lookup fails."""

    def __init__(self, *, owner_id: int | None = 1, error: Exception | None = None) -> None:
        self._owner_id = owner_id
        self._error = error

    async def get_task_details(self, task_id: str, *, require_owner_identity: bool = False) -> dict | None:
        if self._error is not None:
            raise self._error
        return {"task_id": task_id, "user_id": self._owner_id}


def _empty_metadata() -> dict:
    return {}


def _stored(tmp_path) -> list[str]:
    """Uploads left in the data directory, the store's hidden metadata files left out."""
    root = tmp_path / "data"
    if not root.exists():
        return []
    return sorted(
        str(p.relative_to(root))
        for p in root.rglob("*")
        if p.is_file() and not any(part.startswith(".") for part in p.relative_to(root).parts)
    )


def _build_app(
    tmp_path,
    monkeypatch,
    content: bytes,
    *,
    service=None,
    deduplication_enabled=True,
    save_uploaded_files=True,
    user=None,
    job_service=None,
    store=None,
    filename="big.bin",
    max_upload_bytes=8,
) -> FastAPI:
    # Cap at ~8 bytes by default so a small upload trips the limit.
    monkeypatch.setattr("api.dependencies.files._max_upload_size_bytes", lambda: max_upload_bytes)

    app = FastAPI()
    register_error_handlers(app)
    app.include_router(indexer_router, prefix="/indexer")

    cfg = SimpleNamespace(
        paths=SimpleNamespace(data_dir=str(tmp_path / "data")),
        loader=SimpleNamespace(
            content_deduplication_enabled=deduplication_enabled, save_uploaded_files=save_uploaded_files
        ),
        server=SimpleNamespace(preferred_url_scheme="http"),
    )

    app.dependency_overrides[validate_file_id] = lambda: "f1"
    app.dependency_overrides[validate_file_format] = lambda: UploadFile(file=io.BytesIO(content), filename=filename)
    app.dependency_overrides[validate_metadata] = _empty_metadata
    app.dependency_overrides[require_partition_editor] = lambda: user or {"id": 1, "is_admin": True}
    app.dependency_overrides[get_job_service] = lambda: job_service or _FakeJobService()
    app.dependency_overrides[get_auth_service] = lambda: AuthService
    app.dependency_overrides[check_user_file_quota] = lambda: None
    app.dependency_overrides[get_config] = lambda: cfg
    app.dependency_overrides[get_indexing_service] = lambda: service or _FakeIndexingService()
    upload_store = store or FsObjectStore(tmp_path / "data")
    app.dependency_overrides[get_upload_store] = lambda: upload_store
    return app


class _CatalogOf:
    def __init__(self, *, exists: bool) -> None:
        self._exists = exists

    async def file_exists_in_partition(self, file_id: str, partition: str) -> bool:
        return self._exists


class _RecordingDispatcher:
    def __init__(self) -> None:
        self.dispatched: list[dict] = []

    async def dispatch_indexing(self, **kwargs):
        self.dispatched.append(kwargs)
        return "unexpected-task"


@pytest.mark.parametrize(("method", "exists"), [("post", False), ("put", True)], ids=["upload", "replace"])
@pytest.mark.asyncio
async def test_an_unreadable_pdf_is_refused_with_422_and_nothing_is_queued(
    tmp_path, monkeypatch, pdf_samples, method, exists
):
    """A truncated PDF used to be queued, then fail in the parser (#1490)."""
    dispatcher = _RecordingDispatcher()
    store = FsObjectStore(tmp_path / "data")
    service = IndexingService(
        document_repo=_CatalogOf(exists=exists), workspace_repo=None, dispatcher=dispatcher, upload_store=store
    )
    app = _build_app(
        tmp_path,
        monkeypatch,
        content=pdf_samples.truncated,
        service=service,
        store=store,
        filename="report.pdf",
        max_upload_bytes=0,
    )
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        resp = await client.request(method, "/indexer/partition/p1/file/f1", data={"_": "1"})

    assert resp.status_code == 422
    assert resp.json()["detail"] == "[INVALID_PDF]: The PDF could not be opened: the file is corrupt or truncated."
    assert dispatcher.dispatched == []
    assert _stored(tmp_path) == []


@pytest.mark.asyncio
async def test_add_file_oversize_returns_413_not_500(tmp_path, monkeypatch):
    app = _build_app(tmp_path, monkeypatch, content=b"x" * 100)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        resp = await client.post("/indexer/partition/p1/file/f1", data={"_": "1"})

    assert resp.status_code == 413


@pytest.mark.asyncio
async def test_put_file_oversize_returns_413_not_500(tmp_path, monkeypatch):
    app = _build_app(
        tmp_path,
        monkeypatch,
        content=b"x" * 100,
        service=_ExistingFileService(),
    )
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        resp = await client.put("/indexer/partition/p1/file/f1", data={"_": "1"})

    assert resp.status_code == 413


@pytest.mark.asyncio
async def test_add_file_duplicate_content_returns_409_and_removes_upload(tmp_path, monkeypatch):
    app = _build_app(tmp_path, monkeypatch, content=b"same")
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        resp = await client.post("/indexer/partition/p1/file/f1", data={"_": "1"})

    assert resp.status_code == 409
    assert resp.json()["extra"]["existing_file_id"] == "existing-file"
    assert _stored(tmp_path) == []


@pytest.mark.asyncio
async def test_add_file_already_indexing_returns_409_pointing_at_the_running_task(tmp_path, monkeypatch):
    """A client that retried after a timeout gets told where its first task is."""
    app = _build_app(tmp_path, monkeypatch, content=b"same", service=_FileIndexingService())
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        resp = await client.post("/indexer/partition/p1/file/f1", data={"_": "1"})

    assert resp.status_code == 409
    extra = resp.json()["extra"]
    assert extra["existing_task_id"] == "task-running"
    assert extra["task_status_url"].endswith("/task/task-running")
    assert _stored(tmp_path) == []


@pytest.mark.parametrize(
    ("user", "owner_id", "linked"),
    [
        ({"id": 7, "is_admin": False}, 7, True),
        ({"id": 1, "is_admin": True}, 7, True),
        ({"id": 8, "is_admin": False}, 7, False),
    ],
    ids=["task-owner", "admin", "another-editor"],
)
@pytest.mark.asyncio
async def test_add_file_already_indexing_links_the_task_only_for_whoever_may_read_it(
    tmp_path, monkeypatch, user, owner_id, linked
):
    """The task-status route serves only the owner or an admin; anyone else would follow a link into a 403."""
    app = _build_app(
        tmp_path,
        monkeypatch,
        content=b"same",
        service=_FileIndexingService(),
        user=user,
        job_service=_FakeJobService(owner_id=owner_id),
    )
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        resp = await client.post("/indexer/partition/p1/file/f1", data={"_": "1"})

    assert resp.status_code == 409
    extra = resp.json()["extra"]
    assert extra["existing_task_id"] == "task-running"
    assert ("task_status_url" in extra) is linked


@pytest.mark.asyncio
async def test_add_file_already_indexing_keeps_the_409_when_the_owner_lookup_fails(tmp_path, monkeypatch):
    app = _build_app(
        tmp_path,
        monkeypatch,
        content=b"same",
        service=_FileIndexingService(),
        job_service=_FakeJobService(error=RuntimeError("task state unavailable")),
    )
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        resp = await client.post("/indexer/partition/p1/file/f1", data={"_": "1"})

    assert resp.status_code == 409
    extra = resp.json()["extra"]
    assert extra["existing_task_id"] == "task-running"
    assert "task_status_url" not in extra


@pytest.mark.asyncio
async def test_add_file_invalid_workspace_is_rejected_before_upload_is_saved(tmp_path, monkeypatch):
    app = _build_app(tmp_path, monkeypatch, content=b"same")
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        resp = await client.post(
            "/indexer/partition/p1/file/f1",
            data={"workspace_ids": '["missing"]'},
        )

    assert resp.status_code == 404
    assert not (tmp_path / "data").exists()


@pytest.mark.parametrize("workspace_ids", ["null", "123", "[123]", "[null]", '["ok", 123]'])
@pytest.mark.asyncio
async def test_add_file_rejects_invalid_workspace_id_form_values(tmp_path, monkeypatch, workspace_ids):
    app = _build_app(tmp_path, monkeypatch, content=b"same")
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        resp = await client.post(
            "/indexer/partition/p1/file/f1",
            data={"workspace_ids": workspace_ids},
        )

    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_add_file_accepts_empty_workspace_id_array(tmp_path, monkeypatch):
    app = _build_app(tmp_path, monkeypatch, content=b"same")
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        resp = await client.post(
            "/indexer/partition/p1/file/f1",
            data={"workspace_ids": "[]"},
        )

    assert resp.status_code == 409


@pytest.mark.asyncio
async def test_add_file_dispatch_failure_removes_upload(tmp_path, monkeypatch):
    app = _build_app(
        tmp_path,
        monkeypatch,
        content=b"same",
        service=_DispatchFailureService(),
    )
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        resp = await client.post("/indexer/partition/p1/file/f1", data={"_": "1"})

    assert resp.status_code == 500
    assert _stored(tmp_path) == []


@pytest.mark.parametrize(
    "error",
    [OSError("private path: /srv/openrag/data"), ObjectStoreError("Filesystem error on 'originals/x': No space.")],
    ids=["unexpected", "store-error"],
)
@pytest.mark.asyncio
async def test_put_file_store_failure_returns_safe_error(tmp_path, monkeypatch, error):
    async def fail_store(*_args, **_kwargs):
        raise error

    monkeypatch.setattr("api.routers.admin.indexing.store_upload", fail_store)
    service = _ExistingFileService()
    app = _build_app(tmp_path, monkeypatch, content=b"replacement", service=service)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        resp = await client.put("/indexer/partition/p1/file/f1", data={"_": "1"})

    assert resp.status_code == 500
    assert resp.json() == {"detail": "Failed to save uploaded file."}
    assert "private path" not in resp.text and "originals" not in resp.text
    assert service.dispatched is False


@pytest.mark.asyncio
async def test_a_store_outage_on_upload_is_503(tmp_path, monkeypatch):
    async def unavailable(*_args, **_kwargs):
        raise ObjectStoreUnavailableError("Object store unavailable for 'originals/x': SlowDown.")

    monkeypatch.setattr("api.routers.admin.indexing.store_upload", unavailable)
    service = _ExistingFileService()
    app = _build_app(tmp_path, monkeypatch, content=b"replacement", service=service)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        resp = await client.put("/indexer/partition/p1/file/f1", data={"_": "1"})

    # An outage, not a failed file: the client may try again.
    assert resp.status_code == 503
    assert "originals" not in resp.text
    assert service.dispatched is False


@pytest.mark.parametrize("method", ["post", "put"])
@pytest.mark.parametrize("deduplication_enabled", [True, False])
@pytest.mark.asyncio
async def test_an_upload_is_stored_as_its_original_and_handed_to_the_task_by_source(
    tmp_path, monkeypatch, method, deduplication_enabled
):
    service = _RecordingService(exists=method == "put")
    app = _build_app(
        tmp_path,
        monkeypatch,
        content=b"%PDF-1",
        service=service,
        filename="report.pdf",
        deduplication_enabled=deduplication_enabled,
    )
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        resp = await getattr(client, method)("/indexer/partition/p1/file/f1", data={"_": "1"})

    assert resp.status_code == (201 if method == "post" else 202)
    (key,) = _stored(tmp_path)
    parsed = object_keys.parse_key(key)
    assert (parsed.prefix, parsed.partition, parsed.file_id, parsed.suffix) == ("originals", "p1", "f1", ".pdf")
    (call,) = service.calls
    # The row names the file by its key, and records its path as its source.
    assert call["object_key"] == key
    assert call["file_path"] == str((tmp_path / "data").resolve() / key)
    assert Path(call["file_path"]).read_bytes() == b"%PDF-1"
    assert call["file_size"] == 6
    # Always measured: the service drops it when deduplication is off.
    assert call["content_sha256"] == hashlib.sha256(b"%PDF-1").hexdigest()


@pytest.mark.asyncio
async def test_an_upload_not_kept_after_indexing_is_stored_under_uploads(tmp_path, monkeypatch):
    service = _RecordingService()
    app = _build_app(
        tmp_path, monkeypatch, content=b"%PDF-1", service=service, filename="report.pdf", save_uploaded_files=False
    )
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        resp = await client.post("/indexer/partition/p1/file/f1", data={"_": "1"})

    assert resp.status_code == 201
    (key,) = _stored(tmp_path)
    assert object_keys.parse_key(key).prefix == "uploads"
    assert service.calls[0]["file_path"] == str((tmp_path / "data").resolve() / key)


@pytest.mark.asyncio
async def test_a_file_id_no_key_can_hold_is_400_and_nothing_is_stored(tmp_path, monkeypatch):
    service = _RecordingService()
    app = _build_app(tmp_path, monkeypatch, content=b"%PDF-1", service=service, filename="report.pdf")
    app.dependency_overrides[validate_file_id] = lambda: "f" * 192
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        resp = await client.post("/indexer/partition/p1/file/" + "f" * 192, data={"_": "1"})

    assert resp.status_code == 400
    assert _stored(tmp_path) == [] and service.calls == []


class _UnknownOutcomeService(_FakeIndexingService):
    """Dispatcher gave up on the submit RPC but a worker may already be live."""

    async def add_file(self, **_kwargs):
        exc = TimeoutError("submit timed out")
        mark_indexing_worker_may_be_running(exc)
        raise exc


class _UnknownOutcomePutService(_ExistingFileService):
    async def add_file(self, **_kwargs):
        exc = TimeoutError("submit timed out")
        mark_indexing_worker_may_be_running(exc)
        raise exc


@pytest.mark.asyncio
async def test_add_file_keeps_upload_when_worker_may_still_be_running(tmp_path, monkeypatch):
    """A worker launched before the submit response was lost still needs the file.

    ``IndexerPool.submit`` starts ``process_file`` before it returns, and the
    worker does not read the path until after its ref registration, so deleting
    the upload here would fail an indexing run that could still succeed.
    """
    app = _build_app(tmp_path, monkeypatch, content=b"same", service=_UnknownOutcomeService())
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        resp = await client.post("/indexer/partition/p1/file/f1", data={"_": "1"})

    assert resp.status_code == 500
    assert len(_stored(tmp_path)) == 1


@pytest.mark.asyncio
async def test_put_file_keeps_upload_when_worker_may_still_be_running(tmp_path, monkeypatch):
    app = _build_app(tmp_path, monkeypatch, content=b"same", service=_UnknownOutcomePutService())
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        resp = await client.put("/indexer/partition/p1/file/f1", data={"_": "1"})

    assert resp.status_code == 500
    assert len(_stored(tmp_path)) == 1


@pytest.mark.asyncio
async def test_add_file_being_deleted_returns_409_and_removes_upload(tmp_path, monkeypatch):
    app = _build_app(tmp_path, monkeypatch, content=b"same", service=_FileDeletingService())
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        resp = await client.post("/indexer/partition/p1/file/f1", data={"_": "1"})

    assert resp.status_code == 409
    assert resp.json()["detail"].startswith("[DOCUMENT_DELETE_IN_PROGRESS]")
    assert _stored(tmp_path) == []


@pytest.mark.asyncio
async def test_add_file_with_a_name_over_255_bytes_is_stored_and_keeps_its_name(tmp_path, monkeypatch):
    """150 Cyrillic letters are 300 bytes, a name no file system takes. The file
    is stored under its key; the task gets the client's name in full."""
    name = "Д" * 150 + ".pdf"
    service = _RecordingService()
    app = _build_app(tmp_path, monkeypatch, content=b"%PDF-1", service=service, filename=name)
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        resp = await client.post("/indexer/partition/p1/file/f1", data={"_": "1"})

    assert resp.status_code == 201
    (key,) = _stored(tmp_path)
    (call,) = service.calls
    assert call["file_path"] == str((tmp_path / "data").resolve() / key)
    assert Path(call["file_path"]).name == object_keys.parse_key(key).upload_id + ".pdf"
    assert call["original_filename"] == name
    assert call["sanitized_filename"] == name
