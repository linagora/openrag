"""`GET /v1/models` lists what a user can chat with, and `openrag-all` works for everyone,
a user with no partition included: the search finds nothing, and the LLM is told so."""

from __future__ import annotations

import json
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock

import di.chat as chat_factory
import pytest
from api.dependencies import model_limits
from api.dependencies.auth import (
    current_user,
    current_user_or_admin_partitions,
    current_user_or_admin_partitions_list,
)
from api.error_handlers import register_error_handlers
from api.routers.user import chat
from core.config.root import Settings
from core.models.preset import PartitionConfig
from core.models.workspace import Workspace
from core.websearch import WebResult
from di.chat import create_chat_service
from di.providers import get_chat_service, get_config, get_partition_service
from di.retrieval import create_retrieval_service
from fastapi import FastAPI
from services.orchestrators.prompt_service import PromptService
from services.orchestrators.workspace_service import WorkspaceService


class FakePartitionService:
    async def list_partitions(self) -> list[dict]:
        return [{"partition": "legal", "created_at": 1}, {"partition": "finance", "created_at": 2}]


def no_partition() -> list[str]:
    return []


class RecordingChatService:
    def __init__(self) -> None:
        self.partitions: list = []

    async def refresh_partition_configs(self) -> None:
        pass

    def resolve_chat_request(self, _partitions):
        return SimpleNamespace(endpoint_name="default")

    async def chat(self, *, partitions, **_kwargs) -> dict:
        self.partitions.append(partitions)
        return {"choices": []}

    async def complete(self, *, partitions, **_kwargs) -> dict:
        self.partitions.append(partitions)
        return {"choices": []}


@pytest.mark.parametrize(
    ("user_partitions", "expected"),
    [
        pytest.param([], ["openrag-all"], id="no partition"),
        pytest.param(
            [{"partition": "legal", "created_at": 1, "role": "viewer"}],
            ["openrag-legal", "openrag-all"],
            id="member of one",
        ),
        pytest.param(
            [{"partition": "all", "created_at": 0, "role": "owner"}],
            ["openrag-legal", "openrag-finance", "openrag-all"],
            id="super admin",
        ),
    ],
)
@pytest.mark.asyncio
async def test_lists_the_partitions_of_the_user_and_openrag_all(async_client_factory, user_partitions, expected):
    app = FastAPI()
    app.include_router(chat.router, prefix="/v1")
    app.dependency_overrides[current_user_or_admin_partitions] = lambda: user_partitions
    app.dependency_overrides[get_partition_service] = FakePartitionService

    async with async_client_factory(app) as client:
        response = await client.get("/v1/models")

    assert response.status_code == 200
    assert [model["id"] for model in response.json()["data"]] == expected


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/v1/chat/completions", {"messages": [{"role": "user", "content": "hello"}]}),
        ("/v1/completions", {"prompt": "hello"}),
    ],
)
@pytest.mark.asyncio
async def test_openrag_all_searches_no_partition_for_a_user_with_none(async_client_factory, monkeypatch, path, body):
    monkeypatch.setattr(model_limits, "_max_model_tokens_by_name", {})
    service = RecordingChatService()
    app = FastAPI()
    app.include_router(chat.router, prefix="/v1")
    app.dependency_overrides[current_user] = lambda: {"id": 2, "is_admin": False}
    app.dependency_overrides[current_user_or_admin_partitions_list] = no_partition
    app.dependency_overrides[get_chat_service] = lambda: service
    app.dependency_overrides[get_partition_service] = FakePartitionService
    app.dependency_overrides[get_config] = lambda: Settings()

    async with async_client_factory(app) as client:
        response = await client.post(path, json={"model": "openrag-all", **body})

    assert response.status_code == 200, response.text
    assert service.partitions == [[]]


class FakeLLM:
    async def chat(self, _messages, **_kwargs) -> dict:
        return {"choices": [{"message": {"content": "answer"}}]}

    async def stream_chat(self, _messages, **_kwargs):
        yield 'data: {"choices":[{"delta":{"content":"answer"},"finish_reason":"stop"}]}\n\n'
        yield "data: [DONE]\n\n"


class OtherUsersWorkspaces:
    """The workspace ``w1``, in the partition of another user."""

    async def find_workspaces(self, workspace_id: str, partitions: list[str] | None) -> list[Workspace]:
        reachable = partitions is None or "of-another-user" in partitions
        return [Workspace(workspace_id="w1", partition="of-another-user")] if reachable and workspace_id == "w1" else []

    async def list_workspace_files(self, _partition: str, _workspace_id: str) -> list[str]:
        return ["f1"]


@pytest.fixture
def ask_with_no_partition(async_client_factory, monkeypatch):
    """Ask ``openrag-all`` through the real chat service, as a user with no partition.

    Another user has one. Returns the response, the document searcher and the web provider.
    """
    monkeypatch.setattr(model_limits, "_max_model_tokens_by_name", {})
    monkeypatch.setattr(chat_factory, "get_llm_semaphore", nullcontext)
    monkeypatch.setattr(chat_factory, "detect_language", lambda _text, **_kwargs: "en")

    async def ask(*, stream: bool, metadata: dict):
        settings = Settings()
        settings.partitions["of-another-user"] = PartitionConfig(name="of-another-user", indexation={}, retrieval={})
        searcher = AsyncMock()
        web = SimpleNamespace(
            max_tokens=1000,
            search=AsyncMock(return_value=[WebResult(title="Web", url="https://example.test", snippet="from the web")]),
        )
        service = create_chat_service(
            retrieval_service=create_retrieval_service(config=settings, searcher=searcher),
            llm=FakeLLM(),
            config=settings,
            web_search_service=web,
            workspace_service=WorkspaceService(
                workspace_repo=OtherUsersWorkspaces(), document_repo=None, vector_store=None, collection="c"
            ),
            prompt_service=PromptService(
                prompt_repo=SimpleNamespace(
                    get_by_name=AsyncMock(return_value=None), get_default=AsyncMock(return_value=None)
                ),
                config=settings,
            ),
        )
        app = FastAPI()
        register_error_handlers(app)
        app.include_router(chat.router, prefix="/v1")
        app.dependency_overrides[current_user] = lambda: {"id": 2, "is_admin": False}
        app.dependency_overrides[current_user_or_admin_partitions_list] = no_partition
        app.dependency_overrides[get_chat_service] = lambda: service
        app.dependency_overrides[get_partition_service] = FakePartitionService
        app.dependency_overrides[get_config] = lambda: settings
        body = {
            "model": "openrag-all",
            "messages": [{"role": "user", "content": "What is my notice period?"}],
            "stream": stream,
            "metadata": {"include_all_retrieved_sources": True, **metadata},
        }
        async with async_client_factory(app) as client:
            response = await client.post("/v1/chat/completions", json=body)
        return response, searcher, web

    return ask


def _events(response) -> list[str]:
    return [line.removeprefix("data: ") for line in response.text.splitlines() if line.startswith("data: ")]


def _extra(response, *, stream: bool) -> dict:
    if not stream:
        return response.json()["extra"]
    events = _events(response)
    assert events[-1] == "[DONE]"
    return [chunk["extra"] for chunk in map(json.loads, events[:-1]) if chunk.get("extra")][-1]


@pytest.mark.parametrize("stream", [False, True], ids=["json", "stream"])
@pytest.mark.parametrize("websearch", [False, True], ids=["documents", "web search"])
@pytest.mark.asyncio
async def test_no_document_is_searched_with_no_partition(ask_with_no_partition, stream, websearch):
    """A web search the request asks for still runs, and its results are the only sources."""
    response, searcher, web = await ask_with_no_partition(stream=stream, metadata={"websearch": websearch})

    assert response.status_code == 200, response.text
    assert "answer" in response.text
    assert searcher.mock_calls == []
    assert web.search.await_count == (1 if websearch else 0)
    expected = ["https://example.test"] if websearch else []
    extra = _extra(response, stream=stream)
    for key in ("sources", "presented_sources", "all_retrieved_sources"):
        assert [source["url"] for source in extra[key]] == expected
        assert all(source["source_type"] == "web" for source in extra[key])


@pytest.mark.parametrize("workspace", ["w1", "unknown"])
@pytest.mark.parametrize("stream", [False, True], ids=["json", "stream"])
@pytest.mark.asyncio
async def test_a_workspace_is_refused_with_no_partition(ask_with_no_partition, stream, workspace):
    """The refusal a user with a partition gets, whether or not the workspace exists elsewhere."""
    response, searcher, _web = await ask_with_no_partition(stream=stream, metadata={"workspace": workspace})

    if stream:
        # The headers are sent before the workspace is looked up.
        assert response.status_code == 200
        error, done = _events(response)
        assert json.loads(error)["error"]["code"] == "WORKSPACE_NOT_FOUND"
        assert done == "[DONE]"
    else:
        assert response.status_code == 404
        assert "WORKSPACE_NOT_FOUND" in response.text
    assert searcher.mock_calls == []
