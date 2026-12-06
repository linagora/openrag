"""The search routes say who a search is for, so that its query embeddings and reranking are attributed.

What the model calls record is tested where they are. What is tested here is the
one thing a route decides: the identity bound around the service that searches,
for every route that reaches it.
"""

from __future__ import annotations

from types import SimpleNamespace

import api.routers.user.chat as chat_router
import pytest
from api.dependencies.auth import (
    current_user,
    current_user_or_admin_partitions_list,
    current_user_partitions,
    require_partition_viewer,
)
from api.dependencies.retrieval_diagnostics import get_retrieval_diagnostics_guard
from api.error_handlers import register_error_handlers
from api.routers.user.search import router as search_router
from core.usage import UsageContext, current_usage_context
from di.providers import (
    get_auth_service,
    get_config,
    get_partition_service,
    get_query_service,
    get_retrieval_service,
    get_workspace_service,
)
from fastapi import FastAPI
from fastapi.testclient import TestClient

USER = {"id": 7, "is_admin": False}


class _AuthService:
    @staticmethod
    def check_partition_access(**_kwargs):
        return True


class _PartitionService:
    async def partition_exists(self, _partition):
        return True


class _ContextWatchingRetrieval:
    """Records the identity it searches under, as the embedder and the reranker below it would read it."""

    def __init__(self) -> None:
        self.seen: list[UsageContext | None] = []

    async def search(self, **_kwargs):
        self.seen.append(current_usage_context())
        return []


class _ContextWatchingQueryService:
    def __init__(self) -> None:
        self.seen: list[UsageContext | None] = []

    async def refresh_partition_configs(self) -> None:
        pass

    def resolve_chat_request(self, _partitions):
        return SimpleNamespace(endpoint_name="default")

    async def diagnose_retrieval(self, **_kwargs):
        self.seen.append(current_usage_context())
        return {
            "schema_version": 1,
            "request_id": "diagnostic-request",
            "original_query": "What changed?",
            "stages": [],
            "query_traces": [],
            "timings": {},
            "errors": [],
        }


class _AllowDiagnostics:
    async def authorize(self, _user):
        return None


def _app(retrieval, *, visible=("mine",), viewer=USER) -> FastAPI:
    app = FastAPI()
    register_error_handlers(app)
    app.include_router(search_router, prefix="/search")
    app.dependency_overrides[current_user] = lambda: viewer
    app.dependency_overrides[current_user_partitions] = lambda: [{"partition": p, "role": "viewer"} for p in visible]
    app.dependency_overrides[current_user_or_admin_partitions_list] = lambda: list(visible)
    app.dependency_overrides[require_partition_viewer] = lambda: viewer
    app.dependency_overrides[get_auth_service] = lambda: _AuthService
    app.dependency_overrides[get_partition_service] = lambda: _PartitionService()
    app.dependency_overrides[get_retrieval_service] = lambda: retrieval
    app.dependency_overrides[get_workspace_service] = lambda: object()
    return app


def test_a_search_in_one_partition_is_a_question_for_that_partition_and_the_user_who_made_it():
    retrieval = _ContextWatchingRetrieval()

    response = TestClient(_app(retrieval)).get("/search/partition/mine", params={"text": "hello"})

    assert response.status_code == 200
    assert retrieval.seen == [UsageContext(user_id=7, operation="question", partition="mine", end_user=None)]


def test_a_search_in_one_file_is_a_question_for_the_partition_of_the_file():
    retrieval = _ContextWatchingRetrieval()
    app = _app(retrieval)

    response = TestClient(app).get("/search/partition/mine/file/abc123", params={"text": "hello"})

    assert response.status_code == 200
    assert retrieval.seen == [UsageContext(user_id=7, operation="question", partition="mine", end_user=None)]


@pytest.mark.parametrize(
    ("visible", "partition"),
    [
        (("mine", "theirs"), None),
        (("mine",), "mine"),
    ],
    ids=["several partitions are none of them", "one visible partition is that one"],
)
def test_a_search_over_the_partitions_a_user_can_see_is_for_the_one_it_ends_up_in_if_there_is_one(visible, partition):
    retrieval = _ContextWatchingRetrieval()

    response = TestClient(_app(retrieval, visible=visible)).get("/search", params={"text": "hello"})

    assert response.status_code == 200
    assert retrieval.seen == [UsageContext(user_id=7, operation="question", partition=partition, end_user=None)]


def test_a_search_with_no_user_behind_it_is_for_nobody():
    retrieval = _ContextWatchingRetrieval()

    response = TestClient(_app(retrieval, viewer=None)).get("/search/partition/mine", params={"text": "hello"})

    assert response.status_code == 200
    assert retrieval.seen == [None]


def test_the_diagnostics_of_a_partition_are_a_question_for_the_admin_who_ran_them(monkeypatch):
    monkeypatch.setattr(chat_router, "get_num_tokens", lambda: lambda text: len(text.split()))
    admin = {"id": 1, "is_admin": True}
    service = _ContextWatchingQueryService()
    app = _app(_ContextWatchingRetrieval(), viewer=admin)
    app.dependency_overrides[get_query_service] = lambda: service
    app.dependency_overrides[get_retrieval_diagnostics_guard] = lambda: _AllowDiagnostics()
    app.dependency_overrides[get_config] = lambda: SimpleNamespace(
        models=SimpleNamespace(llm={}, llm_context_size=lambda _name: 4096, llm_output_tokens=lambda _name: 1),
        partitions={},
        llm_context=SimpleNamespace(max_llm_context_size=8192, max_output_tokens=1),
        rag=SimpleNamespace(max_contextualized_query_len=64),
    )

    response = TestClient(app).post(
        "/search/partition/legal/diagnostics",
        json={"messages": [{"role": "user", "content": "What changed?"}]},
    )

    assert response.status_code == 200
    assert service.seen == [UsageContext(user_id=1, operation="question", partition="legal", end_user=None)]
