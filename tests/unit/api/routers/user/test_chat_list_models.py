"""`GET /v1/models` lists what a user can chat with, and `openrag-all` works for everyone,
a user with no partition included: the search finds nothing, and the LLM is told so."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from api.dependencies import model_limits
from api.dependencies.auth import (
    current_user,
    current_user_or_admin_partitions,
    current_user_or_admin_partitions_list,
)
from api.routers.user import chat
from core.config.root import Settings
from di.providers import get_chat_service, get_config, get_partition_service
from fastapi import FastAPI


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
