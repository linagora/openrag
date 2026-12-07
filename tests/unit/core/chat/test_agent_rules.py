"""Unit tests for ``core.chat.agent`` and ``core.chat.agent_profile``: the agent loop's rules and its profiles."""

from __future__ import annotations

import json

import pytest
from core.chat.agent import (
    LEFT_OUT_RESULT,
    assistant_turn,
    call_signature,
    describe_call,
    leave_out_old_results,
    tool_calls,
)
from core.chat.agent_profile import AgentProfiles
from core.config.agentic import DEFAULT_AGENT_TOOLS, AgenticConfig, AgentProfileConfig
from core.tools import ToolCall
from core.utils.exceptions import ValidationError


def _call(name="search_knowledge", arguments='{"queries": ["x"]}', call_id="abc123def"):
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": arguments}}


# --------------------------------------------------------------------------- #
# Reading the model's tool calls
# --------------------------------------------------------------------------- #


def test_tool_calls_are_read_with_their_id_name_and_arguments():
    message = {
        "role": "assistant",
        "content": None,
        "tool_calls": [_call(), _call("read_passage", '{"source": 1}', "x2")],
    }

    assert tool_calls(message) == [
        ToolCall("abc123def", "search_knowledge", '{"queries": ["x"]}'),
        ToolCall("x2", "read_passage", '{"source": 1}'),
    ]


def test_arguments_sent_as_an_object_are_serialized_and_missing_ones_are_empty():
    message = {"tool_calls": [_call(arguments={"queries": ["é"]}), _call(arguments=None)]}

    assert [call.arguments for call in tool_calls(message)] == ['{"queries": ["é"]}', "{}"]


def test_a_call_without_an_id_gets_one_and_one_without_a_name_is_dropped():
    message = {"tool_calls": [_call(call_id=""), {"id": "y", "function": {"arguments": "{}"}}, "junk"]}

    calls = tool_calls(message)

    assert len(calls) == 1
    assert len(calls[0].id) == 9 and calls[0].id.isalnum()


def test_no_tool_calls_is_an_answer():
    assert tool_calls({"role": "assistant", "content": "The answer."}) == []


def test_the_assistant_turn_keeps_its_text_and_the_calls_that_get_answered():
    calls = [ToolCall("id1", "read_passage", '{"source": 2}')]

    assert assistant_turn({"content": "", "tool_calls": ["raw"]}, calls) == {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {"id": "id1", "type": "function", "function": {"name": "read_passage", "arguments": '{"source": 2}'}}
        ],
    }
    assert assistant_turn({"content": "Let me look."}, calls)["content"] == "Let me look."


# --------------------------------------------------------------------------- #
# The guards
# --------------------------------------------------------------------------- #


def test_two_calls_are_the_same_whatever_the_order_or_spacing_of_their_arguments():
    first = ToolCall("a", "read_passage", json.dumps({"source": 2, "after": 3}))
    second = ToolCall("b", "read_passage", '{ "after":3,  "source":2 }')
    other = ToolCall("c", "read_passage", json.dumps({"source": 2, "after": 2}))

    assert call_signature(first) == call_signature(second)
    assert call_signature(first) != call_signature(other)
    assert call_signature(ToolCall("d", "x", "not json")) == "x:not json"


def test_a_call_is_described_with_its_arguments_compact_and_capped():
    assert describe_call(ToolCall("a", "search_knowledge", '{ "queries" : ["préavis"] }')) == (
        'search_knowledge {"queries": ["préavis"]}'
    )
    assert describe_call(ToolCall("b", "read_passage", "not json")) == "read_passage not json"
    long = describe_call(ToolCall("c", "search_knowledge", json.dumps({"queries": ["x" * 400]})))
    assert len(long) == len("search_knowledge ") + 300 and long.endswith("…")


def test_the_oldest_tool_results_are_left_out_until_the_conversation_fits():
    messages = [
        {"role": "system", "content": "s"},
        {"role": "tool", "tool_call_id": "1", "content": "old " * 50},
        {"role": "tool", "tool_call_id": "2", "content": "new " * 50},
    ]

    def fits(candidate):
        return sum(len(m["content"]) for m in candidate) < 300

    out = leave_out_old_results(messages, fits)

    assert [m["content"] for m in out] == ["s", LEFT_OUT_RESULT, "new " * 50]
    assert messages[1]["content"] == "old " * 50
    assert leave_out_old_results(messages, lambda _m: True) == messages
    everything = leave_out_old_results(messages, lambda _m: False)
    assert [m["content"] for m in everything[1:]] == [LEFT_OUT_RESULT, LEFT_OUT_RESULT]


# --------------------------------------------------------------------------- #
# Profiles
# --------------------------------------------------------------------------- #


def test_the_default_profile_offers_the_two_document_tools():
    profile = AgentProfiles(AgenticConfig()).get(None)

    assert profile.name == "default"
    assert profile.tools == DEFAULT_AGENT_TOOLS == ("search_knowledge", "read_passage")
    assert profile.prompt_name is None
    assert profile.temperature == 0.2
    assert profile.max_tool_rounds == 6
    assert profile.full_passages == 4


def test_a_profile_is_picked_by_name_and_an_unknown_name_is_a_400():
    config = AgenticConfig(
        profiles={
            "default": AgentProfileConfig(),
            "legal": AgentProfileConfig(prompt_name="legal", tools=["search_knowledge"]),
        }
    )
    profiles = AgentProfiles(config)

    assert profiles.get("legal").tools == ("search_knowledge",)
    assert profiles.get("legal").prompt_name == "legal"
    with pytest.raises(ValidationError) as error:
        profiles.get("lawyer")
    assert error.value.status_code == 400
    assert "Unknown agent_profile 'lawyer'. Profiles: default, legal." in error.value.message


def test_the_default_profile_must_exist():
    with pytest.raises(ValueError, match="agentic.default_profile 'legal' is not a profile"):
        AgenticConfig(default_profile="legal")
