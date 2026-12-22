"""The agent loop's rules with no I/O: reading the model's tool calls, the guards, fitting the conversation.

``services.chat.agentic`` runs the loop: the model calls tools, reads their
results, and answers. The rules here keep it bounded. A round runs at most
``MAX_CALLS_PER_ROUND`` calls, and a call made earlier in the turn is not run
again (the loop guard), its result being already in the conversation. When
the conversation outgrows the window, the older results are cut down so that
the agent can go on (``make_room``). When the rounds run out, or that isn't
enough, the model answers once more without tools, told so by
``FINALIZE_INSTRUCTION`` after the results. The turn's first reply must search
(``skipped_search``).
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Callable
from functools import partial

from core.tools import ToolCall
from core.tools.passages import DEFAULT_EXCERPT_CHARS, shorten_passages, shown_sources

#: Calls a round runs; the model is told to make the others again if it still needs them.
MAX_CALLS_PER_ROUND = 5

#: What ``finalize`` adds after the tool results, as a user message: the last thing
#: the model reads. Added to the system prompt instead, thousands of tokens of
#: results earlier, a model (kimi-k3) went on with its plan ("let me read one more
#: passage") and that was the answer. A user message, since Mistral's template
#: refuses a system message after a tool result.
FINALIZE_INSTRUCTION = (
    "You can't call tools any more. Answer my previous message now, from the passages your tools "
    "returned and following your rules, without saying you will search or read more. "
    "Say what you could not find."
)

#: The share of the window ``make_room`` brings the conversation down to.
ROOM_TARGET = 0.7

#: Characters each passage of the last round keeps, the first that fits: the model has
#: not read them yet, so they are cut evenly and as little as needed.
_LAST_ROUND_CHARS = (1600, 1200, 800, DEFAULT_EXCERPT_CHARS)

#: What a shortened tool result starts with, and what the model can do about it.
#: The tools whose result is a passage the model asked to read in full: in the round
#: that just ran, it stays whole, since what the model asked for may be past any cut.
_READS_IN_FULL = frozenset({"read_passage"})

_SHORTENED = "(Shortened to make room: its passages are excerpts now."
_REOPEN = " `read_passage` shows one in full again."

#: How the note left in place of a tool result starts.
_LEFT_OUT = "(Left out to make room."


def tool_calls(message: dict) -> list[ToolCall]:
    """The tool calls of an assistant *message*, each with an id and its arguments as a JSON string.

    A call without a tool name is dropped: nothing could answer it. Arguments
    a provider sends as an object are serialized; a missing id is made up, as
    every call must be answered under its id.
    """
    calls = []
    for raw in message.get("tool_calls") or []:
        function = raw.get("function") if isinstance(raw, dict) else None
        name = function.get("name") if isinstance(function, dict) else None
        if not isinstance(name, str) or not name:
            continue
        arguments = function.get("arguments")
        if isinstance(arguments, dict | list):
            arguments = json.dumps(arguments, ensure_ascii=False)
        elif not isinstance(arguments, str):
            arguments = "{}"
        call_id = raw.get("id")
        if not isinstance(call_id, str) or not call_id:
            # Nine letters and digits: the id shape Mistral's chat template accepts.
            call_id = "call" + uuid.uuid4().hex[:5]
        calls.append(ToolCall(call_id, name, arguments))
    return calls


def assistant_turn(message: dict, calls: list[ToolCall]) -> dict:
    """The assistant's turn as the conversation keeps it: its text, if any, and the *calls* that get answered."""
    content = message.get("content")
    return {
        "role": "assistant",
        "content": content if isinstance(content, str) and content else None,
        "tool_calls": [
            {"id": call.id, "type": "function", "function": {"name": call.name, "arguments": call.arguments}}
            for call in calls
        ],
    }


#: Characters of a call's arguments a log line shows.
_LOGGED_ARGUMENTS_CHARS = 300


def describe_call(call: ToolCall) -> str:
    """*call* as a log line shows it: the tool and its arguments, compact, ``search_knowledge {"queries": [...]}``."""
    try:
        arguments = json.dumps(json.loads(call.arguments or "{}"), ensure_ascii=False)
    except ValueError:
        arguments = call.arguments
    if len(arguments) > _LOGGED_ARGUMENTS_CHARS:
        arguments = arguments[: _LOGGED_ARGUMENTS_CHARS - 1] + "…"
    return f"{call.name} {arguments}"


def call_signature(call: ToolCall) -> str:
    """What makes two calls the same: the tool and its arguments, whatever their order or spacing."""
    try:
        arguments = json.dumps(json.loads(call.arguments or "{}"), sort_keys=True, ensure_ascii=False)
    except ValueError:
        arguments = call.arguments
    return f"{call.name}:{arguments}"


def leave_out_old_results(
    messages: list[dict],
    size: Callable[[dict], int],
    room: int,
    *,
    target: int | None = None,
    start: int = 0,
    end: int | None = None,
    can_call: bool = False,
) -> list[dict]:
    """*messages* with their old tool results cut down until they fit in *room*, *size* measuring each.

    Two passes, each oldest first: the passages of a result are cut to
    excerpts, then, only when the conversation still doesn't fit, a result is
    replaced by a note of the sources it showed. A pass that starts goes on
    down to *target* (*room* when not given). Only the results from *start*
    to *end* are touched, and never an error, which is short already. The
    calls stay, so each still has its answer. When even leaving every result
    out isn't enough, that is what is returned.

    *can_call* says in the result what the model can do about it: it can
    still call tools in the loop, not in ``finalize``.
    """
    results = _results(messages, start, end)
    target = room if target is None else target
    out = messages
    for how in (_shortened, _left_out):
        if _total(out, size) > room:
            out = _cut_down(out, results, how, size, target, can_call=can_call)
    return out


def make_room(
    messages: list[dict], calls_made: list[str], size: Callable[[dict], int], *, window: int, target: int
) -> tuple[list[dict], list[str]]:
    """*messages* cut down so that the agent can go on, and the calls it still can't repeat.

    Nothing changes while they fit in *window*, nor when cutting down can't
    make them fit: the agent then has to answer. Only this turn's results
    are cut down, the earlier rounds' first, to *target*: it is below
    *window* so that the next rounds don't each cut the conversation again.
    The last round's searches, which the model has not read yet, are cut
    down only when that isn't enough, evenly and no more than needed, and
    never left out: the model can open the passages it needs again. A
    passage the last round read in full (``_READS_IN_FULL``) is never cut:
    the model asked for all of it. A call whose result was cut down can be
    made again: its signature leaves *calls_made*.
    """
    if _total(messages, size) <= window:
        return messages, calls_made
    start = max((i for i, m in enumerate(messages) if m.get("role") == "user"), default=-1) + 1
    last_round = max((i for i, m in enumerate(messages) if m.get("tool_calls")), default=0)
    out = leave_out_old_results(messages, size, window, target=target, start=start, end=last_round, can_call=True)
    reads = _reads_in_full(out, last_round)
    searches = [index for index in _results(out, last_round, None) if index not in reads]
    for chars in _LAST_ROUND_CHARS:
        if _total(out, size) <= window:
            break
        how = partial(_shortened, max_chars=chars)
        out = _cut_down(out, searches, how, size, 0, can_call=True)
    if _total(out, size) > window:
        return messages, calls_made
    again = _calls_of_changed_results(messages, out)
    return out, [signature for signature in calls_made if signature not in again]


def _total(messages: list[dict], size: Callable[[dict], int]) -> int:
    return sum(size(message) for message in messages)


def _results(messages: list[dict], start: int, end: int | None) -> list[int]:
    """Where the tool results are between *start* and *end*, errors aside: they are short already."""
    return [
        index
        for index in range(len(messages))[start:end]
        if messages[index].get("role") == "tool" and not str(messages[index].get("content")).startswith("Error:")
    ]


def _reads_in_full(messages: list[dict], turn: int) -> set[int]:
    """Where the results of *turn*'s calls that read a passage in full are."""
    names = {call.id: call.name for call in tool_calls(messages[turn])}
    return {
        index
        for index in range(turn + 1, len(messages))
        if messages[index].get("role") == "tool"
        and names.get(messages[index].get("tool_call_id", "")) in _READS_IN_FULL
    }


def _cut_down(
    messages: list[dict],
    results: list[int],
    how: Callable[[str, bool], str],
    size: Callable[[dict], int],
    room: int,
    *,
    can_call: bool,
) -> list[dict]:
    """*messages* with the *results* cut down by *how*, in order, until they take at most *room*."""
    out = list(messages)
    taken = _total(out, size)
    for index in results:
        if taken <= room:
            break
        smaller = {**out[index], "content": how(str(out[index].get("content") or ""), can_call)}
        saved = size(out[index]) - size(smaller)
        if saved > 0:
            out[index] = smaller
            taken -= saved
    return out


def _shortened(content: str, can_call: bool, max_chars: int = DEFAULT_EXCERPT_CHARS) -> str:
    shorter = shorten_passages(content, max_chars)
    if shorter == content:
        return content
    shorter = shorter.removeprefix(f"{_SHORTENED}{_REOPEN})\n")
    return f"{_SHORTENED}{_REOPEN if can_call else ''})\n{shorter}"


def _left_out(content: str, can_call: bool) -> str:
    if content.startswith(_LEFT_OUT):
        return content
    sources = shown_sources(content)
    note = _LEFT_OUT
    if sources:
        note += f" It showed {'source' if len(sources) == 1 else 'sources'} {_ranges(sources)}."
    if can_call:
        note += (
            " `read_passage` shows one again, or make this call again." if sources else " You can make this call again."
        )
    return f"{note})"


def _ranges(numbers: list[int]) -> str:
    """*numbers* in order, runs joined: ``3, 5 to 9``."""
    runs: list[list[int]] = []
    for number in sorted(numbers):
        if runs and number == runs[-1][-1] + 1:
            runs[-1].append(number)
        else:
            runs.append([number])
    return ", ".join(f"{run[0]} to {run[-1]}" if len(run) > 2 else ", ".join(map(str, run)) for run in runs)


def _calls_of_changed_results(before: list[dict], after: list[dict]) -> set[str]:
    """The signatures of the calls whose result differs between *before* and *after*.

    A result is matched with the calls of the assistant turn just before it:
    a provider may use the same call ids in every round.
    """
    signatures: dict[str, str] = {}
    changed = set()
    for old, new in zip(before, after, strict=True):
        if old.get("tool_calls"):
            signatures = {call.id: call_signature(call) for call in tool_calls(old)}
        elif old.get("role") == "tool" and old.get("content") != new.get("content"):
            changed.add(signatures.get(old.get("tool_call_id", ""), ""))
    return changed


#: The tag the prompt asks for on a reply that needs no document: a greeting, thanks, a farewell.
_NO_SOURCES_TAG = re.compile(r"\[\s*Sources\s*:\s*none\s*\]", re.IGNORECASE)


def skipped_search(message: dict) -> bool:
    """Whether *message*, the turn's first reply, answers without searching when it should have.

    The prompt has the model search before any question about the documents,
    and end a reply that needs none (greetings, thanks) with ``[Sources: none]``.
    A first reply with neither a tool call nor that tag answered from memory
    or from earlier answers, which are not sources.
    """
    if tool_calls(message):
        return False
    return not _NO_SOURCES_TAG.search(message.get("content") or "")


__all__ = [
    "FINALIZE_INSTRUCTION",
    "MAX_CALLS_PER_ROUND",
    "ROOM_TARGET",
    "assistant_turn",
    "call_signature",
    "describe_call",
    "leave_out_old_results",
    "make_room",
    "skipped_search",
    "tool_calls",
]
