import threading
from types import SimpleNamespace

import api.dependencies.token_budget as token_budget
import api.routers.user.search as search_module
import pytest
from api.dependencies.auth import require_partition_viewer
from api.dependencies.retrieval_diagnostics import get_retrieval_diagnostics_guard
from api.error_handlers import register_error_handlers
from api.routers.user.search import router as search_router
from di.providers import get_chat_service, get_config
from fastapi import FastAPI
from fastapi.testclient import TestClient


class _AllowDiagnostics:
    async def authorize(self, _user):
        return None


@pytest.fixture(autouse=True)
def _deterministic_token_counter(monkeypatch):
    monkeypatch.setattr(token_budget, "get_num_tokens", lambda: lambda text: len(text.split()))


def _config(max_context_tokens=4096):
    models = SimpleNamespace(
        llm={},
        llm_context_size=lambda name: max_context_tokens if name == "legal-model" else None,
        llm_output_tokens=lambda _name: 1,
    )
    return SimpleNamespace(
        models=models,
        partitions={},
        llm_context=SimpleNamespace(max_llm_context_size=8192, max_output_tokens=1),
        rag=SimpleNamespace(max_contextualized_query_len=2),
    )


def _client(*, max_context_tokens=4096, user=None):
    class _ChatService:
        def __init__(self):
            self.calls = []
            self.events = []
            self.resolved = SimpleNamespace(endpoint_name="legal-model")

        async def refresh_partition_configs(self):
            self.events.append("refresh")

        def resolve_chat_request(self, partitions):
            assert partitions == ["legal"]
            self.events.append("resolve")
            return self.resolved

        async def diagnose_retrieval(self, **kwargs):
            self.events.append("diagnose")
            self.calls.append(kwargs)
            return {
                "schema_version": 1,
                "request_id": "diagnostic-request",
                "original_query": "What changed?",
                "stages": [],
                "query_traces": [],
                "timings": {},
                "errors": [],
            }

    service = _ChatService()
    app = FastAPI()
    register_error_handlers(app)
    app.include_router(search_router, prefix="/search")
    viewer = user or {"id": 1, "is_admin": True}
    app.dependency_overrides[require_partition_viewer] = lambda: viewer
    if viewer["is_admin"]:
        app.dependency_overrides[get_retrieval_diagnostics_guard] = lambda: _AllowDiagnostics()
    app.dependency_overrides[get_chat_service] = lambda: service
    app.dependency_overrides[get_config] = lambda: _config(max_context_tokens)
    return TestClient(app), service


def test_endpoint_refreshes_partition_configs_before_token_validation(monkeypatch):
    client, service = _client()
    check_tokens_limit = search_module.check_tokens_limit

    def record_token_check(*args, **kwargs):
        service.events.append("token_check")
        return check_tokens_limit(*args, **kwargs)

    monkeypatch.setattr(search_module, "check_tokens_limit", record_token_check)

    response = client.post(
        "/search/partition/legal/diagnostics",
        json={"messages": [{"role": "user", "content": "What changed?"}]},
    )

    assert response.status_code == 200
    assert service.events == ["refresh", "resolve", "token_check", "diagnose"]


def test_endpoint_counts_tokens_off_the_event_loop(monkeypatch):
    client, service = _client()
    loop_threads: set[int] = set()
    counting_threads: set[int] = set()
    refresh = service.refresh_partition_configs

    async def recording_refresh():
        loop_threads.add(threading.get_ident())
        await refresh()

    def counter(text: str) -> int:
        counting_threads.add(threading.get_ident())
        return len(text.split())

    service.refresh_partition_configs = recording_refresh
    monkeypatch.setattr(token_budget, "get_num_tokens", lambda: counter)

    response = client.post(
        "/search/partition/legal/diagnostics",
        json={"messages": [{"role": "user", "content": "What changed?"}]},
    )

    assert response.status_code == 200
    assert loop_threads and counting_threads
    assert not loop_threads & counting_threads


def test_endpoint_runs_typed_retrieval_without_answer_generation():
    client, service = _client()

    response = client.post(
        "/search/partition/legal/diagnostics",
        headers={"X-Request-ID": "request-from-header"},
        json={
            "messages": [{"role": "user", "content": "What changed?"}],
            "query_mode": "compare",
            "top_k": 50,
            "similarity_threshold": 0.25,
            "disable_reranker": True,
            "disable_expansion": True,
        },
    )

    assert response.status_code == 200
    assert response.json()["schema_status"] == "experimental"
    assert response.json()["retrieval_trace"]["request_id"] == "diagnostic-request"
    assert service.calls == [
        {
            "partitions": ["legal"],
            "messages": [{"role": "user", "content": "What changed?"}],
            "query_mode": "compare",
            "top_k": 50,
            "similarity_threshold": 0.25,
            "disable_reranker": True,
            "disable_expansion": True,
            "request_id": "request-from-header",
            "resolved_request": service.resolved,
        }
    ]


def test_endpoint_rejects_unbounded_and_unknown_input():
    client, service = _client()

    response = client.post(
        "/search/partition/legal/diagnostics",
        json={
            "messages": [{"role": "user", "content": "What changed?"}],
            "top_k": 1001,
            "include_document_content": True,
        },
    )

    assert response.status_code == 422
    assert service.calls == []


def test_endpoint_rejects_input_over_context_budget():
    client, service = _client(max_context_tokens=8)

    response = client.post(
        "/search/partition/legal/diagnostics",
        json={"messages": [{"role": "user", "content": "one two three four five six seven eight"}]},
    )

    assert response.status_code == 413
    assert service.calls == []


@pytest.mark.parametrize("failure_stage", ["initialization", "invocation"])
def test_endpoint_rejects_unavailable_token_counting(monkeypatch, failure_stage):
    def fail_counting(*_args):
        raise RuntimeError("secret tokenizer details")

    monkeypatch.setattr(
        token_budget, "get_num_tokens", fail_counting if failure_stage == "initialization" else lambda: fail_counting
    )
    client, service = _client()

    response = client.post(
        "/search/partition/legal/diagnostics",
        json={"messages": [{"role": "user", "content": "private question"}]},
    )

    assert response.status_code == 503
    assert response.json()["detail"].startswith(
        "[TOKEN_VALIDATION_UNAVAILABLE]: Unable to validate request token limit"
    )
    assert "secret" not in response.text
    assert "private question" not in response.text
    assert service.calls == []


def test_endpoint_rejects_excessive_message_fanout():
    client, service = _client()

    response = client.post(
        "/search/partition/legal/diagnostics",
        json={
            "messages": [
                {"role": "assistant" if index < 100 else "user", "content": f"message {index}"} for index in range(101)
            ]
        },
    )

    assert response.status_code == 422
    assert service.calls == []


def test_endpoint_requires_administrator_privileges():
    client, service = _client(user={"id": 7, "is_admin": False})

    response = client.post(
        "/search/partition/legal/diagnostics",
        json={"messages": [{"role": "user", "content": "What changed?"}]},
    )

    assert response.status_code == 403
    assert service.calls == []
