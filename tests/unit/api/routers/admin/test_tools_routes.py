"""The tools router: its own authenticated-user dependency, and extractText reading its file once."""

from __future__ import annotations

import io
from pathlib import Path

import pytest
from api.dependencies.files import validate_file_format, validate_metadata
from api.error_handlers import register_error_handlers
from api.routers.admin import tools
from core.utils.exceptions import ObjectStoreError, ObjectStoreUnavailableError, PdfLoaderNeedsRayError
from di.providers import get_conversion_service, get_upload_store
from fastapi import FastAPI, UploadFile
from services.storage.fs_object_store import FsObjectStore
from starlette.middleware.base import BaseHTTPMiddleware


def _tools_app(user: dict | None = None) -> FastAPI:
    app = FastAPI()
    app.include_router(tools.router, prefix="/v1")
    if user is not None:

        class _AuthenticatedAs(BaseHTTPMiddleware):
            async def dispatch(self, request, call_next):
                request.state.user = user
                return await call_next(request)

        app.add_middleware(_AuthenticatedAs)
    return app


@pytest.mark.asyncio
async def test_tools_routes_refuse_a_request_with_no_authenticated_user(async_client_factory):
    async with async_client_factory(_tools_app()) as client:
        listed = await client.get("/v1/tools")
        executed = await client.post(
            "/v1/tools/execute",
            files={"file": ("note.txt", b"hello")},
            data={"tool": '{"name": "extractText"}'},
        )

    assert listed.status_code == 401
    assert executed.status_code == 401


@pytest.mark.asyncio
async def test_tools_list_is_served_to_an_authenticated_user(async_client_factory):
    async with async_client_factory(_tools_app(user={"id": 7, "is_admin": False})) as client:
        response = await client.get("/v1/tools")

    assert response.status_code == 200
    assert [tool["name"] for tool in response.json()] == ["extractText"]


class _RecordingConversion:
    """Reads the file it is handed, as the serializer does, and records what it saw."""

    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.seen: list[tuple[str, bytes]] = []
        self.keys: list[str | None] = []

    async def serialize_file(self, *, file_path, filename, metadata, object_key=None):
        self.seen.append((file_path, Path(file_path).read_bytes()))
        self.keys.append(object_key)
        if self.error is not None:
            raise self.error
        return "extracted text"


def _no_metadata() -> dict:
    return {}


def _extract_app(tmp_path, conversion) -> FastAPI:
    app = _tools_app(user={"id": 7, "is_admin": False})
    store = FsObjectStore(tmp_path / "data")
    app.dependency_overrides[get_conversion_service] = lambda: conversion
    app.dependency_overrides[get_upload_store] = lambda: store
    app.dependency_overrides[validate_file_format] = lambda: UploadFile(
        file=io.BytesIO(b"%PDF-1 body"), filename="a.pdf"
    )
    app.dependency_overrides[validate_metadata] = _no_metadata
    return app


def _left_in(tmp_path) -> list[str]:
    root = tmp_path / "data"
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()) if root.exists() else []


@pytest.mark.asyncio
async def test_extract_text_reads_the_file_once_through_the_store(async_client_factory, tmp_path):
    conversion = _RecordingConversion()

    async with async_client_factory(_extract_app(tmp_path, conversion)) as client:
        response = await client.post(
            "/v1/tools/execute", files={"file": ("a.pdf", b"%PDF-1 body")}, data={"tool": '{"name": "extractText"}'}
        )

    assert response.status_code == 200 and response.json() == {"message": "extracted text"}
    ((path, content),) = conversion.seen
    assert content == b"%PDF-1 body"
    assert Path(path).relative_to((tmp_path / "data").resolve()).parts[0] == "tmp"
    # The key of the object the path is a copy of: a parser pool on another
    # node reads it there.
    (key,) = conversion.keys
    assert FsObjectStore(tmp_path / "data").source_for(key) == path
    assert _left_in(tmp_path) == []


@pytest.mark.asyncio
async def test_extract_text_deletes_the_file_when_parsing_fails(async_client_factory, tmp_path):
    conversion = _RecordingConversion(error=RuntimeError("parser exploded"))

    async with async_client_factory(_extract_app(tmp_path, conversion)) as client:
        response = await client.post(
            "/v1/tools/execute", files={"file": ("a.pdf", b"%PDF-1 body")}, data={"tool": '{"name": "extractText"}'}
        )

    assert response.status_code == 500
    assert conversion.seen and _left_in(tmp_path) == []


@pytest.mark.asyncio
async def test_extract_text_tells_the_client_its_pdf_needs_a_loader_this_server_has_not(async_client_factory, tmp_path):
    app = _extract_app(tmp_path, _RecordingConversion(error=PdfLoaderNeedsRayError("MarkerLoader")))
    register_error_handlers(app)

    async with async_client_factory(app) as client:
        response = await client.post(
            "/v1/tools/execute", files={"file": ("a.pdf", b"%PDF-1 body")}, data={"tool": '{"name": "extractText"}'}
        )

    assert response.status_code == 409
    assert response.json()["detail"].startswith("[PDF_LOADER_NEEDS_RAY]") and "MarkerLoader" in response.text
    assert _left_in(tmp_path) == []


class _FailingStore(FsObjectStore):
    async def put_stream(self, key, stream, metadata=None):
        raise ObjectStoreError(f"Filesystem error on {key!r}: No space left on device.", key=key)


class _UnavailableStore(FsObjectStore):
    async def put_stream(self, key, stream, metadata=None):
        raise ObjectStoreUnavailableError(f"Object store unavailable for {key!r}: SlowDown.", key=key)


@pytest.mark.asyncio
async def test_extract_text_answers_a_store_outage_with_503(async_client_factory, tmp_path):
    app = _extract_app(tmp_path, _RecordingConversion())
    store = _UnavailableStore(tmp_path / "data")
    app.dependency_overrides[get_upload_store] = lambda: store

    async with async_client_factory(app) as client:
        response = await client.post(
            "/v1/tools/execute", files={"file": ("a.pdf", b"%PDF-1 body")}, data={"tool": '{"name": "extractText"}'}
        )

    assert response.status_code == 503
    assert "tmp/" not in response.text


@pytest.mark.asyncio
async def test_extract_text_answers_a_storage_failure_without_the_store_s_message(async_client_factory, tmp_path):
    app = _extract_app(tmp_path, _RecordingConversion())
    store = _FailingStore(tmp_path / "data")
    app.dependency_overrides[get_upload_store] = lambda: store

    async with async_client_factory(app) as client:
        response = await client.post(
            "/v1/tools/execute", files={"file": ("a.pdf", b"%PDF-1 body")}, data={"tool": '{"name": "extractText"}'}
        )

    assert response.status_code == 500
    assert response.json()["detail"] == "Tool execution failed due to an internal error."
    assert "tmp/" not in response.text and "No space" not in response.text
