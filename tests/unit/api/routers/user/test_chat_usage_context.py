"""The chat handlers say who a question is for, so that every model call below them is attributed.

What the model calls below record is tested where they are. What is tested here
is the one thing a handler decides: the identity bound around the service, for a
single request, in every way the service is reached (answer, stream, completion).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import pytest
from api.dependencies.auth import current_user, current_user_or_admin_partitions_list
from api.error_handlers import register_error_handlers
from api.routers.user import chat
from core.config.root import Settings
from core.usage import UsageContext, current_usage_context
from di.providers import get_config, get_partition_service, get_query_service
from fastapi import FastAPI


class ContextWatchingService:
    """Records the identity it is called under, as the model clients below it would read it."""

    def __init__(self) -> None:
        self.seen: list[UsageContext | None] = []

    async def refresh_partition_configs(self) -> None:
        pass

    def resolve_chat_request(self, _partitions):
        return SimpleNamespace(endpoint_name="default")

    async def chat(self, **kwargs: Any) -> dict:
        self.seen.append(current_usage_context())
        await asyncio.sleep(0)
        self.seen.append(current_usage_context())
        return {"choices": [], "extra": {}}

    async def chat_stream(self, **kwargs: Any) -> AsyncIterator[str]:
        for _ in range(3):
            self.seen.append(current_usage_context())
            yield "data: {}\n\n"
            await asyncio.sleep(0)

    async def complete(self, **kwargs: Any) -> dict:
        self.seen.append(current_usage_context())
        return {"choices": [], "extra": {}}


class FakePartitionService:
    async def partition_exists(self, name: str) -> bool:
        return True


@pytest.fixture
def service() -> ContextWatchingService:
    return ContextWatchingService()


@pytest.fixture
def client_for(async_client_factory, monkeypatch, service):
    monkeypatch.setattr(chat, "_max_model_tokens_by_name", {})

    def build(*, user_id: int = 2, partitions: list[str] | None = None):
        app = FastAPI()
        register_error_handlers(app)
        app.include_router(chat.router, prefix="/v1")
        app.dependency_overrides[current_user] = lambda: {"id": user_id, "is_admin": False}
        app.dependency_overrides[current_user_or_admin_partitions_list] = lambda: partitions or ["p"]
        app.dependency_overrides[get_query_service] = lambda: service
        app.dependency_overrides[get_partition_service] = FakePartitionService
        app.dependency_overrides[get_config] = lambda: Settings()
        return async_client_factory(app)

    return build


def question(model: str | None = "openrag-p", **extra: Any) -> dict[str, Any]:
    body = {"messages": [{"role": "user", "content": "What is the plan?"}], **extra}
    if model:
        body["model"] = model
    return body


async def post(client, path: str, body: dict[str, Any]):
    async with client:
        return await client.post(path, json=body)


async def test_a_question_to_one_partition_is_for_that_partition_and_the_user_it_names(client_for, service):
    client = client_for(user_id=2)

    response = await post(client, "/v1/chat/completions", question(user="instance:alice.twake.app"))

    assert response.status_code == 200, response.text
    expected = UsageContext(user_id=2, operation="question", partition="p", end_user="instance:alice.twake.app")
    assert service.seen == [expected, expected]


async def test_a_question_to_the_model_alone_is_for_no_partition(client_for, service):
    client = client_for()

    await post(client, "/v1/chat/completions", question(model=None, user="email:alice@example.org"))

    assert service.seen[0] == UsageContext(
        user_id=2, operation="question", partition=None, end_user="email:alice@example.org"
    )


async def test_a_question_to_all_the_partitions_is_for_none_of_them(client_for, service):
    client = client_for(partitions=["p", "q"])

    await post(client, "/v1/chat/completions", question(model="openrag-all"))

    assert service.seen[0] == UsageContext(user_id=2, operation="question", partition=None, end_user=None)


@pytest.mark.parametrize("user", ["alice", "alice@example.org", "uuid:0b5c", "instance:", 12, None])
async def test_a_user_that_is_not_a_typed_identifier_is_not_an_end_user(client_for, service, user):
    client = client_for()
    body = question() if user is None else question(user=user)

    response = await post(client, "/v1/chat/completions", body)

    assert response.status_code == 200, response.text
    assert service.seen[0].end_user is None


async def test_a_streamed_answer_is_attributed_for_as_long_as_it_streams(client_for, service):
    client = client_for(user_id=5)

    response = await post(client, "/v1/chat/completions", question(stream=True, user="instance:alice.twake.app"))

    assert response.status_code == 200, response.text
    expected = UsageContext(user_id=5, operation="question", partition="p", end_user="instance:alice.twake.app")
    assert service.seen == [expected, expected, expected]


async def test_a_completion_is_attributed_too(client_for, service):
    client = client_for(user_id=6)

    response = await post(client, "/v1/completions", {"model": "openrag-p", "prompt": "Say hi", "user": "partition:p"})

    assert response.status_code == 200, response.text
    assert service.seen == [UsageContext(user_id=6, operation="question", partition="p", end_user="partition:p")]


async def test_nothing_is_left_bound_once_the_request_is_over(client_for, service):
    client = client_for()

    await post(client, "/v1/chat/completions", question(user="instance:alice.twake.app"))
    await post(client_for(), "/v1/chat/completions", question(stream=True, user="instance:alice.twake.app"))

    assert current_usage_context() is None


async def test_requests_at_the_same_time_keep_their_own_identity(client_for, service):
    alice = client_for(user_id=11)
    bob = client_for(user_id=12)
    url = "/v1/chat/completions"

    async with alice, bob:
        await asyncio.gather(
            alice.post(url, json=question(user="instance:alice.twake.app")),
            bob.post(url, json=question(user="instance:bob.twake.app")),
            alice.post(url, json=question(stream=True, user="instance:alice.twake.app")),
            bob.post(url, json=question(stream=True, user="instance:bob.twake.app")),
        )

    pairs = {(context.user_id, context.end_user) for context in service.seen}
    assert pairs == {(11, "instance:alice.twake.app"), (12, "instance:bob.twake.app")}
    assert len(service.seen) == 2 * 2 + 2 * 3
