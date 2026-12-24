"""Source citation extraction and streaming filtering helpers."""

from __future__ import annotations

import asyncio
import copy
import json
import re
import unicodedata
from collections.abc import Awaitable, Callable

import httpx
from core.utils.exceptions import InferenceError, OpenRAGError
from core.utils.logging import get_logger

logger = get_logger()

_EMAIL_RE = re.compile(r"(?<![\w.+-])[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}(?![\w.-])")
# Models copy the prompt's markdown literally (`[Sources: none]` in backticks,
# **Sources:** in bold) and move the emphasis around freely: outside the
# brackets, inside them around the label ([**Sources:** none],
# [**Sources**]: 1, 3), or around the value ([Sources: **1, 3**],
# [Sources: **1**, **3**]). So emphasis/code marks are accepted at every
# boundary of the tag, and are part of it when it is stripped.
#
# Every run of marks or whitespace in the [Sources: ...] regexes below is
# possessive, and so is the whitespace before an inline marker, so a failed
# search never retries the ways of splitting a run between neighbours (a long
# run of marks or spaces after the value made it quadratic). That loses no
# match: what follows a run either cannot start with one of its characters or
# is another run that would take the same ones, so giving any back could not
# help. The lookbehinds enter the leading whitespace and mark runs only at their
# first character, for the same reason: a match starting mid-run is never
# needed, starting at the run covers it. After the value, whitespace stays on
# the tag's line unless a closing bracket follows, which is what the
# end-of-line lookahead needs anyway.
#
# The label up to its colon, with marks allowed before and after each bracket
# and around "Sources".
_SOURCES_LABEL_PREFIX = (
    r"\n?(?<![ \t])[ \t]*+(?<![*_`])[*_`]*+\[?[*_`]*+(?<![^\W_])(?<![^\W_]_)Sources?[*_`]*+\]?[*_`]*+\s*+"
)
_SOURCES_LABEL_VALUE_PREFIX = r"\s*+[*_`]*+\[?[ \t]*+"
_SOURCES_LABEL = _SOURCES_LABEL_PREFIX + r":" + _SOURCES_LABEL_VALUE_PREFIX
# The parser accepts separators (including line breaks and emphasis) before
# each number. Keep the fragment check in step with that number grammar.
_SOURCES_NUMBER_SEPARATOR = r"[,\s*_`]*+"
# A closing bracket may follow commas, whitespace or emphasis, and may be on
# the next line. The prefix check shares this parser rule.
_SOURCES_TAG_CLOSE = r"[,\s*_`]*+\]"
# Break the label as soon as its value starts with parser-recognized citation
# syntax. A model can copy just that prefix from a longer prose line, so the
# trailing text cannot be used to decide whether the colon is safe. In
# particular, don't add a word boundary after "none": the parser accepts the
# copied "Sources: none" prefix even when the source line continues a word.
_SOURCES_TAG_PREFIX_COLON_RE = re.compile(
    _SOURCES_LABEL_PREFIX
    + r":(?="
    + _SOURCES_LABEL_VALUE_PREFIX
    + r"(?:"
    + _SOURCES_NUMBER_SEPARATOR
    + r"\d"
    + r"|[*_`]*+none"
    + r"|"
    + _SOURCES_TAG_CLOSE
    + r"))",
    re.IGNORECASE,
)
# Any whitespace but a newline may end the line, as the final rstrip() removes
# all of it: a no-break space after a tag must not hide the tag from the strip.
_SOURCES_TAG_TAIL = r"(?:[.*_`]|[^\S\n])*+(?=\n|$)"
# A bracketed tag ends at its closing bracket; an unbracketed tag ends at line end.
_SOURCES_TAG_END = r"(?:" + _SOURCES_TAG_CLOSE + r"|[,*_` \t]*+)" + _SOURCES_TAG_TAIL
_SOURCES_NONE_RE = re.compile(
    _SOURCES_LABEL + r"[*_`]*+none" + _SOURCES_TAG_END,
    re.IGNORECASE,
)
# Each number may carry its own marks and separators ([Sources: **1**, **3**]),
# and a long list may wrap onto the next line. The repetition itself is not
# possessive: when what follows the last number is not the end of the tag
# ("Sources: 1\n2. Next item"), it gives numbers back one at a time, which
# costs one short scan each since every separator run stops at the next digit.
_SOURCES_NUMS_RE = re.compile(
    _SOURCES_LABEL + r"((?:" + _SOURCES_NUMBER_SEPARATOR + r"\d++)+)" + _SOURCES_TAG_END,
    re.IGNORECASE,
)
# An empty tag ([Sources: ]) cites nothing but is still stripped. It needs its
# closing bracket: a bare "Sources:" at the end of a line may just be prose.
_SOURCES_EMPTY_RE = re.compile(
    _SOURCES_LABEL + _SOURCES_TAG_CLOSE + _SOURCES_TAG_TAIL,
    re.IGNORECASE,
)
# Inline markers ([Source 2], [Sources 1, 3]) take the whitespace before them,
# entered at its first character like the label above. The runs inside the
# bracket need not be possessive: each lies between characters it cannot take
# (the bracket, "Sources", a digit, a comma), so it matches in one way only.
_INLINE_SOURCE_NUMS_RE = re.compile(
    r"(?<![ \t])[ \t]*+\[\s*Sources?\s+(\d+(?:\s*,\s*\d+)*)\s*\]",
    re.IGNORECASE,
)
_UNCLOSED_SOURCE_NUMS_RE = re.compile(
    r"(?<![ \t])[ \t]*+\[\s*Sources?\s+(\d+(?:\s*,\s*\d+)*)\s*(?=\n|$)",
    re.IGNORECASE,
)
_DANGLING_SOURCE_RE = re.compile(r"(?<![ \t])[ \t]*+\[\s*Sources?\s*(?=\n|$)", re.IGNORECASE)
_UNTRUSTED_SOURCE_BLOCK_RE = re.compile(r"\[\s*(sources?)\b(?![ \t]*\])(\s*:)?", re.IGNORECASE)


def neutralize_sources_tags(text: str) -> str:
    """Break citation labels and bracketed source markers recognized by the parser."""

    text = _UNTRUSTED_SOURCE_BLOCK_RE.sub(
        lambda match: "(" + match.group(1) + (" " if match.group(2) else ""),
        text,
    )

    text = _SOURCES_TAG_PREFIX_COLON_RE.sub(lambda match: match.group(0)[:-1] + " ", text)
    return text


def _sanitize_log_preview(text: str, max_length: int = 150) -> str:
    preview = _EMAIL_RE.sub("***@***", text)
    if len(preview) > max_length:
        preview = preview[-max_length:]
    return preview


# No source index has more digits than this, and int() refuses a string of more
# than 4,300 digits, which a model can still write.
_MAX_CITATION_DIGITS = 9


def _citation_index(digits: str) -> int:
    """The 1-based source index ``digits`` cites, or 0, which matches no source, if too long to be one."""
    # ``\d`` matches every Unicode decimal digit, and int() reads them all, so a
    # zero is any digit whose value is 0, not only the ASCII one.
    significant = "".join(str(unicodedata.decimal(c)) for c in digits).lstrip("0")
    if len(significant) > _MAX_CITATION_DIGITS:
        return 0
    return int(significant or "0")


# Removing a tag can expose another: once an inline marker or a trailing
# [Sources: none] is gone, the [Sources: 1, 3] before it ends its line
# ("... [Sources: 1, 3][Source 1]"). So stripping repeats until nothing changes.
# Each round scans the whole text and a chain of k adjacent tags takes k rounds,
# so the rounds are capped: past the cap, the first tags of a longer chain stay.
_MAX_STRIP_ROUNDS = 4


def _reads_as_a_tag(match: re.Match[str]) -> bool:
    """Whether a label that a removed tag left at the end of its line is a tag, not prose.

    Only a bracket makes it one ("[Sources: 1]"): the answer's own words never
    have one, but they do have marks and lines of their own ("**Nombre de
    sources :** 3 [Source 2]", "Réponse.\nSources : 2 [Source 1]"). Those stay,
    their number uncounted.
    """
    tag = match.group(0)
    return "[" in tag or "]" in tag


def _strip_sources_tags(
    text: str,
    *,
    include_inline_markers: bool = True,
) -> tuple[str, set[int], bool]:
    """Strip source tags and return citations found."""
    cited: set[int] = set()
    saw_none = False
    exposed = False

    def take_inline_numbers(match: re.Match[str]) -> str:
        # Every number the tag holds is a citation, whatever separates them:
        # the regexes accept spaces, newlines and marks as well as commas
        # ([Sources: **1** **3**]), and a tag stripped with its numbers
        # unread would fall back to citing every source.
        cited.update(_citation_index(n) for n in re.findall(r"\d+", match.group(1)))
        return ""

    def take_numbers(match: re.Match[str]) -> str:
        if exposed and not _reads_as_a_tag(match):
            return match.group(0)
        return take_inline_numbers(match)

    def take_none(match: re.Match[str]) -> str:
        nonlocal saw_none
        if exposed and not _reads_as_a_tag(match):
            return match.group(0)
        saw_none = True
        return ""

    # Citations are read from the text each pattern is applied to, so a tag
    # exposed by an earlier substitution is both stripped and counted.
    substitutions = [(_SOURCES_NUMS_RE, take_numbers), (_SOURCES_NONE_RE, take_none), (_SOURCES_EMPTY_RE, "")]
    if include_inline_markers:
        substitutions += [
            (_INLINE_SOURCE_NUMS_RE, take_inline_numbers),
            (_UNCLOSED_SOURCE_NUMS_RE, take_inline_numbers),
            (_DANGLING_SOURCE_RE, ""),
        ]
    cleaned = text
    for _ in range(_MAX_STRIP_ROUNDS):
        stripped = cleaned
        for pattern, replacement in substitutions:
            stripped = pattern.sub(replacement, stripped)
        if stripped == cleaned:
            break
        cleaned = stripped
        exposed = True
    return cleaned, cited, saw_none


def extract_and_strip_sources_block(
    text: str,
    *,
    include_inline_markers: bool = True,
) -> tuple[str, set[int] | None]:
    """Strip source tags and return merged citations."""
    cleaned, citations, saw_none = _strip_sources_tags(text, include_inline_markers=include_inline_markers)

    if not citations and not saw_none:
        if cleaned != text:
            logger.debug("Removed incomplete source marker from LLM response")
            return cleaned.rstrip(), None
        tail = text[-150:] if len(text) > 150 else text
        logger.debug("No [Sources: ...] tag found in LLM response", tail=repr(_sanitize_log_preview(tail)))
        return text, None

    cleaned = cleaned.rstrip()
    if citations:
        logger.debug("Extracted source citations from LLM response", citations=sorted(citations))
        return cleaned, citations

    logger.debug("LLM explicitly reported no sources used")
    return cleaned, set()


def filter_sources_by_citations(sources: list, citations: set[int] | None) -> list:
    """Keep only sources whose 1-based index was cited.

    No tag at all (``citations is None``) means the model didn't report which
    sources it used, not that it used none — the answer may still be grounded
    in them, so keep everything rather than silently dropping real sources.
    """
    if citations is None:
        return sources
    if not citations:
        return []
    return [source for i, source in enumerate(sources, start=1) if i in citations]


def _min_sources_tag_buffer_size(n_sources: int) -> int:
    """Pessimistic upper bound on the length of a ``[Sources: ...]`` tag."""
    if n_sources <= 0:
        return 100
    digits_total = sum(len(str(i)) for i in range(1, n_sources + 1))
    separators = max(0, n_sources - 1) * 2
    wrapping = len("\n[Sources: ") + len("]") + 8
    return digits_total + separators + wrapping


_MIN_STREAM_LOOKAHEAD = 80

# Up to its last character that no tag or marker can contain: no character of
# the regexes above, no letter of "sources" or "none". Stripping never removes
# such a character and no lookbehind rejects it, so stripping the text up to it
# and the text after it separately gives the same result as stripping the whole.
# Outside ASCII that is any character but a space or a digit (\s and \d match
# them) and "ſ", which IGNORECASE matches as "s": without them, an answer in
# another script has no such character and streams in bursts.
_LAST_TAG_FREE_CHAR_RE = re.compile(
    r".*(?:[abdf-mpqtv-zABDF-MPQTV-Z!\"#$%&'()+\-/;<=>?@^{|}~]|(?![\s\d\u017f])[^\x00-\x7f])",
    re.DOTALL,
)


def _settled_length(tail: str, cleaned: str, include_inline_markers: bool) -> int:
    """How much of the stripped ``tail`` stays the same whatever text follows.

    That is the stripped text up to the last tag-free character. Past it, more
    text can still change the result: a blank run or a chain of tags at the end
    of the text is stripped while it ends the line and kept once the line goes on.
    """
    match = _LAST_TAG_FREE_CHAR_RE.match(tail)
    if match is None:
        return 0
    rest, _, _ = _strip_sources_tags(tail[match.end() :], include_inline_markers=include_inline_markers)
    return len(cleaned) - len(rest)


def _fold_point(
    tail: str,
    cleaned: str,
    emitted: int,
    keep: int,
    include_inline_markers: bool,
) -> tuple[int, int] | None:
    """Where the streamed ``tail`` can be cut, keeping at least ``keep`` characters.

    Returns the cut and the length of the stripped text before it, or None when
    there is no such character or the text before it is not all emitted yet.
    """
    match = _LAST_TAG_FREE_CHAR_RE.match(tail, 0, max(0, len(tail) - keep))
    if match is None:
        return None
    rest, _, _ = _strip_sources_tags(tail[match.end() :], include_inline_markers=include_inline_markers)
    folded = len(cleaned) - len(rest)
    if folded > emitted:
        return None
    return match.end(), folded


def _is_error_event(data: dict) -> bool:
    """An OpenAI-compatible error sent as a stream event: ``{"error": {...}}``,
    or vLLM's older bare ``{"object": "error", ...}``."""
    return isinstance(data.get("error"), dict) or data.get("object") == "error"


#: What of an upstream event goes into a log record: a provider can send
#: anything, at any size.
_LOGGED_EVENT_CHARS = 500

#: Failures that come from the upstream (its transport, or what it sent), as
#: opposed to a bug in this filter, which stays an ERROR whoever's endpoint it is.
UPSTREAM_STREAM_FAILURES = (OpenRAGError, httpx.RequestError)


def _malformed_event(*, caller_endpoint: bool) -> InferenceError:
    # The message is sent to the client: it does not echo the event.
    return InferenceError(
        "The LLM sent a malformed stream event",
        code="LLM_PARSING_ERROR",
        status_code=502,
        caller_shaped=caller_endpoint,
    )


def _event_shape_ok(data) -> bool:
    """Whether the fields this filter reads have the shape it reads them as:
    ``choices`` a list of objects, the first one's ``delta`` an object, its
    ``content`` and ``finish_reason`` strings (each may be absent or null,
    except ``delta``: a null one is not an object)."""
    if not isinstance(data, dict):
        return False
    choices = data.get("choices")
    if not choices:
        return choices is None or isinstance(choices, list)
    if not isinstance(choices, list) or not isinstance(choices[0], dict):
        return False
    choice = choices[0]
    delta = choice.get("delta", {})
    if not isinstance(delta, dict):
        return False
    content = delta.get("content")
    finish_reason = choice.get("finish_reason")
    return isinstance(content, str | None) and isinstance(finish_reason, str | None)


def _decode_event(line: str, *, caller_endpoint: bool) -> dict:
    """Decode an SSE ``data:`` line. One that is not JSON, or whose fields the
    filter reads have another shape, is the upstream's failure, not the filter's."""
    try:
        data = json.loads(line[len("data: ") :])
    except json.JSONDecodeError as exc:
        raise _malformed_event(caller_endpoint=caller_endpoint) from exc
    if not _event_shape_ok(data):
        raise _malformed_event(caller_endpoint=caller_endpoint)
    return data


async def stream_with_source_filtering(
    llm_stream,
    sources: list,
    model_name: str,
    buffer_size: int | None = None,
    *,
    citation_protocol_active: bool = True,
    all_sources: list | None = None,
    include_all_retrieved: bool = False,
    extra_fields: dict | None = None,
    terminal_extra_fields: dict | Callable[[], dict] | None = None,
    async_terminal_extra_fields: (Callable[[str, set[int] | None], Awaitable[dict]] | None) = None,
    caller_endpoint: bool = False,
):
    """Process an LLM SSE stream and, when active, strip source tags.

    ``sources`` is the prompt-visible (context-budget-truncated) list used to
    resolve citation indices — reported as-is via ``extra.sources`` (legacy,
    kept for existing clients: cited sources, or every presented source as a
    fallback when no tag was found) and ``extra.presented_sources`` (always
    the raw pre-filter list, so a client can render "sources consulted" when
    nothing was cited). ``extra.cited_sources`` is the strict version: only
    what the model actually cited, empty whenever no tag was found — never
    falling back to "everything" the way ``sources`` does.
    ``extra.citations_reported`` disambiguates those two empty/full states
    on the wire: ``true`` only when a ``[Sources: ...]`` tag (even an empty
    one) was actually found.

    ``all_sources`` — the complete pre-truncation retrieval set — is reported
    as ``extra.all_retrieved_sources`` only when ``include_all_retrieved`` is
    true (it defaults to ``sources`` when the caller has nothing more
    complete to offer). It's gated because a full retrieval dump on every
    response is debug/eval telemetry, not something most callers need on the
    hot path.

    The terminal flush (tail content + ``extra.sources``) runs exactly once
    after the loop on *every* termination path — a clean ``data: [DONE]``, the
    upstream closing the connection without one, or the upstream generator
    raising mid-stream (e.g. a read timeout surfaced as ``InferenceTimeoutError``).
    Otherwise a dropped upstream stream silently loses the answer's tail and all
    sources with no error surfaced to the caller. A non-clean exit is flagged
    with ``extra.truncated = true`` so the client can tell a cut-off answer from
    a clean completion; if nothing was ever streamed there is no tail to salvage,
    so a mid-stream error is re-raised to surface the real failure instead of a
    silent empty ``[DONE]``.

    ``caller_endpoint`` says the stream comes from the caller's own endpoint
    (``LLM.targets_caller_endpoint``): what it sends or how it fails is then
    logged below ERROR. A bug of the filter's own stays an ERROR.
    """
    if buffer_size is None:
        buffer_size = max(_MIN_STREAM_LOOKAHEAD, _min_sources_tag_buffer_size(len(sources)))
    include_inline_markers = citation_protocol_active and bool(sources)
    pending = ""
    # Stripping all of `pending` at every delta would be quadratic in the answer
    # length. Only `tail`, its end, is stripped: what is cut off its front (at a
    # `_fold_point`, once emitted) is counted in `folded_len`. Where there is
    # nowhere to cut, or the text before the cut is not emitted yet, `tail` is
    # stripped again only once it has grown by an eighth, which keeps the total
    # linear. Each delta still strips a tail a few lookaheads long, and the
    # lookahead grows with the number of sources, so the cost per delta does too.
    tail = ""
    folded_len = 0
    stripped_len = 0
    stuck = False
    emitted_len = 0
    chunk_template = None
    # Fallback template for the truncated-finish chunk when the stream dies
    # before any content/finish chunk (e.g. only a role-preamble arrived): any
    # chunk with a usable `choices[0]` lets us still emit the `truncated` flag.
    last_chunk = None
    last_finish_reason = None
    saw_done = False
    stream_error = None
    saw_error_event = False

    try:
        async for line in llm_stream:
            if not line.startswith("data:"):
                continue

            if line.strip() == "data: [DONE]":
                saw_done = True
                break

            data = _decode_event(line, caller_endpoint=caller_endpoint)
            data["model"] = model_name
            if not saw_error_event and not data.get("choices") and _is_error_event(data):
                # The provider failed after its 200: nothing else would log it.
                # Once per stream, and bounded.
                saw_error_event = True
                logger.log(
                    "WARNING" if caller_endpoint else "ERROR",
                    "LLM sent an error inside the stream",
                    model=model_name,
                    event=line[len("data: ") :][:_LOGGED_EVENT_CHARS],
                )

            # `choices` can be present but empty — e.g. the OpenAI/litellm final
            # usage-report chunk sent when the caller requests
            # `stream_options: {"include_usage": true}` has `"choices": []` and a
            # top-level `"usage"` field. `.get("choices", [{}])` only falls back to
            # the default when the key is *missing*, not when it's an empty list,
            # so indexing straight into it raises IndexError on that chunk.
            choices = data.get("choices") or [{}]
            choice = choices[0]
            delta = choice.get("delta", {})
            content = delta.get("content", "") or ""
            finish_reason = choice.get("finish_reason")

            # Only chunks with a real `choices[0]` can template the finish chunk;
            # skip usage-report chunks (`"choices": []`) whose deepcopy would
            # IndexError in the flush below.
            if data.get("choices"):
                last_chunk = data

            # `content` and `finish_reason` are handled independently: some
            # OpenAI-compatible providers pack the last token and the terminal
            # `finish_reason` into the *same* chunk, so gating content on
            # `elif finish_reason` would silently drop that final token.
            if finish_reason:
                last_finish_reason = finish_reason
                chunk_template = data

            if content:
                chunk_template = data
                pending += content
                tail += content

                if len(pending) <= buffer_size:
                    continue

                if citation_protocol_active:
                    if stuck and len(tail) - stripped_len < len(tail) // 8:
                        continue
                    cleaned, _, _ = _strip_sources_tags(tail, include_inline_markers=include_inline_markers)
                    stripped_len = len(tail)
                    # Emitted text cannot be taken back, so only what is settled is emitted.
                    settled = _settled_length(tail, cleaned, include_inline_markers)
                else:
                    cleaned = tail
                    settled = len(cleaned)
                safe_end = max(0, folded_len + min(settled, len(cleaned) - buffer_size))
                if safe_end > emitted_len:
                    out = {
                        **data,
                        "choices": [
                            {
                                **choice,
                                "delta": {
                                    **choice.get("delta", {}),
                                    "content": cleaned[emitted_len - folded_len : safe_end - folded_len],
                                },
                                # `choice` may carry finish_reason (a provider can pack
                                # the last token + finish_reason into one chunk). Clear
                                # it: a mid-stream chunk marked terminal makes spec
                                # clients drop the delta and ignore the tail/finish
                                # chunks. Same guard as the terminal tail chunk below.
                                "finish_reason": None,
                            }
                        ],
                        "extra": {},
                    }
                    yield f"data: {json.dumps(out)}\n\n"
                    emitted_len = safe_end
                if citation_protocol_active and len(tail) > 4 * buffer_size:
                    fold = _fold_point(
                        tail,
                        cleaned,
                        emitted_len - folded_len,
                        2 * buffer_size,
                        include_inline_markers,
                    )
                    stuck = fold is None
                    if fold is not None:
                        cut, folded = fold
                        tail = tail[cut:]
                        folded_len += folded
                        stripped_len = len(tail)
            elif not finish_reason:
                # Neither content nor finish_reason (role preamble, usage-only or
                # keep-alive chunk): pass it through untouched. A finish-only chunk
                # is intentionally *not* re-emitted here — the terminal flush emits
                # the finish chunk so it can carry `extra.sources`.
                data["extra"] = {}
                yield f"data: {json.dumps(data)}\n\n"
    except Exception as exc:
        # Upstream raised mid-stream (timeout, connection drop, worker restart):
        # capture it and fall through to the flush so the buffered tail + sources
        # are still delivered instead of unwinding past it. CancelledError and
        # GeneratorExit are BaseException, not Exception, so a downstream client
        # disconnect propagates untouched and correctly skips the flush.
        stream_error = exc
    finally:
        # Release the upstream HTTP connection promptly. Breaking on `[DONE]`
        # leaves the client's stream generator suspended inside its
        # `async with response` (an `async for` does *not* close its iterator on
        # break), so the pooled connection stays checked out until GC — which
        # exhausts the httpx pool under concurrent traffic. Closing it here runs
        # that cleanup now. Awaiting in a finally is safe (only *yielding* during
        # teardown is forbidden); the guard tolerates iterables without `aclose`.
        aclose = getattr(llm_stream, "aclose", None)
        if aclose is not None:
            await aclose()

    # The finish chunk needs *a* template; prefer the content/finish chunk, but
    # fall back to any earlier chunk so a preamble-only stream still gets flagged.
    template = chunk_template or last_chunk

    # Nothing was ever streamed to the client, so there is no partial answer to
    # salvage. Surface the real error instead of a silent, clean-looking empty
    # `[DONE]` the caller can't distinguish from success.
    if stream_error is not None and template is None:
        # The caller logs it, at the level of the exception.
        logger.debug("Upstream stream raised before any content; surfacing error", error=repr(stream_error))
        raise stream_error

    if citation_protocol_active:
        final_clean, citations = extract_and_strip_sources_block(
            pending,
            include_inline_markers=include_inline_markers,
        )
        final_clean = final_clean.rstrip()
    else:
        final_clean, citations = pending, None

    filtered = filter_sources_by_citations(sources, citations)
    extra_payload = {
        "sources": filtered,
        "presented_sources": sources,
        "cited_sources": filtered if citations is not None else [],
        "citations_reported": citations is not None,
    }
    if include_all_retrieved:
        extra_payload["all_retrieved_sources"] = all_sources if all_sources is not None else sources
    if extra_fields:
        extra_payload.update(extra_fields)
    if not saw_done:
        extra_payload["truncated"] = True
        # A provider's own 4xx comes before any content, so an exception this far
        # in means the provider or the transport failed: ERROR, unless the answer
        # was already complete (a finish_reason came) or the upstream was the
        # caller's own endpoint. An error event already logged the upstream's
        # failure; a bug in this filter is ERROR whatever came before it.
        upstream = stream_error is None or isinstance(stream_error, UPSTREAM_STREAM_FAILURES)
        theirs = caller_endpoint or getattr(stream_error, "caller_shaped", False)
        if not upstream:
            level = "ERROR"
        elif saw_error_event:
            level = "DEBUG"
        elif stream_error is None or last_finish_reason is not None or theirs:
            level = "WARNING"
        else:
            level = "ERROR"
        logger.opt(exception=stream_error).log(
            level,
            "Answer truncated: upstream stream ended without [DONE] "
            "(reason={reason}, model={model}, delivered_chars={chars}, sources={sources})",
            reason=f"{type(stream_error).__name__}: {stream_error}"
            if stream_error is not None
            else "connection closed",
            model=model_name,
            chars=len(final_clean),
            sources=len(filtered),
        )

    if template and len(final_clean) > emitted_len:
        tail_chunk = copy.deepcopy(template)
        tail_chunk["choices"][0]["delta"] = {"content": final_clean[emitted_len:]}
        # Content chunk must not carry finish_reason (template may be the
        # finish chunk); clients treat such a chunk as terminal and drop its
        # delta. The separate finish chunk below emits it with an empty delta.
        tail_chunk["choices"][0]["finish_reason"] = None
        tail_chunk["extra"] = extra_payload
        yield f"data: {json.dumps(tail_chunk)}\n\n"

    finish_extra = None
    if template or terminal_extra_fields or async_terminal_extra_fields:
        finish_extra = dict(extra_payload)
        if terminal_extra_fields:
            try:
                finalized_fields = terminal_extra_fields() if callable(terminal_extra_fields) else terminal_extra_fields
                finish_extra.update(finalized_fields)
            except Exception as error:  # noqa: BLE001 - optional telemetry must not break the answer stream
                logger.bind(error_type=type(error).__name__).warning(
                    "Terminal telemetry could not be finalized and was omitted."
                )
        if (
            async_terminal_extra_fields
            and saw_done
            and not saw_error_event
            and last_finish_reason != "length"
        ):
            try:
                finalized_fields = await async_terminal_extra_fields(final_clean, citations)
                finish_extra.update(finalized_fields)
            except Exception as error:  # noqa: BLE001
                logger.bind(error_type=type(error).__name__).warning(
                    "Terminal citation-support verification failed; its result was omitted."
                )


    if template:
        await asyncio.sleep(0.05)
        finish_chunk = copy.deepcopy(template)
        finish_chunk["choices"][0]["delta"] = {}
        finish_chunk["choices"][0]["finish_reason"] = last_finish_reason or "stop"
        finish_chunk["extra"] = finish_extra
        yield f"data: {json.dumps(finish_chunk)}\n\n"
    elif finish_extra is not None:
        finish_chunk = {
            "model": model_name,
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            "extra": finish_extra,
        }
        yield f"data: {json.dumps(finish_chunk)}\n\n"

    yield "data: [DONE]\n\n"
