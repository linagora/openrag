"""A streamed chat answers 200 before it can fail, so a failure reaches the client
as an error event and the log level is the only part that follows the exception.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import pytest
from api.dependencies import model_limits, token_budget
from api.dependencies.auth import current_user, current_user_or_admin_partitions_list
from api.error_handlers import register_error_handlers
from api.routers.user import chat
from core.config.model_endpoints import LLM_CONTEXT_SIZE_KEY, ModelEndpointConfig
from core.config.root import Settings
from core.utils.exceptions import (
    InferenceError,
    InferenceTimeoutError,
    NotFoundError,
    OpenRAGError,
    VDBSearchError,
)
from di.providers import get_chat_service, get_config, get_partition_service
from fastapi import FastAPI
from loguru import logger


class FailingChatService:
    def __init__(self, exc: Exception) -> None:
        self.exc = exc

    async def refresh_partition_configs(self) -> None:
        pass

    def resolve_chat_request(self, _partitions):
        return SimpleNamespace(endpoint_name="default")

    async def chat_stream(self, **kwargs):
        raise self.exc
        yield  # pragma: no cover - makes this an async generator


class FakePartitionService:
    async def partition_exists(self, name: str) -> bool:
        return True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exc", "level"),
    [
        # The server failed.
        (InferenceError("LLM streaming error (503)", status_code=503), "ERROR"),
        (InferenceTimeoutError("LLM timed out"), "ERROR"),
        (VDBSearchError("Milvus search failed"), "ERROR"),
        # The provider refused OpenRag's own key.
        (InferenceError("LLM streaming error (401)", status_code=401), "ERROR"),
        (InferenceError("LLM streaming error (403)", status_code=403), "ERROR"),
        # A provider refused OpenRag's call.
        (InferenceError("LLM streaming error (400)", status_code=400), "WARNING"),
        # The caller's own endpoint, its key or its request.
        (InferenceError("LLM streaming error (404)", status_code=404, caller_shaped=True), "INFO"),
        (InferenceError("LLM streaming error (401)", status_code=401, caller_shaped=True), "INFO"),
        (InferenceError("LLM streaming error (503)", status_code=503, caller_shaped=True), "INFO"),
        (InferenceTimeoutError("LLM timed out", caller_shaped=True), "INFO"),
        (InferenceError("bad base_url", code="LLM_OVERRIDE_REJECTED", status_code=400), "INFO"),
        (NotFoundError("no such workspace"), "INFO"),
    ],
    ids=lambda v: getattr(v, "code", None) if isinstance(v, OpenRAGError) else None,
)
async def test_streamed_failure_logs_at_the_level_of_its_exception(
    exc: OpenRAGError, level: str, async_client_factory, monkeypatch
) -> None:
    captured, response = await _stream_failing_with(
        exc, "OpenRAG error during streaming", async_client_factory, monkeypatch
    )

    # A server failure keeps its traceback; the other levels need none.
    assert captured == [(level, level == "ERROR")]
    assert response.status_code == 200
    events = [line[len("data: ") :] for line in response.text.splitlines() if line.startswith("data: ")]
    assert json.loads(events[0])["error"]["code"] == exc.code
    assert events[-1] == "[DONE]"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exc", "code", "message"),
    [
        # A dropped connection is raised as the transport error it is: the
        # client gets the generic event, as before, and no endpoint URL.
        (
            httpx.RemoteProtocolError("peer closed connection"),
            "UNEXPECTED_ERROR",
            "An unexpected error occurred during streaming",
        ),
        # A malformed event is typed by the stream filter, with a message that
        # does not echo it.
        (
            InferenceError("The LLM sent a malformed stream event", code="LLM_PARSING_ERROR", status_code=502),
            "LLM_PARSING_ERROR",
            "The LLM sent a malformed stream event",
        ),
    ],
    ids=["transport-drop", "malformed-event"],
)
async def test_streamed_failure_sends_the_client_a_safe_error_event(
    exc: Exception, code: str, message: str, async_client_factory, monkeypatch
) -> None:
    _, response = await _stream_failing_with(exc, "during streaming", async_client_factory, monkeypatch)

    events = [line[len("data: ") :] for line in response.text.splitlines() if line.startswith("data: ")]
    error = json.loads(events[0])["error"]
    assert (error["code"], error["message"]) == (code, message)
    assert events[-1] == "[DONE]"


async def _stream_failing_with(exc: Exception, log_message: str, async_client_factory, monkeypatch):
    """Stream a chat whose service raises ``exc``: the (level, has traceback) of
    each record whose message contains ``log_message``, and the response."""
    monkeypatch.setattr(token_budget, "get_num_tokens", lambda: lambda text: len(text.split()))
    monkeypatch.setattr(model_limits, "_max_model_tokens_by_name", {})
    settings = Settings()
    settings.models.llm["default"] = ModelEndpointConfig(
        endpoint="http://llm:8000/v1", extra={LLM_CONTEXT_SIZE_KEY: 16384}
    )
    app = FastAPI()
    register_error_handlers(app)
    app.include_router(chat.router, prefix="/v1")
    app.dependency_overrides[current_user] = lambda: {"id": 2, "is_admin": False}
    app.dependency_overrides[current_user_or_admin_partitions_list] = lambda: ["p"]
    app.dependency_overrides[get_chat_service] = lambda: FailingChatService(exc)
    app.dependency_overrides[get_partition_service] = FakePartitionService
    app.dependency_overrides[get_config] = lambda: settings

    captured: list[tuple[str, bool]] = []
    handler_id = logger.add(
        lambda m: captured.append((m.record["level"].name, m.record["exception"] is not None)),
        level="DEBUG",
        filter=lambda r: log_message in r["message"],
    )
    body = {"model": "openrag-p", "messages": [{"role": "user", "content": "hello"}], "stream": True}
    try:
        async with async_client_factory(app) as client:
            response = await client.post("/v1/chat/completions", json=body)
    finally:
        logger.remove(handler_id)
    return captured, response
