"""``metadata.rag_mode`` on the chat and text-completion endpoints: ``classic`` and ``agentic``, for chat."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from api.dependencies import model_limits
from api.dependencies.auth import current_user, current_user_or_admin_partitions_list
from api.error_handlers import register_error_handlers
from api.routers.user import chat
from core.config.root import Settings
from di.providers import get_chat_service, get_config, get_partition_service
from fastapi import FastAPI


class RecordingChatService:
    def __init__(self) -> None:
        self.calls: dict[str, dict[str, Any]] = {}

    async def refresh_partition_configs(self) -> None:
        pass

    def resolve_chat_request(self, _partitions):
        return SimpleNamespace(endpoint_name="default")

    async def chat(self, **kwargs: Any) -> dict:
        self.calls["chat"] = kwargs
        return {"choices": [], "extra": {}}

    async def chat_stream(self, **kwargs: Any):
        self.calls["chat_stream"] = kwargs
        yield "data: [DONE]\n\n"

    async def complete(self, **kwargs: Any) -> dict:
        self.calls["complete"] = kwargs
        return {"choices": [], "extra": {}}


class FakePartitionService:
    async def partition_exists(self, name: str) -> bool:
        return True


@pytest.fixture
def service() -> RecordingChatService:
    return RecordingChatService()


def _client(async_client_factory, monkeypatch, service, settings: Settings):
    monkeypatch.setattr(model_limits, "_max_model_tokens_by_name", {})
    app = FastAPI()
    register_error_handlers(app)
    app.include_router(chat.router, prefix="/v1")
    app.dependency_overrides[current_user] = lambda: {"id": 2, "is_admin": False}
    app.dependency_overrides[current_user_or_admin_partitions_list] = lambda: ["p"]
    app.dependency_overrides[get_chat_service] = lambda: service
    app.dependency_overrides[get_partition_service] = FakePartitionService
    app.dependency_overrides[get_config] = lambda: settings
    return async_client_factory(app)


@pytest.fixture
def client(async_client_factory, monkeypatch, service):
    return _client(async_client_factory, monkeypatch, service, Settings())


def _chat(rag_mode: object, model: str | None = "openrag-p") -> dict:
    body: dict[str, Any] = {"messages": [{"role": "user", "content": "notice period?"}], "metadata": {}}
    if rag_mode is not ...:
        body["metadata"]["rag_mode"] = rag_mode
    if model is not None:
        body["model"] = model
    return body


@pytest.mark.asyncio
@pytest.mark.parametrize("rag_mode", [..., None, "classic", "agentic"])
async def test_both_modes_are_accepted(client, service, rag_mode):
    async with client:
        response = await client.post("/v1/chat/completions", json=_chat(rag_mode))

    assert response.status_code == 200, response.text
    assert service.calls["chat"]["partitions"] == ["p"]


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["openrag-p", None])
async def test_any_other_mode_is_refused_before_anything_runs(client, service, model):
    """Refused in direct LLM mode too, where the mode is otherwise ignored: a typo never passes silently."""
    async with client:
        response = await client.post("/v1/chat/completions", json=_chat("simple", model))

    assert response.status_code == 422
    assert "rag_mode must be one of: classic, agentic" in response.text
    assert service.calls == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", [3, ["legal"], {"name": "legal"}])
async def test_an_agent_profile_must_be_a_string(client, service, profile):
    body = _chat("agentic")
    body["metadata"]["agent_profile"] = profile
    async with client:
        response = await client.post("/v1/chat/completions", json=body)

    assert response.status_code == 422
    assert "agent_profile must be a string" in response.text
    assert service.calls == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("rag_mode", "model", "sent", "forwarded"),
    [
        ("agentic", "openrag-p", {}, None),  # no temperature: the agent profile's applies
        ("agentic", "openrag-p", {"temperature": 0.9}, 0.9),  # the request's wins
        ("classic", "openrag-p", {}, 0.3),  # classic keeps the API's default
        ("agentic", None, {}, 0.3),  # the plain LLM model runs classic's direct step, with the default
    ],
)
async def test_an_agentic_request_to_a_partition_forwards_only_a_temperature_it_sent(
    client, service, rag_mode, model, sent, forwarded
):
    async with client:
        response = await client.post("/v1/chat/completions", json={**_chat(rag_mode, model), **sent})

    assert response.status_code == 200, response.text
    assert service.calls["chat"]["payload"].get("temperature") == forwarded


_REFUSALS = [
    ({"stream": True}, "doesn't stream yet: send stream: false"),
    ({"metadata": {"rag_mode": "agentic", "include_retrieval_trace": True}}, "drop include_retrieval_trace"),
    ({"tools": [{"type": "function", "function": {"name": "f", "parameters": {}}}]}, "runs its own tools"),
    ({"functions": [{"name": "f", "parameters": {}}]}, "runs its own tools"),
    ({"metadata": {"rag_mode": "agentic", "websearch": True}}, "doesn't search the web: drop websearch"),
    ({"metadata": {"rag_mode": "agentic", "use_map_reduce": True}}, "doesn't run map-reduce: drop use_map_reduce"),
    ({"response_format": {"type": "json_object"}}, "answers in text: drop response_format"),
    ({"response_format": {"type": "json_schema", "json_schema": {}}}, "answers in text"),
    (
        {"metadata": {"rag_mode": "agentic", "spoken_style_answer": True}},
        "doesn't answer in the spoken style: drop spoken_style_answer",
    ),
    (
        {"metadata": {"rag_mode": "agentic", "compare_original_query": True}},
        "doesn't rewrite the question: drop compare_original_query",
    ),
    (
        {"metadata": {"rag_mode": "agentic", "bypass_query_contextualization": True, "require_retrieval": True}},
        "doesn't rewrite the question: drop bypass_query_contextualization",
    ),
    (
        {"metadata": {"rag_mode": "agentic", "retrieval_top_k": 50}},
        "searches with each partition's retrieval preset: drop retrieval_top_k",
    ),
    (
        {"metadata": {"rag_mode": "agentic", "retrieval_similarity_threshold": 0.5}},
        "drop retrieval_similarity_threshold",
    ),
    ({"metadata": {"rag_mode": "agentic", "retrieval_disable_reranker": True}}, "drop retrieval_disable_reranker"),
    ({"metadata": {"rag_mode": "agentic", "retrieval_disable_expansion": True}}, "drop retrieval_disable_expansion"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("change", "message"), _REFUSALS)
@pytest.mark.parametrize("model", ["openrag-p", None])
async def test_an_agentic_request_asking_for_what_the_agent_doesnt_do_is_refused(
    client, service, change, message, model
):
    """Refused without a partition too: the check runs before the route is known."""
    async with client:
        response = await client.post("/v1/chat/completions", json={**_chat("agentic", model), **change})

    assert response.status_code == 422, response.text
    assert message in response.text
    assert service.calls == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(("change", "_message"), _REFUSALS)
async def test_a_classic_request_is_not_checked(client, service, change, _message):
    metadata = {**change.get("metadata", {}), "rag_mode": "classic"}
    if metadata.get("compare_original_query") or any(key.startswith("retrieval_") for key in metadata):
        metadata |= {"include_retrieval_trace": True, "require_retrieval": True}
    if metadata.get("bypass_query_contextualization"):
        metadata |= {"include_retrieval_trace": True}
    async with client:
        response = await client.post("/v1/chat/completions", json={**_chat("classic"), **change, "metadata": metadata})

    assert response.status_code != 422 or "rag_mode 'agentic'" not in response.text, response.text


@pytest.mark.asyncio
@pytest.mark.parametrize(("rag_mode", "status_code"), [("classic", 200), ("agentic", 422)])
async def test_text_completions_refuse_agentic(client, service, rag_mode, status_code):
    body = {"model": "openrag-p", "prompt": "notice period?", "metadata": {"rag_mode": rag_mode}}
    async with client:
        response = await client.post("/v1/completions", json=body)

    assert response.status_code == status_code, response.text
    assert ("complete" in service.calls) is (status_code == 200)
    if status_code == 422:
        assert "'agentic' is for chat completions" in response.text
