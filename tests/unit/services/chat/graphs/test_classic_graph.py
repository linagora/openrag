"""Unit tests for the ``classic`` graph's wiring (``services.chat.graphs.classic``).

The graph runs with the real branch decisions of ``ClassicSteps`` and node
bodies that only record that they ran, so each test reads as the path a kind
of request takes. What each step does is tested through ``ChatService`` in
``tests/unit/services/orchestrators/test_chat_service.py`` and the chat
characterization snapshots.
"""

from __future__ import annotations

import os
from unittest.mock import patch

import pytest
from core.chat.routing import Route
from core.chat.scope import Scope
from core.chat.smalltalk import CasualMessagePolicy
from core.models.chat import ChatOptions
from core.models.query import Query, SearchQueries
from core.utils.exceptions import ContextWindowExceededError
from services.chat.classic import ChatContext, ClassicSteps
from services.chat.graphs.classic import build_classic_graph

_QUERIES = SearchQueries(query_list=[Query(query="q")])
_HELLO = CasualMessagePolicy("greeting", "en")


class RecordingSteps(ClassicSteps):
    """Node bodies that record their order and return the updates a test scripts."""

    def __init__(self, **updates: dict) -> None:
        self.ran: list[str] = []
        self._updates = updates
        self._intent_router = self._attachment_summarizer = object()

    async def _record(self, name: str) -> dict:
        self.ran.append(name)
        update = self._updates.get(name, {})
        if isinstance(update, Exception):
            raise update
        return update

    async def direct(self, state, ctx):
        return await self._record("direct")

    async def scope(self, state, ctx):
        return await self._record("scope") or {
            "messages": state["request_messages"],
            "custom_prompt": None,
            "last_user_message": "q",
            "scope": Scope(partitions=ctx.partitions),
        }

    async def intent(self, state, ctx):
        return await self._record("intent")

    async def route(self, state, ctx):
        return await self._record("route")

    async def contextualize(self, state, ctx):
        return await self._record("contextualize")

    async def trace_config(self, state, ctx):
        return await self._record("trace_config")

    async def small_talk(self, state, ctx):
        return await self._record("small_talk")

    async def retrieve(self, state, ctx):
        return await self._record("retrieve")

    async def budget(self, state, ctx):
        return await self._record("budget")

    async def summarize(self, state, ctx):
        return await self._record("summarize")

    async def digest(self, state, ctx):
        return await self._record("digest")

    async def prompt(self, state, ctx):
        return await self._record("prompt")

    def digested(self, state):
        return state.get("intent") == "summary"


def _context(*, route: Route = Route.DOCUMENTS, **metadata) -> ChatContext:
    return ChatContext(
        options=ChatOptions.from_metadata(metadata),
        route=route,
        partitions=None if route in (Route.WEB, Route.DIRECT) else ["p"],
        llm=object(),
        payload={"messages": []},
        partition_configs={},
    )


async def _run(steps: RecordingSteps, ctx: ChatContext) -> list[str]:
    await build_classic_graph(steps).ainvoke(
        {"request_messages": [{"role": "user", "content": "q"}]},
        context=ctx,
    )
    return steps.ran


_NOT_CASUAL = {"casual": None, "acknowledgement_candidate": False, "retrieval_forced": False}
_FOUND = {"queries": _QUERIES, "chunks": ["chunk"], "web_results": []}


@pytest.mark.asyncio
async def test_a_request_with_nothing_to_search_goes_to_the_model_as_it_is():
    # No partition and no web search: no history window, no scope, no small talk.
    steps = RecordingSteps()

    assert await _run(steps, _context(route=Route.DIRECT)) == ["direct"]


@pytest.mark.asyncio
async def test_a_question_is_contextualized_retrieved_and_fitted():
    steps = RecordingSteps(route=_NOT_CASUAL, contextualize={"queries": _QUERIES}, retrieve=_FOUND)

    assert await _run(steps, _context()) == [
        "scope",
        "route",
        "contextualize",
        "trace_config",
        "retrieve",
        "budget",
        "prompt",
    ]


_ATTACHED = {
    "messages": [],
    "custom_prompt": None,
    "last_user_message": "q",
    "scope": Scope(partitions=["p"], file_ids=["f"], kind="attachment", attachment_ids=["f"]),
}


@pytest.mark.asyncio
async def test_a_summary_of_attachments_skips_the_search_and_reads_the_files_in_full():
    steps = RecordingSteps(scope=_ATTACHED, intent={"intent": "summary"})

    assert await _run(steps, _context()) == ["scope", "intent", "budget", "digest", "prompt"]


@pytest.mark.asyncio
async def test_attachments_without_text_go_back_to_the_search_path():
    steps = RecordingSteps(
        scope=_ATTACHED,
        intent={"intent": "summary"},
        digest={"intent": "question"},
        route=_NOT_CASUAL,
        contextualize={"queries": _QUERIES},
        retrieve=_FOUND,
    )

    ran = await _run(steps, _context())

    assert ran[:5] == ["scope", "intent", "budget", "digest", "route"]
    assert "retrieve" in ran


@pytest.mark.asyncio
async def test_a_question_about_attachments_takes_the_search_path():
    steps = RecordingSteps(
        scope=_ATTACHED,
        intent={"intent": "question"},
        route=_NOT_CASUAL,
        contextualize={"queries": _QUERIES},
        retrieve=_FOUND,
    )

    assert await _run(steps, _context()) == [
        "scope",
        "intent",
        "route",
        "contextualize",
        "trace_config",
        "retrieve",
        "budget",
        "prompt",
    ]


@pytest.mark.asyncio
async def test_without_attachments_the_router_does_not_run():
    steps = RecordingSteps(route=_NOT_CASUAL, contextualize={"queries": _QUERIES}, retrieve=_FOUND)

    assert "intent" not in await _run(steps, _context())


@pytest.mark.asyncio
async def test_a_deployment_without_the_summary_wiring_never_routes():
    steps = RecordingSteps(scope=_ATTACHED, route=_NOT_CASUAL, contextualize={"queries": _QUERIES}, retrieve=_FOUND)
    steps._intent_router = None

    assert "intent" not in await _run(steps, _context())


@pytest.mark.asyncio
async def test_each_step_is_logged_as_it_starts_with_the_number_of_queries_searched(logged_steps):
    queries = SearchQueries(query_list=[Query(query="a"), Query(query="b")])
    steps = RecordingSteps(route=_NOT_CASUAL, contextualize={"queries": queries}, retrieve=_FOUND)

    await _run(steps, _context())

    assert logged_steps == [
        ("classic:scope", {}),
        ("classic:route", {}),
        ("classic:contextualize", {}),
        ("classic:trace_config", {}),
        ("classic:retrieve", {"queries": 2}),
        ("classic:budget", {}),
        ("classic:prompt", {}),
    ]


@pytest.mark.asyncio
async def test_small_talk_skips_the_contextualizer_and_the_search():
    steps = RecordingSteps(route={"casual": _HELLO, "acknowledgement_candidate": False, "retrieval_forced": False})

    assert await _run(steps, _context()) == ["scope", "route", "trace_config", "small_talk"]


@pytest.mark.asyncio
async def test_an_acknowledgement_the_contextualizer_confirms_is_answered_as_small_talk():
    steps = RecordingSteps(
        route={"casual": None, "acknowledgement_candidate": True, "retrieval_forced": False},
        contextualize={"queries": SearchQueries(query_list=[]), "casual": CasualMessagePolicy("acknowledgement", "en")},
    )

    assert await _run(steps, _context()) == ["scope", "route", "contextualize", "trace_config", "small_talk"]


@pytest.mark.asyncio
async def test_forced_retrieval_searches_even_for_small_talk():
    steps = RecordingSteps(
        route={"casual": _HELLO, "acknowledgement_candidate": False, "retrieval_forced": True},
        contextualize={"queries": _QUERIES},
        retrieve=_FOUND,
    )

    ran = await _run(steps, _context(require_retrieval=True))

    assert ran == ["scope", "route", "contextualize", "trace_config", "retrieve", "budget", "prompt"]


@pytest.mark.asyncio
async def test_bypass_reaches_the_contextualize_step_even_for_small_talk():
    # The step records the bypass on the trace; the request is still small talk.
    steps = RecordingSteps(route={"casual": _HELLO, "acknowledgement_candidate": False, "retrieval_forced": False})

    ran = await _run(steps, _context(bypass_query_contextualization=True))

    assert ran == ["scope", "route", "contextualize", "trace_config", "small_talk"]


@pytest.mark.asyncio
async def test_a_web_only_search_that_finds_nothing_ends_without_a_prompt():
    steps = RecordingSteps(
        route=_NOT_CASUAL,
        contextualize={"queries": _QUERIES},
        retrieve={"queries": _QUERIES, "chunks": [], "web_results": []},
    )

    assert await _run(steps, _context(route=Route.WEB)) == [
        "scope",
        "route",
        "contextualize",
        "trace_config",
        "retrieve",
    ]


@pytest.mark.asyncio
async def test_documents_found_nothing_still_build_the_prompt():
    # The model is told no document was retrieved rather than answering blind.
    steps = RecordingSteps(
        route=_NOT_CASUAL,
        contextualize={"queries": _QUERIES},
        retrieve={"queries": _QUERIES, "chunks": [], "web_results": []},
    )

    ran = await _run(steps, _context())

    assert ran == ["scope", "route", "contextualize", "trace_config", "retrieve", "budget", "prompt"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("docs", "summarized"), [(["doc"], True), ([], False)])
async def test_map_reduce_runs_only_when_asked_and_there_is_something_to_summarize(docs, summarized):
    steps = RecordingSteps(
        route={**_NOT_CASUAL, "retrieval_forced": True},
        contextualize={"queries": _QUERIES},
        retrieve=_FOUND,
        budget={"docs": docs},
    )

    ran = await _run(steps, _context(use_map_reduce=True))

    assert ("summarize" in ran) is summarized
    assert ran[-1] == "prompt"


@pytest.mark.asyncio
async def test_a_step_error_reaches_the_caller_unchanged():
    # The router maps our own exceptions to status codes (413 here).
    steps = RecordingSteps(
        route=_NOT_CASUAL,
        contextualize={"queries": _QUERIES},
        retrieve=_FOUND,
        budget=ContextWindowExceededError(5000, 4000),
    )

    with pytest.raises(ContextWindowExceededError):
        await _run(steps, _context())
    assert "prompt" not in steps.ran


_TRACING_VARIABLES = ("LANGSMITH_TRACING", "LANGSMITH_TRACING_V2", "LANGCHAIN_TRACING", "LANGCHAIN_TRACING_V2")


@pytest.mark.asyncio
@pytest.mark.parametrize("variable", ["LANGSMITH_TRACING", "LANGCHAIN_TRACING_V2"])
async def test_a_request_is_never_traced_to_langsmith(monkeypatch, variable):
    # With either variable set, LangChain attaches LangSmith's tracer to a run,
    # which sends the request's messages, sources and prompt to LangSmith.
    from langchain_core.callbacks.manager import AsyncCallbackManager
    from langchain_core.tracers.langchain import LangChainTracer
    from langsmith import utils as langsmith_utils

    tracers: list[dict] = []

    def no_tracer(self, **kwargs):
        tracers.append(kwargs)
        raise RuntimeError("no tracer in a test")  # LangChain logs it and runs untraced

    monkeypatch.setattr(LangChainTracer, "__init__", no_tracer)
    steps = RecordingSteps(route=_NOT_CASUAL, contextualize={"queries": _QUERIES}, retrieve=_FOUND)
    try:
        with patch.dict(os.environ):
            for name in _TRACING_VARIABLES:
                os.environ.pop(name, None)
            os.environ[variable] = "true"
            langsmith_utils.get_env_var.cache_clear()  # langsmith caches what it read

            AsyncCallbackManager.configure()  # what LangGraph calls for each run
            assert tracers, "the variable doesn't turn tracing on: this test checks nothing"
            tracers.clear()

            await _run(steps, _context())
    finally:
        langsmith_utils.get_env_var.cache_clear()

    assert steps.ran[-1] == "prompt"
    assert tracers == []
