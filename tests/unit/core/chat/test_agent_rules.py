"""Unit tests for ``core.chat.agent`` and ``core.chat.agent_profile``: the agent loop's rules and its profiles."""

from __future__ import annotations

import json

import pytest
from core.chat.agent import (
    assistant_turn,
    call_signature,
    describe_call,
    leave_out_old_results,
    make_room,
    skipped_search,
    tool_calls,
)
from core.chat.agent_profile import AgentProfiles
from core.config.agentic import DEFAULT_AGENT_TOOLS, AgenticConfig, AgentProfileConfig
from core.models.chunk import Chunk
from core.tools import ToolCall
from core.tools.passages import passage, passages, shown_sources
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


@pytest.mark.parametrize(
    ("message", "skipped"),
    [
        ({"role": "assistant", "content": "Macron said X."}, True),
        ({"role": "assistant", "content": "I would need to run a search."}, True),
        ({"role": "assistant", "content": None}, True),
        ({"role": "assistant", "content": "Hello!\n\n[Sources: none]"}, False),
        ({"role": "assistant", "content": "Thanks! [ sources : None ]"}, False),
        ({"role": "assistant", "content": None, "tool_calls": [_call()]}, False),
        ({"role": "assistant", "content": "X.", "tool_calls": [{"id": "c", "function": {}}]}, True),
    ],
)
def test_a_first_reply_skipped_the_search_unless_it_calls_a_tool_or_needs_no_document(message, skipped):
    assert skipped_search(message) is skipped


# --------------------------------------------------------------------------- #
# Fitting the conversation
# --------------------------------------------------------------------------- #


def _size(message: dict) -> int:
    return len(message.get("content") or "")


def _total(messages: list[dict]) -> int:
    return sum(_size(message) for message in messages)


def _found(*numbers: int, words: int = 300) -> str:
    """A search's result showing a long passage under each number."""
    chunks = [(n, Chunk(id=str(n), text="word " * words, metadata={"partition": "p", "file_id": "f"})) for n in numbers]
    return "Passages, best match first.\n\n" + passages([passage(n, chunk) for n, chunk in chunks])


def _round(call_id: str, query: str, content: str) -> list[dict]:
    """One round: a search and its result."""
    call = _call(arguments=json.dumps({"queries": [query]}), call_id=call_id)
    return [
        {"role": "assistant", "content": None, "tool_calls": [call]},
        {"role": "tool", "tool_call_id": call_id, "content": content},
    ]


def _signature(query: str) -> str:
    return call_signature(ToolCall("", "search_knowledge", json.dumps({"queries": [query]})))


_QUESTION = [{"role": "system", "content": "s"}, {"role": "user", "content": "q"}]


def test_old_results_are_shortened_first_oldest_first_then_left_out():
    messages = [*_QUESTION, *_round("1", "a", _found(1, 2)), *_round("2", "b", _found(3))]
    full = _total(messages)

    assert leave_out_old_results(messages, _size, full) == messages

    one = leave_out_old_results(messages, _size, full - 1)
    assert one[3]["content"].startswith("(Shortened to make room") and shown_sources(one[3]["content"]) == [1, 2]
    assert one[5] == messages[5], "the newest result is cut last"

    nothing_fits = leave_out_old_results(messages, _size, 0)
    assert [m["content"] for m in nothing_fits if m["role"] == "tool"] == [
        "(Left out to make room. It showed sources 1, 2.)",
        "(Left out to make room. It showed source 3.)",
    ]
    assert messages[3]["content"] == _found(1, 2), "the conversation given is not changed"
    assert leave_out_old_results(nothing_fits, _size, 0) == nothing_fits


def test_an_error_is_not_cut_down():
    messages = [*_QUESTION, *_round("1", "a", "Error: " + "x" * 500)]

    assert leave_out_old_results(messages, _size, 0) == messages


def test_room_is_made_from_the_earlier_rounds_and_their_calls_can_be_made_again():
    messages = [*_QUESTION, *_round("id", "a", _found(1)), *_round("id", "b", _found(2)), *_round("id", "c", _found(3))]
    made = [_signature("a"), _signature("b"), _signature("c")]
    full = _total(messages)

    assert make_room(messages, made, _size, window=full, target=10) == (messages, made), "it fits: nothing changes"

    out, left = make_room(messages, made, _size, window=full - 1, target=full - 500)
    assert out[3]["content"].startswith("(Shortened") and out[5:] == messages[5:]
    assert left == [_signature("b"), _signature("c")]

    out, left = make_room(messages, made, _size, window=full - 1, target=0)
    assert [m["content"][:10] for m in (out[3], out[5])] == ["(Shortened", "(Shortened"], (
        "excerpts fit: none is left out"
    )
    assert left == [_signature("c")]

    out, left = make_room(messages, made, _size, window=_size(messages[7]) + 400, target=0)
    assert out[3]["content"] == (
        "(Left out to make room. It showed source 1. `read_passage` shows one again, or make this call again.)"
    )
    assert out[7] == messages[7], "the last round has not been read yet"
    assert left == [_signature("c")]


def test_the_last_round_is_shortened_when_the_earlier_ones_are_not_enough_but_never_left_out():
    messages = [*_QUESTION, *_round("1", "a", _found(1)), *_round("2", "b", _found(2, 3))]
    full = _size(messages[5])

    out, left = make_room(messages, [_signature("a"), _signature("b")], _size, window=full - 100, target=0)

    assert out[3]["content"].startswith("(Left out")
    assert out[5]["content"].startswith("(Shortened") and shown_sources(out[5]["content"]) == [2, 3]
    assert left == [], "both calls can be made again"


def test_the_last_round_keeps_as_much_of_every_passage_as_fits():
    messages = [*_QUESTION, *_round("1", "a", _found(1, 2, words=600))]
    result = _size(messages[3])

    out, _ = make_room(messages, [], _size, window=result * 3 // 5, target=0)
    tight, _ = make_room(messages, [], _size, window=1300, target=0)

    for cut in (out, tight):
        content = cut[3]["content"]
        assert content.count("(Shortened") == 1 and shown_sources(content) == [1, 2]
        first, second = (block.count("word") for block in content.split("[Source ")[1:])
        assert first == second, "cut evenly"
    assert _size(out[3]) > 2 * _size(tight[3])


def _search_and_read(search: str, read: str) -> list[dict]:
    """One round: a search and a ``read_passage``, with their results."""
    calls = [
        _call(arguments=json.dumps({"queries": ["a"]}), call_id="s1"),
        _call(name="read_passage", arguments='{"source": 1}', call_id="r1"),
    ]
    return [
        {"role": "assistant", "content": None, "tool_calls": calls},
        {"role": "tool", "tool_call_id": "s1", "content": search},
        {"role": "tool", "tool_call_id": "r1", "content": read},
    ]


def test_the_last_round_shortens_its_searches_but_never_a_passage_read_in_full():
    messages = [*_QUESTION, *_search_and_read(_found(2, 3), _found(1))]

    out, _ = make_room(messages, [], _size, window=_total(messages) - 100, target=0)

    assert out[3]["content"].startswith("(Shortened") and shown_sources(out[3]["content"]) == [2, 3]
    assert out[4] == messages[4], "the model asked to read it in full"


def test_when_shortening_the_last_round_s_searches_is_not_enough_nothing_is_cut():
    messages = [*_QUESTION, *_search_and_read(_found(2), _found(1, words=600))]

    assert make_room(messages, ["m"], _size, window=_size(messages[4]), target=0) == (messages, ["m"])


def test_results_stay_whole_when_cutting_them_down_is_not_enough():
    messages = [*_QUESTION, *_round("1", "a", _found(1)), *_round("2", "b", _found(2))]

    assert make_room(messages, ["m"], _size, window=100, target=50) == (messages, ["m"])


def test_a_tool_result_the_client_sent_in_its_history_is_not_this_turn_s():
    history = _round("old", "a", _found(1))
    messages = [*history, *_QUESTION, *_round("1", "b", _found(2)), *_round("2", "c", _found(3))]

    out, _ = make_room(messages, [], _size, window=_total(messages) - 1, target=0)

    assert out[:2] == history
    assert out[5]["content"].startswith("(Shortened")


@pytest.mark.parametrize(
    ("numbers", "expected"),
    [([4], "source 4."), ([3, 5, 6, 7], "sources 3, 5 to 7."), ([1, 2, 9], "sources 1, 2, 9.")],
)
def test_the_note_lists_the_sources_shown(numbers, expected):
    messages = [*_QUESTION, *_round("1", "a", _found(*numbers))]

    assert expected in leave_out_old_results(messages, _size, 0)[3]["content"]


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
