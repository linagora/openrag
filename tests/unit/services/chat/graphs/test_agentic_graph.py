"""Unit tests for the ``agentic`` graph (``services.chat.graphs.agentic``) and its steps (``services.chat.agentic``).

The compiled graph runs with the real ``AgentSteps``, a scripted model and a
toy tool, so each test reads as one turn of the agent: what the model was
offered, which calls ran, how the turn ended.
"""

from __future__ import annotations

import asyncio
import copy
import json
import os
from unittest.mock import patch

import pytest
from core.chat.agent import FINALIZE_INSTRUCTION, LEFT_OUT_RESULT, MAX_CALLS_PER_ROUND
from core.chat.agent_profile import AgentProfile
from core.chat.scope import Scope
from core.models.chunk import Chunk
from core.tools import ToolContext, ToolRegistry, tool
from services.chat.agentic import AgentContext, AgentSteps
from services.chat.graphs.agentic import build_agent_graph


class Lookup:
    """One tool, ``lookup(word)``: shows a passage about the word as ``[Source N]``."""

    def __init__(self, *, text: str = "about {word}") -> None:
        self.words: list[str] = []
        self._text = text

    @tool("lookup", "Look a word up.")
    async def lookup(self, ctx: ToolContext, word: str) -> str:
        self.words.append(word)
        number = ctx.sources.number(Chunk(id=word, text=self._text.format(word=word), metadata={}), key=word)
        return f"[Source {number}] {self._text.format(word=word)}"


def _calls(*words: str) -> dict:
    """A reply calling ``lookup`` once per word."""
    tool_calls = [
        {"id": f"call{i:05d}", "type": "function", "function": {"name": "lookup", "arguments": json.dumps({"word": w})}}
        for i, w in enumerate(words)
    ]
    return {"choices": [{"message": {"role": "assistant", "content": None, "tool_calls": tool_calls}}]}


def _answer(text: str) -> dict:
    return {"choices": [{"message": {"role": "assistant", "content": text}, "finish_reason": "stop"}]}


class ScriptedLLM:
    """Replies in order; a callable reply is called for each request. Records what each call was sent."""

    def __init__(self, *replies) -> None:
        self._replies = list(replies)
        self.calls: list[dict] = []

    async def chat(self, messages, **kwargs):
        self.calls.append({"messages": copy.deepcopy(messages), **kwargs})
        reply = self._replies.pop(0) if self._replies else _answer("done [Sources: none]")
        return reply() if callable(reply) else copy.deepcopy(reply)


class Tireless(ScriptedLLM):
    """Looks a new word up whenever it is offered tools, and answers only when it isn't."""

    async def chat(self, messages, **kwargs):
        self.calls.append({"messages": copy.deepcopy(messages), **kwargs})
        if "tools" in kwargs:
            return _calls(f"w{len(self.calls)}")
        return _answer("What I found. [Sources: 1]")


def _context(llm, toolset=None, *, max_tool_rounds=3, max_prompt_tokens=None, sampling=None) -> AgentContext:
    registry = ToolRegistry.from_toolsets(toolset or Lookup())
    return AgentContext(
        profile=AgentProfile("default", None, tuple(registry.names), None, max_tool_rounds),
        llm=llm,
        tools=registry,
        tool_context=ToolContext(scope=Scope(partitions=["p"])),
        sampling=sampling or {},
        max_prompt_tokens=max_prompt_tokens,
    )


_START = {"messages": [{"role": "system", "content": "Rules."}, {"role": "user", "content": "q"}], "rounds": 0}


async def _run(ctx: AgentContext, steps: AgentSteps | None = None) -> dict:
    return await build_agent_graph(steps or AgentSteps()).run(copy.deepcopy(_START), context=ctx)


def _roles(messages: list[dict]) -> list[str]:
    return [m["role"] for m in messages]


@pytest.mark.asyncio
async def test_a_reply_without_calls_is_the_answer():
    llm = ScriptedLLM(_answer("Hello! [Sources: none]"))
    ctx = _context(llm, sampling={"temperature": 0.1, "metadata": {"m": 1}})

    state = await _run(ctx)

    assert state["response"]["choices"][0]["message"]["content"] == "Hello! [Sources: none]"
    assert state.get("rounds") == 0 and not state.get("finalized")
    assert len(llm.calls) == 1
    assert [t["function"]["name"] for t in llm.calls[0]["tools"]] == ["lookup"]
    assert llm.calls[0]["temperature"] == 0.1 and llm.calls[0]["metadata"] == {"m": 1}


@pytest.mark.asyncio
async def test_the_model_reads_its_calls_results_then_answers():
    toys = Lookup()
    llm = ScriptedLLM(_calls("acme", "orange"), _answer("ACME and Orange. [Sources: 1, 2]"))
    ctx = _context(llm, toys)

    state = await _run(ctx)

    assert toys.words == ["acme", "orange"]
    assert state["rounds"] == 1
    sent = llm.calls[1]["messages"]
    assert _roles(sent) == ["system", "user", "assistant", "tool", "tool"]
    assert [m["tool_call_id"] for m in sent[3:]] == [c["id"] for c in sent[2]["tool_calls"]]
    assert [m["content"] for m in sent[3:]] == ["[Source 1] about acme", "[Source 2] about orange"]
    assert [chunk.id for chunk in ctx.tool_context.sources.entries] == ["acme", "orange"]
    assert "tools" in llm.calls[1], "the model is offered the tools again after reading the results"


@pytest.mark.asyncio
async def test_when_the_rounds_run_out_the_model_answers_without_tools():
    llm = Tireless()

    state = await _run(_context(llm, max_tool_rounds=2))

    assert state["rounds"] == 2 and state["finalized"] is True
    assert len(llm.calls) == 3
    last = llm.calls[-1]
    assert "tools" not in last
    assert last["messages"][-1] == {"role": "user", "content": FINALIZE_INSTRUCTION}, "read last, after the results"
    assert _roles(last["messages"])[-2] == "tool", "it answers from the results it read"
    assert last["messages"][0] == llm.calls[0]["messages"][0], "the system prompt is unchanged"
    assert state["response"]["choices"][0]["message"]["content"] == "What I found. [Sources: 1]"


@pytest.mark.asyncio
async def test_a_call_already_made_is_answered_without_running_again():
    toys = Lookup()
    llm = ScriptedLLM(_calls("acme"), _calls("acme"), _answer("ACME. [Sources: 1]"))

    state = await _run(_context(llm, toys))

    assert toys.words == ["acme"]
    second_result = state["messages"][-1]
    assert second_result["role"] == "tool"
    assert second_result["content"] == "Error: you already made this call: its result is above."


@pytest.mark.asyncio
async def test_a_round_runs_at_most_its_cap_of_calls():
    toys = Lookup()
    words = [f"w{i}" for i in range(MAX_CALLS_PER_ROUND + 2)]
    llm = ScriptedLLM(_calls(*words), _answer("done"))

    state = await _run(_context(llm, toys))

    assert toys.words == words[:MAX_CALLS_PER_ROUND]
    results = [m for m in state["messages"] if m["role"] == "tool"]
    assert len(results) == len(words), "every call gets an answer"
    assert all("Make this one again if you still need it." in m["content"] for m in results[MAX_CALLS_PER_ROUND:])


@pytest.mark.asyncio
async def test_the_calls_of_a_round_run_at_once_and_their_results_keep_the_call_order():
    class Slow:
        def __init__(self) -> None:
            self.all_started = asyncio.Barrier(3)
            self.finished: list[str] = []

        @tool("lookup", "Look a word up.")
        async def lookup(self, ctx: ToolContext, word: str) -> str:
            # Each call waits for the three to have started: run one after another, the first never would.
            await asyncio.wait_for(self.all_started.wait(), 1)
            await asyncio.sleep({"a": 0.03, "b": 0.02, "c": 0.01}[word])
            self.finished.append(word)
            return f"about {word}"

    toys = Slow()
    llm = ScriptedLLM(_calls("a", "b", "c"), _answer("done"))

    state = await _run(_context(llm, toys))

    assert toys.finished == ["c", "b", "a"], "the last call finished first: they ran at once"
    results = [m for m in state["messages"] if m["role"] == "tool"]
    assert [m["content"] for m in results] == ["about a", "about b", "about c"]
    assert [m["tool_call_id"] for m in results] == ["call00000", "call00001", "call00002"]


@pytest.mark.asyncio
async def test_a_failing_tool_is_an_error_the_model_reads():
    class Broken:
        @tool("lookup", "Look a word up.")
        async def lookup(self, ctx: ToolContext, word: str) -> str:
            raise RuntimeError("database password is hunter2")

    llm = ScriptedLLM(_calls("acme"), _answer("I could not look it up."))

    state = await _run(_context(llm, Broken()))

    assert state["messages"][-1]["content"] == "Error: 'lookup' failed."
    assert state["response"]["choices"][0]["message"]["content"] == "I could not look it up."


@pytest.mark.asyncio
async def test_when_the_window_is_full_the_model_answers_with_old_results_left_out():
    llm = ScriptedLLM(_calls("acme"), _answer("From what fits. [Sources: none]"))
    ctx = _context(llm, Lookup(text="word " * 400), max_prompt_tokens=150)

    state = await _run(ctx)

    assert state["finalized"] is True and state["rounds"] == 1
    assert len(llm.calls) == 2
    last = llm.calls[-1]
    assert "tools" not in last
    assert last["messages"][-2:] == [
        {"role": "tool", "tool_call_id": "call00000", "content": LEFT_OUT_RESULT},
        {"role": "user", "content": FINALIZE_INSTRUCTION},
    ]


@pytest.mark.asyncio
async def test_a_conversation_too_long_for_the_tools_is_answered_without_them():
    llm = ScriptedLLM(_answer("Short answer."))

    state = await _run(_context(llm, max_prompt_tokens=5))

    assert state["finalized"] is True
    assert "tools" not in llm.calls[0]


class Unbounded(AgentSteps):
    """Steps whose round limit never stops the loop: only LangGraph's recursion limit can."""

    def may_call_tools(self, state, ctx):
        return True


@pytest.mark.asyncio
async def test_the_recursion_limit_ends_with_an_answer_not_an_error():
    llm = Tireless()

    state = await _run(_context(llm, max_tool_rounds=2), Unbounded())

    assert state["finalized"] is True
    assert state["response"]["choices"][0]["message"]["content"] == "What I found. [Sources: 1]"
    assert "tools" not in llm.calls[-1]


@pytest.mark.asyncio
async def test_each_step_is_logged_as_it_starts_with_the_calls_a_tools_round_runs(logged_steps):
    llm = ScriptedLLM(_calls("acme", "orange"), _answer("ACME and Orange. [Sources: 1, 2]"))

    await _run(_context(llm))

    assert logged_steps == [
        ("agentic:agent", {"round": 1}),
        ("agentic:tools", {"round": 1, "calls": 2, "tools": 'lookup {"word": "acme"}, lookup {"word": "orange"}'}),
        ("agentic:agent", {"round": 2}),
    ]


@pytest.mark.parametrize(
    ("context", "steps", "reason"),
    [
        ({"max_tool_rounds": 1}, None, "no rounds left"),
        ({"max_prompt_tokens": 5}, None, "window full"),
        ({"max_tool_rounds": 1}, Unbounded(), "recursion limit"),
    ],
)
@pytest.mark.asyncio
async def test_finalize_is_logged_with_why_the_model_answers_without_tools(logged_steps, context, steps, reason):
    await _run(_context(Tireless(), **context), steps)

    assert logged_steps[-1] == ("agentic:finalize", {"reason": reason})


@pytest.mark.asyncio
async def test_a_reply_whose_only_call_has_no_name_is_the_answer():
    nameless = {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": "The answer. [Sources: none]",
                    "tool_calls": [{"id": "x", "type": "function", "function": {"arguments": "{}"}}],
                },
                "finish_reason": "tool_calls",
            }
        ]
    }
    llm = ScriptedLLM(nameless)

    state = await _run(_context(llm))

    assert len(llm.calls) == 1 and state.get("rounds") == 0
    assert state["response"]["choices"][0]["message"]["content"] == "The answer. [Sources: none]"


_TRACING_VARIABLES = ("LANGSMITH_TRACING", "LANGCHAIN_TRACING_V2", "LANGSMITH_TRACING_V2", "LANGCHAIN_TRACING")


@pytest.mark.asyncio
@pytest.mark.parametrize("variable", ["LANGSMITH_TRACING", "LANGCHAIN_TRACING_V2"])
async def test_a_request_is_never_traced_to_langsmith(monkeypatch, variable):
    # As for classic: with either variable set, LangChain would send the
    # conversation and every tool result to LangSmith.
    from langchain_core.callbacks.manager import AsyncCallbackManager
    from langchain_core.tracers.langchain import LangChainTracer
    from langsmith import utils as langsmith_utils

    tracers: list[dict] = []

    def no_tracer(self, **kwargs):
        tracers.append(kwargs)
        raise RuntimeError("no tracer in a test")  # LangChain logs it and runs untraced

    monkeypatch.setattr(LangChainTracer, "__init__", no_tracer)
    llm = ScriptedLLM(_calls("acme"), _answer("ACME. [Sources: 1]"))
    try:
        with patch.dict(os.environ):
            for name in _TRACING_VARIABLES:
                os.environ.pop(name, None)
            os.environ[variable] = "true"
            langsmith_utils.get_env_var.cache_clear()  # langsmith caches what it read

            AsyncCallbackManager.configure()  # what LangGraph calls for each run
            assert tracers, "the variable doesn't turn tracing on: this test checks nothing"
            tracers.clear()

            state = await _run(_context(llm))
    finally:
        langsmith_utils.get_env_var.cache_clear()

    assert state["rounds"] == 1
    assert tracers == []
