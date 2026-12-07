"""The tools router declares its own authenticated-user dependency, and says whom a file is read for."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from api.dependencies.files import validate_file_format
from api.routers.admin import tools
from core.usage import UsageContext, current_usage_context
from di.providers import get_config, get_conversion_service
from fastapi import FastAPI, UploadFile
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


class _ConversionService:
    """Records the identity that the models reading a file would be called under."""

    def __init__(self) -> None:
        self.seen: list[UsageContext | None] = []

    async def serialize_file(self, *, file_path, filename, metadata):
        self.seen.append(current_usage_context())
        return "the text"


async def _accept_the_file(file: UploadFile) -> UploadFile:
    return file


@pytest.mark.asyncio
async def test_a_file_is_read_for_the_user_whose_key_asked_for_it(async_client_factory, tmp_path):
    service = _ConversionService()
    app = _tools_app(user={"id": 7, "is_admin": False})
    app.dependency_overrides[validate_file_format] = _accept_the_file
    app.dependency_overrides[get_config] = lambda: SimpleNamespace(paths=SimpleNamespace(data_dir=str(tmp_path)))
    app.dependency_overrides[get_conversion_service] = lambda: service

    async with async_client_factory(app) as client:
        response = await client.post(
            "/v1/tools/execute",
            files={"file": ("note.txt", b"hello")},
            data={"tool": '{"name": "extractText"}'},
        )

    assert response.status_code == 200
    assert response.json() == {"message": "the text"}
    assert service.seen == [UsageContext(user_id=7, operation="question")]
    assert current_usage_context() is None
