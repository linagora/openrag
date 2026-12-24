"""Tests for source citation extraction and filtering utilities."""

import asyncio
import json
import time

import httpx
import pytest
from core.utils.source_filtering import (
    _min_sources_tag_buffer_size,
    _sanitize_log_preview,
    extract_and_strip_sources_block,
    filter_sources_by_citations,
    stream_with_source_filtering,
)


class TestExtractAndStripSourcesBlock:
    def test_basic_extraction(self):
        text = "Answer text\n[Sources: 1, 3]"
        clean, citations = extract_and_strip_sources_block(text)
        assert clean == "Answer text"
        assert citations == {1, 3}

    def test_single_source(self):
        text = "Answer text\n[Source: 2]"
        clean, citations = extract_and_strip_sources_block(text)
        assert clean == "Answer text"
        assert citations == {2}

    def test_many_sources(self):
        text = "Answer text\n[Sources: 1, 2, 3, 4, 5, 6, 7, 8, 9, 10]"
        clean, citations = extract_and_strip_sources_block(text)
        assert clean == "Answer text"
        assert citations == {1, 2, 3, 4, 5, 6, 7, 8, 9, 10}

    def test_no_sources_block(self):
        text = "Answer with no block"
        clean, citations = extract_and_strip_sources_block(text)
        assert clean == "Answer with no block"
        assert citations is None

    def test_sources_with_trailing_whitespace(self):
        text = "Answer text\n[Sources: 1, 3]   "
        clean, citations = extract_and_strip_sources_block(text)
        assert clean == "Answer text"
        assert citations == {1, 3}

    def test_sources_with_extra_spaces(self):
        text = "Answer text\n[Sources:  1 ,  3 , 5 ]"
        clean, citations = extract_and_strip_sources_block(text)
        assert clean == "Answer text"
        assert citations == {1, 3, 5}

    def test_multiline_answer(self):
        text = "Line 1\n\nLine 2\n\nLine 3\n[Sources: 2, 4]"
        clean, citations = extract_and_strip_sources_block(text)
        assert clean == "Line 1\n\nLine 2\n\nLine 3"
        assert citations == {2, 4}

    def test_empty_string(self):
        clean, citations = extract_and_strip_sources_block("")
        assert clean == ""
        assert citations is None

    def test_sources_mid_text_not_stripped(self):
        text = "Answer [Sources: 1, 2] and more text after"
        clean, citations = extract_and_strip_sources_block(text)
        assert clean == text
        assert citations is None

    def test_brackets_around_numbers_only(self):
        text = "Answer text\nSources: [1, 3]"
        clean, citations = extract_and_strip_sources_block(text)
        assert clean == "Answer text"
        assert citations == {1, 3}

    def test_no_brackets_at_all(self):
        text = "Answer text\nSources: 1, 3"
        clean, citations = extract_and_strip_sources_block(text)
        assert clean == "Answer text"
        assert citations == {1, 3}

    def test_singular_no_brackets(self):
        text = "Answer text\nSource: 2"
        clean, citations = extract_and_strip_sources_block(text)
        assert clean == "Answer text"
        assert citations == {2}

    def test_sources_none(self):
        text = "Answer text\n[Sources: none]"
        clean, citations = extract_and_strip_sources_block(text)
        assert clean == "Answer text"
        assert citations == set()

    def test_sources_none_no_brackets(self):
        text = "Answer text\nSources: none"
        clean, citations = extract_and_strip_sources_block(text)
        assert clean == "Answer text"
        assert citations == set()

    def test_sources_none_capitalized(self):
        text = "Answer text\n[Sources: None]"
        clean, citations = extract_and_strip_sources_block(text)
        assert clean == "Answer text"
        assert citations == set()

    @pytest.mark.parametrize(
        "tag",
        [
            "`[Sources: none]`",
            "**[Sources: none]**",
            "*[Sources: none]*.",
            "_[Sources: none]_",
            "**Sources:** none",
            "[Sources: **none**]",
            "[Sources: _none_]",
            "[Sources: `none`]",
            "**[Sources: **none**]**",
            "[**Sources:** none]",
            "[**Sources**: none]",
            "[**Sources: none**]",
            "**[**Sources:** none]**",
            "[**Sources**]: none",
            "[`Sources`: none]",
            "[_Sources:_ none]",
        ],
    )
    @pytest.mark.parametrize("separator", [" ", "\n", "\n\n"])
    def test_sources_none_wrapped_in_markdown(self, tag, separator):
        clean, citations = extract_and_strip_sources_block(f"Test test.{separator}{tag}")
        assert clean == "Test test."
        assert citations == set()

    @pytest.mark.parametrize(
        "tag",
        [
            "`[Sources: 1, 3]`",
            "**[Sources: 1, 3]**",
            "*[Sources: 1, 3]*",
            "**Sources:** 1, 3",
            "[Sources: **1, 3**]",
            "[Sources: `1, 3`]",
            "[Sources: **1**, **3**]",
            "**Sources:** **1**, _3_",
            "[**Sources:** 1, 3]",
            "[**Sources**: 1, 3]",
            "[**Sources: 1, 3**]",
            "**[**Sources:** 1, 3]**",
            "[**Sources**]: 1, 3",
            "[`Sources`: 1, 3]",
            "[**Sources:** **1**, **3**]",
        ],
    )
    def test_sources_numbers_wrapped_in_markdown(self, tag):
        clean, citations = extract_and_strip_sources_block(f"Answer text\n{tag}")
        assert clean == "Answer text"
        assert citations == {1, 3}

    @pytest.mark.parametrize("mark", ["**", "*", "_", "__", "`"])
    @pytest.mark.parametrize(("value", "expected"), [("none", set()), ("1, 3", {1, 3})])
    @pytest.mark.parametrize(
        "template",
        [
            "{m}[Sources: {v}]{m}",
            "[{m}Sources:{m} {v}]",
            "[{m}Sources{m}: {v}]",
            "[{m}Sources: {v}{m}]",
            "[Sources:{m} {v}{m}]",
            "[Sources: {m}{v}{m}]",
            "{m}[{m}Sources:{m} {v}]{m}",
            "{m}Sources:{m} {v}",
            "{m}Sources{m}: {v}",
            "{m}Sources: {v}{m}",
            "Sources: {m}{v}{m}",
            "{m}[Sources]:{m} {v}",
            "[{m}Sources{m}]: {v}",
        ],
    )
    def test_marks_at_every_boundary_of_the_tag(self, template, mark, value, expected):
        """Wherever the model puts the emphasis, the whole tag goes and the citation is read."""
        tag = template.format(m=mark, v=value)
        clean, citations = extract_and_strip_sources_block(f"Answer text.\n{tag}")
        assert clean == "Answer text."
        assert citations == expected

    def test_markdown_in_answer_body_untouched_by_tag_stripping(self):
        text = "**Important**: run `make`\n[Sources: 2]"
        clean, citations = extract_and_strip_sources_block(text)
        assert clean == "**Important**: run `make`"
        assert citations == {2}

    @pytest.mark.parametrize("tag", ["`[Sources: 1, 3]`", "`[**Sources:** 1, 3]`"])
    def test_code_span_tag_inline_in_prose_preserved(self, tag):
        text = f"Use the format {tag} at the very end of your response."
        clean, citations = extract_and_strip_sources_block(text)
        assert clean == text
        assert citations is None

    def test_sources_list_wrapped_onto_the_next_line(self):
        clean, citations = extract_and_strip_sources_block("Answer text\n[Sources: 1,\n3]")
        assert clean == "Answer text"
        assert citations == {1, 3}

    @pytest.mark.parametrize(
        "tag",
        ["[Sources: 1 3]", "[Sources: **1** **3**]", "[Sources: 1\n3]", "**Sources:** `1` `3`"],
    )
    def test_numbers_not_separated_by_commas_are_all_cited(self, tag):
        """A tag that is stripped must have its numbers read, or it would fall back to every source."""
        clean, citations = extract_and_strip_sources_block(f"Answer text\n{tag}")
        assert clean == "Answer text"
        assert citations == {1, 3}

    def test_line_after_the_tag_is_kept(self):
        clean, citations = extract_and_strip_sources_block("Answer text\nSources: 1\n2. Next item")
        assert clean == "Answer text\n2. Next item"
        assert citations == {1}

    @pytest.mark.parametrize("tag", ["[Sources: ]", "[Sources:]", "[**Sources:** ]"])
    def test_empty_tag_is_stripped_without_reporting_citations(self, tag):
        clean, citations = extract_and_strip_sources_block(f"Answer text\n{tag}")
        assert clean == "Answer text"
        assert citations is None

    @pytest.mark.parametrize("text", ["The two main Sources:\n1. Doc A\n2. Doc B", "Here are the Sources:\n\n- doc a"])
    def test_sources_label_in_prose_is_not_a_tag(self, text):
        clean, citations = extract_and_strip_sources_block(text)
        assert clean == text
        assert citations is None

    @pytest.mark.parametrize(
        "text",
        [
            pytest.param("The team has the following.\nTotal resources: 3", id="resources-en"),
            pytest.param("Voici le bilan.\nRessources : 2", id="ressources-fr"),
            pytest.param("Allocated Resources: 12", id="allocated-resources"),
            pytest.param("Open resources: 5 available.", id="open-resources-inline"),
            pytest.param("datasources: 4", id="datasources"),
            pytest.param("Set it in the config:\nmax_sources: 5", id="snake-max-sources"),
            pytest.param("Use `num_sources: 3`", id="snake-num-sources"),
        ],
    )
    def test_sources_inside_another_word_is_not_a_tag(self, text):
        """'sources' or 'source' that is part of a longer word must not be parsed as a citation tag."""
        clean, citations = extract_and_strip_sources_block(text)
        assert clean == text
        assert citations is None

    @pytest.mark.parametrize(
        "text",
        [
            pytest.param("*" * 100_000, id="marks"),
            pytest.param("*_`" * 33_000 + "x", id="mixed-marks"),
            pytest.param("[" + "*" * 100_000 + "x", id="bracket-marks"),
            pytest.param("Sources: none" + "*" * 100_000 + "x", id="none-marks"),
            pytest.param("Sources: 1" + " " * 100_000 + "x", id="no-break-spaces"),
            pytest.param("Sources: 1" + "*" * 100_000 + "x", id="number-marks"),
            pytest.param("Sources:" + "\n" * 100_000 + "x", id="label-newlines"),
            pytest.param("[Sources: " + "**1**, " * 20_000 + "x", id="emphasized-numbers"),
            pytest.param(" " * 100_000 + "x", id="spaces"),
            pytest.param("\t" * 100_000 + "x", id="tabs"),
            pytest.param(" \t" * 50_000 + "[Source 1x", id="blanks-before-marker"),
            pytest.param("[Sources: 1]" * 4_000, id="chained-tags"),
        ],
    )
    def test_long_runs_of_marks_are_linear(self, text):
        """Neighbouring runs that share characters made a failed search quadratic: seconds at this size."""
        start = time.perf_counter()
        extract_and_strip_sources_block(text)
        assert time.perf_counter() - start < 1.0

    @pytest.mark.parametrize(
        ("text", "expected_clean", "expected_citations"),
        [
            ("Paris is in France. [Sources: 1, 3][Source 1]", "Paris is in France.", {1, 3}),
            ("`[Sources: none]`[Sources: 1, 3]`[Sources: none]`", "", {1, 3}),
            ("[Sources: 1, 3]`[Sources: none]``", "", {1, 3}),
            ("[Sources: 1, 3][Source 1][Source 1][Source 1]", "", {1, 3}),
            # A no-break space ends the line like any other: the final rstrip()
            # used to expose this tag, left in the answer.
            ("Paris. [Sources: 1]\u00a0[Sources: ][Source 2", "Paris.", {1, 2}),
        ],
    )
    def test_tag_exposed_by_stripping_another_is_stripped(self, text, expected_clean, expected_citations):
        """Removing a marker or [Sources: none] puts the tag before it at the end of its line."""
        clean, citations = extract_and_strip_sources_block(text)
        assert (clean, citations) == (expected_clean, expected_citations)
        assert extract_and_strip_sources_block(clean)[0] == clean

    @pytest.mark.parametrize(
        ("text", "expected_citations"),
        [
            # Stripping the last tag leaves `[Source 1` at the end, which is
            # stripped too: its number used to be dropped unread ({2}).
            ("Answer [Source 1[Source 2]", {1, 2}),
            # Same, after an empty tag: the answer used to report no citation
            # at all (None), so every source was kept.
            ("Answer [Source 1[Sources: ]", {1}),
        ],
    )
    def test_a_tag_exposed_by_stripping_counts_its_citations(self, text, expected_citations):
        assert extract_and_strip_sources_block(text) == ("Answer", expected_citations)

    @pytest.mark.parametrize(
        ("text", "expected_clean", "expected_citations"),
        [
            ("Nombre de sources : 3 [Source 2]", "Nombre de sources : 3", {2}),
            (
                "The study draws on two open sources: 4 [Source 1]\n\n[Sources: 1]",
                "The study draws on two open sources: 4",
                {1},
            ),
            ("Selon nos sources : 2 [Source 1].\n\nSuite.", "Selon nos sources : 2.\n\nSuite.", {1}),
            ("Il n'y a sources : none [Source 1]", "Il n'y a sources : none", {1}),
            ("Answer. Sources: 1, 2 [Source 3]", "Answer. Sources: 1, 2", {3}),
            # Marks and lines of their own are no proof of a tag: answers have them too.
            ("**Nombre de sources :** 3 [Source 1]\n\n[Sources: 1]", "**Nombre de sources :** 3", {1}),
            ("The dataset has `sources`: 5 [Source 2]\n\n[Sources: 2]", "The dataset has `sources`: 5", {2}),
            ("Total _sources_: 12 [Source 1]", "Total _sources_: 12", {1}),
            ("Réponse courte.\nSources : 2 [Source 1]", "Réponse courte.\nSources : 2", {1}),
            ("Sources : 3. [Source 1]", "Sources : 3.", {1}),
            ("sources: 4. [Source 2]\nParis.\n\n[Sources: 2]", "sources: 4.\nParis.", {2}),
            ("Answer.\n\n**Sources:** 1, 2 [Source 3]", "Answer.\n\n**Sources:** 1, 2", {3}),
            ("Answer.\nSources: none [Source 1]", "Answer.\nSources: none", {1}),
        ],
    )
    def test_prose_a_removed_marker_leaves_at_the_line_end_is_kept(self, text, expected_clean, expected_citations):
        """Without a bracket, "sources: 3" is the answer's words, not a tag."""
        assert extract_and_strip_sources_block(text) == (expected_clean, expected_citations)

    @pytest.mark.parametrize(
        ("text", "expected_clean", "expected_citations"),
        [
            ("Answer. [Sources: 1, 3] [Source 1]", "Answer.", {1, 3}),
            ("Answer.\n**[Sources: 1, 3]** [Source 1]", "Answer.", {1, 3}),
            ("Answer.\n[Sources: none] [Source 1]", "Answer.", {1}),
        ],
    )
    def test_a_bracketed_tag_a_marker_exposes_is_a_tag(self, text, expected_clean, expected_citations):
        assert extract_and_strip_sources_block(text) == (expected_clean, expected_citations)

    def test_label_already_ending_its_line_is_still_read_as_a_tag(self):
        """Only a label a removed marker exposes needs more proof; models do write this one."""
        assert extract_and_strip_sources_block("Answer. Sources: 1, 3") == ("Answer.", {1, 3})

    def test_chain_longer_than_the_round_cap_keeps_its_first_tags(self):
        """Each round strips the last tag of a chain; the cap bounds the work, not the result's tidiness."""
        clean, citations = extract_and_strip_sources_block("Answer [Sources: 1]" + "[Sources: 2]" * 10)
        assert clean == "Answer [Sources: 1]" + "[Sources: 2]" * 6
        assert citations == {2}

    @pytest.mark.parametrize(
        ("tag", "expected"),
        [
            pytest.param("[Sources: " + "1" * 5_000 + "]", [], id="only-overlong"),
            pytest.param("[Sources: 2, " + "9" * 5_000 + "]", [{"file": "b.pdf"}], id="overlong-beside-valid"),
            pytest.param("[Sources: " + "0" * 5_000 + "3]", [{"file": "c.pdf"}], id="leading-zeros"),
            # \d and int() take any Unicode digit, so its zeros lead the number too.
            pytest.param("[Sources: " + "٠" * 10 + "٣]", [{"file": "c.pdf"}], id="arabic-indic-zeros"),
            pytest.param("[Sources: " + "０" * 5_000 + "３]", [{"file": "c.pdf"}], id="fullwidth-zeros"),
        ],
    )
    def test_number_too_long_to_be_an_index_cites_no_source(self, tag, expected):
        """int() refuses over 4,300 digits: such a number used to fail the request."""
        clean, citations = extract_and_strip_sources_block("Answer\n" + tag)
        assert clean == "Answer"
        assert citations is not None
        assert (
            filter_sources_by_citations([{"file": "a.pdf"}, {"file": "b.pdf"}, {"file": "c.pdf"}], citations)
            == expected
        )

    @pytest.mark.parametrize(
        ("number", "index"),
        [
            pytest.param("9" * 9, 999_999_999, id="nine-digits-is-an-index"),
            pytest.param("1" + "0" * 9, 0, id="ten-digits-is-not"),
            pytest.param("0" * 20 + "9" * 9, 999_999_999, id="leading-zeros-do-not-count"),
            pytest.param("000", 0, id="only-zeros"),
            pytest.param("１２", 12, id="fullwidth"),
        ],
    )
    def test_a_citation_keeps_up_to_nine_significant_digits(self, number, index):
        _, citations = extract_and_strip_sources_block(f"Answer\n[Sources: {number}]")
        assert citations == {index}

    def test_sources_numbers_case_insensitive(self):
        text = "Answer text\n[sources: 1, 3]"
        clean, citations = extract_and_strip_sources_block(text)
        assert clean == "Answer text"
        assert citations == {1, 3}

    def test_log_preview_redacts_email_addresses(self):
        preview = _sanitize_log_preview("Contact alice@example.com for details")
        assert "alice@example.com" not in preview
        assert "***@***" in preview

    def test_multiple_line_terminal_tags_stripped(self):
        """Bullet-leak case: LLM emits [Sources: X] per bullet item instead of once at end."""
        text = "- Claim one about the codebase.\n[Sources: 1]\n- Claim two about APEX.\n[Sources: 1, 5]\n"
        clean, citations = extract_and_strip_sources_block(text)
        assert "[Sources:" not in clean
        assert citations == {1, 5}

    def test_tag_at_end_of_sentence_followed_by_more_lines(self):
        """Tag terminating a sentence (not the response) is stripped; following content preserved."""
        text = "The project uses Ray. [Sources: 2, 3]\nAnother paragraph here."
        clean, citations = extract_and_strip_sources_block(text)
        assert clean == "The project uses Ray.\nAnother paragraph here."
        assert citations == {2, 3}

    def test_tag_inline_in_prose_preserved(self):
        """Meta-discussion: the tag appears inside a sentence and must NOT be stripped."""
        text = "Use the format [Sources: 1, 3] at the very end of your response."
        clean, citations = extract_and_strip_sources_block(text)
        assert clean == text
        assert citations is None

    def test_context_source_markers_are_recovered_and_stripped(self):
        text = "The footprint fell by 28% [Source 7].\nThe partners include Flexis [Source 8][Source 9]."
        clean, citations = extract_and_strip_sources_block(text)
        assert clean == "The footprint fell by 28%.\nThe partners include Flexis."
        assert citations == {7, 8, 9}

    def test_unclosed_numbered_source_marker_is_recovered(self):
        text = "The target is 2040 [Source 2"
        clean, citations = extract_and_strip_sources_block(text)
        assert clean == "The target is 2040"
        assert citations == {2}

    def test_dangling_source_marker_is_removed_without_a_citation(self):
        text = "Logistics emissions fell by 30% [Source"
        clean, citations = extract_and_strip_sources_block(text)
        assert clean == "Logistics emissions fell by 30%"
        assert citations is None


class TestFilterSourcesByCitations:
    def test_basic_filtering(self):
        sources = ["a", "b", "c", "d", "e"]
        result = filter_sources_by_citations(sources, {1, 3, 5})
        assert result == ["a", "c", "e"]

    def test_none_citations_returns_all_sources(self):
        """No tag at all means the model didn't report citations, not that it used none."""
        sources = ["a", "b", "c"]
        result = filter_sources_by_citations(sources, None)
        assert result == ["a", "b", "c"]

    def test_empty_citations_returns_empty(self):
        sources = ["a", "b", "c"]
        result = filter_sources_by_citations(sources, set())
        assert result == []

    def test_out_of_range_citations_returns_empty(self):
        sources = ["a", "b", "c"]
        result = filter_sources_by_citations(sources, {99})
        assert result == []

    def test_partial_out_of_range(self):
        sources = ["a", "b", "c"]
        result = filter_sources_by_citations(sources, {1, 99})
        assert result == ["a"]

    def test_single_citation(self):
        sources = ["a", "b", "c"]
        result = filter_sources_by_citations(sources, {2})
        assert result == ["b"]

    def test_empty_sources(self):
        result = filter_sources_by_citations([], {1, 2})
        assert result == []

    def test_all_cited(self):
        sources = ["a", "b", "c"]
        result = filter_sources_by_citations(sources, {1, 2, 3})
        assert result == ["a", "b", "c"]

    def test_preserves_order(self):
        sources = ["a", "b", "c", "d"]
        result = filter_sources_by_citations(sources, {4, 2})
        assert result == ["b", "d"]

    def test_with_dict_sources(self):
        sources = [{"file": "a.pdf"}, {"file": "b.pdf"}, {"file": "c.pdf"}]
        result = filter_sources_by_citations(sources, {1, 3})
        assert result == [{"file": "a.pdf"}, {"file": "c.pdf"}]


# --- helpers for streaming tests ---


def _make_chunk(content: str, chunk_id: str = "chatcmpl-1") -> str:
    """Build an SSE line with a content delta."""
    return "data: " + json.dumps({"id": chunk_id, "choices": [{"delta": {"content": content}, "finish_reason": None}]})


def _make_finish(chunk_id: str = "chatcmpl-1", finish_reason: str = "stop") -> str:
    """Build an SSE line with a configurable finish reason."""
    return "data: " + json.dumps({
        "id": chunk_id,
        "choices": [{"delta": {}, "finish_reason": finish_reason}],
    })


def _make_content_finish(content: str, chunk_id: str = "chatcmpl-1") -> str:
    """Build a terminal SSE line carrying both a content delta and finish_reason.

    Some OpenAI-compatible providers pack the last token and the stop reason into
    the same final chunk.
    """
    return "data: " + json.dumps(
        {"id": chunk_id, "choices": [{"delta": {"content": content}, "finish_reason": "stop"}]}
    )


DONE_LINE = "data: [DONE]"


def _make_preamble(chunk_id: str = "chatcmpl-1") -> str:
    """Build an SSE line carrying only a role delta (no content, no finish_reason)."""
    return "data: " + json.dumps({"id": chunk_id, "choices": [{"delta": {"role": "assistant"}, "finish_reason": None}]})


async def _fake_stream(lines: list[str]):
    for line in lines:
        yield line


async def _stream_then_raise(lines: list[str], exc: Exception):
    """Yield the given lines, then raise — mimics an upstream that drops mid-stream."""
    for line in lines:
        yield line
    raise exc


async def _collect(async_gen) -> list[str]:
    return [line async for line in async_gen]


def _parse_finish_sources(sse_lines: list[str]) -> list:
    """Extract the sources list from the finish chunk (second-to-last line before [DONE])."""
    for line in reversed(sse_lines):
        if line.startswith("data: ") and line.strip() != "data: [DONE]":
            data = json.loads(line[len("data: ") :])
            extra = data.get("extra")
            if extra:
                return extra.get("sources", [])
    return []


def _collect_content(sse_lines: list[str]) -> str:
    """Concatenate all content deltas from SSE lines."""
    parts = []
    for line in sse_lines:
        if not line.startswith("data: ") or line.strip() == "data: [DONE]":
            continue
        data = json.loads(line[len("data: ") :])
        content = data.get("choices", [{}])[0].get("delta", {}).get("content", "")
        if content:
            parts.append(content)
    return "".join(parts)


class TestStreamWithSourceFiltering:
    SOURCES = [{"file": "a.pdf"}, {"file": "b.pdf"}, {"file": "c.pdf"}]

    @pytest.mark.asyncio
    async def test_case1_llm_cites_specific_sources(self):
        """Case 1: LLM cites [Sources: 1, 3] → only cited sources returned."""
        lines = [
            _make_chunk("Here is the answer."),
            _make_chunk("\n[Sources: 1, 3]"),
            _make_finish(),
            DONE_LINE,
        ]
        result = await _collect(stream_with_source_filtering(_fake_stream(lines), self.SOURCES, "test-model"))
        assert _collect_content(result) == "Here is the answer."
        assert _parse_finish_sources(result) == [{"file": "a.pdf"}, {"file": "c.pdf"}]

    @pytest.mark.asyncio
    async def test_all_retrieved_sources_omitted_unless_opted_in(self):
        """all_retrieved_sources is debug/eval telemetry — absent by default,
        only included when the caller passes include_all_retrieved=True."""
        lines = [
            _make_chunk("Here is the answer."),
            _make_chunk("\n[Sources: 1, 3]"),
            _make_finish(),
            DONE_LINE,
        ]
        result = await _collect(stream_with_source_filtering(_fake_stream(lines), self.SOURCES, "test-model"))
        assert "all_retrieved_sources" not in _parse_finish_extra(result)

    @pytest.mark.asyncio
    async def test_all_retrieved_sources_includes_uncited_ones_when_opted_in(self):
        """`all_retrieved_sources` always carries every candidate, unfiltered by citation."""
        lines = [
            _make_chunk("Here is the answer."),
            _make_chunk("\n[Sources: 1, 3]"),
            _make_finish(),
            DONE_LINE,
        ]
        result = await _collect(
            stream_with_source_filtering(_fake_stream(lines), self.SOURCES, "test-model", include_all_retrieved=True)
        )
        assert _parse_finish_extra(result)["all_retrieved_sources"] == self.SOURCES

    @pytest.mark.asyncio
    async def test_citations_reported_true_when_model_cites_every_source(self):
        """Citing every source and reporting no tag both leave `sources` equal
        to the full list — `citations_reported` is the only way to tell them
        apart (#847 review)."""
        lines = [
            _make_chunk("Here is the answer."),
            _make_chunk("\n[Sources: 1, 2, 3]"),
            _make_finish(),
            DONE_LINE,
        ]
        result = await _collect(stream_with_source_filtering(_fake_stream(lines), self.SOURCES, "test-model"))
        extra = _parse_finish_extra(result)
        assert extra["sources"] == self.SOURCES
        assert extra["citations_reported"] is True

    @pytest.mark.asyncio
    async def test_content_and_finish_reason_in_same_chunk_keeps_last_token(self):
        """A provider that packs the final token and finish_reason into one chunk
        must not lose that token (regression: `Hello ` + final `world` → `Hello`)."""
        lines = [
            _make_chunk("Hello "),
            _make_content_finish("world"),
            DONE_LINE,
        ]
        result = await _collect(stream_with_source_filtering(_fake_stream(lines), self.SOURCES, "test-model"))
        assert _collect_content(result) == "Hello world"

    @pytest.mark.asyncio
    async def test_intermediate_content_chunk_never_marked_terminal(self):
        """When the buffer has overflowed and the last token arrives packed with
        finish_reason in one chunk, the mid-stream chunk emitted for it must NOT
        carry finish_reason — else a spec client treats it as terminal, drops the
        delta, and ignores the tail/finish chunks (truncating a long answer)."""
        lines = [
            _make_chunk("A" * 100),  # overflow the buffer (>80) so the next chunk emits mid-stream
            _make_content_finish("B" * 100),  # last token + finish_reason in the same chunk
            DONE_LINE,
        ]
        result = await _collect(stream_with_source_filtering(_fake_stream(lines), self.SOURCES, "test-model"))
        # The whole answer is still delivered.
        assert _collect_content(result) == "A" * 100 + "B" * 100
        # No content-bearing chunk may be marked terminal — only the empty finish chunk.
        for line in result:
            if not line.startswith("data: ") or line.strip() == "data: [DONE]":
                continue
            data = json.loads(line[len("data: ") :])
            choice = data.get("choices", [{}])[0]
            if choice.get("delta", {}).get("content"):
                assert choice.get("finish_reason") is None, f"content chunk marked terminal: {line}"

    @pytest.mark.asyncio
    async def test_upstream_iterator_closed_after_done(self):
        """Breaking on [DONE] must close the upstream generator so the client's
        pooled HTTP connection is released now, not left suspended until GC (an
        `async for` does not close its iterator on break)."""
        closed = {"value": False}

        async def _tracking_stream():
            try:
                yield _make_chunk("Answer.")
                yield _make_finish()
                yield DONE_LINE
                yield _make_chunk("after-done-never-consumed")
            finally:
                closed["value"] = True

        # Hold a reference so a passing assertion can only mean an explicit
        # aclose() ran — not that GC happened to reclaim the generator.
        stream = _tracking_stream()
        result = await _collect(stream_with_source_filtering(stream, self.SOURCES, "test-model"))
        assert result[-1].strip() == "data: [DONE]"
        assert closed["value"] is True, "upstream generator was not closed after [DONE]"

    @pytest.mark.asyncio
    async def test_content_tail_chunk_has_null_finish_reason(self):
        """The content-bearing tail chunk must not carry finish_reason — the
        upstream finish chunk becomes the template, and a spec-compliant client
        treats a finish_reason!=null chunk as terminal and drops its delta."""
        lines = [
            _make_chunk("Here is the answer."),
            _make_chunk("\n[Sources: 1, 3]"),
            _make_finish(),
            DONE_LINE,
        ]
        result = await _collect(stream_with_source_filtering(_fake_stream(lines), self.SOURCES, "test-model"))
        tail = None
        for line in result:
            if not line.startswith("data: ") or line.strip() == "data: [DONE]":
                continue
            data = json.loads(line[len("data: ") :])
            choice = data.get("choices", [{}])[0]
            if choice.get("delta", {}).get("content") and data.get("extra"):
                tail = choice
        assert tail is not None, "no content-bearing tail chunk with sources was emitted"
        assert tail["finish_reason"] is None

    @pytest.mark.asyncio
    async def test_case2_llm_says_sources_none(self):
        """Case 2: LLM says [Sources: none] → no sources returned."""
        lines = [
            _make_chunk("I cannot find this in the documents."),
            _make_chunk("\n[Sources: none]"),
            _make_finish(),
            DONE_LINE,
        ]
        result = await _collect(stream_with_source_filtering(_fake_stream(lines), self.SOURCES, "test-model"))
        assert _collect_content(result) == "I cannot find this in the documents."
        assert _parse_finish_sources(result) == []
        # Explicit "[Sources: none]" is a reported (empty) citation set, not a
        # missing tag — distinguishable from case 3 below via citations_reported.
        assert _parse_finish_extra(result)["citations_reported"] is True

    @pytest.mark.asyncio
    async def test_backticked_sources_none_split_across_chunks_is_stripped(self):
        lines = [
            _make_chunk("Test test. `"),
            _make_chunk("[Sources"),
            _make_chunk(": none]"),
            _make_chunk("`"),
            _make_finish(),
            DONE_LINE,
        ]
        result = await _collect(stream_with_source_filtering(_fake_stream(lines), self.SOURCES, "test-model"))
        assert _collect_content(result) == "Test test."
        assert _parse_finish_sources(result) == []
        assert _parse_finish_extra(result)["citations_reported"] is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("tag_chunks", "expected_sources"),
        [
            (["\n[Sources: **", "none**]"], []),
            (["\n[Sources: **1", ", 3**]"], [{"file": "a.pdf"}, {"file": "c.pdf"}]),
            (["\n[Sources: **1**", ", **3**]"], [{"file": "a.pdf"}, {"file": "c.pdf"}]),
            (["\n[*", "*Sources:*", "* none]"], []),
            (["\n[**Sou", "rces:** 1", ", 3]"], [{"file": "a.pdf"}, {"file": "c.pdf"}]),
        ],
    )
    async def test_emphasized_value_inside_tag_split_across_chunks_is_stripped(self, tag_chunks, expected_sources):
        lines = [
            _make_chunk("Here is the answer."),
            *(_make_chunk(part) for part in tag_chunks),
            _make_finish(),
            DONE_LINE,
        ]
        result = await _collect(stream_with_source_filtering(_fake_stream(lines), self.SOURCES, "test-model"))
        assert _collect_content(result) == "Here is the answer."
        extra = _parse_finish_extra(result)
        assert extra["sources"] == expected_sources
        assert extra["cited_sources"] == expected_sources
        assert extra["citations_reported"] is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("tag", "expected_sources"),
        [
            ("[**Sources:** none]", []),
            ("[**Sources:** 1, 3]", [{"file": "a.pdf"}, {"file": "c.pdf"}]),
            ("**[**Sources:** **1**, **3**]**", [{"file": "a.pdf"}, {"file": "c.pdf"}]),
            ("[`Sources`: none]", []),
            ("[_Sources_]: 1, 3", [{"file": "a.pdf"}, {"file": "c.pdf"}]),
            ("[Sources: **1** **3**]", [{"file": "a.pdf"}, {"file": "c.pdf"}]),
        ],
    )
    async def test_emphasized_tag_streamed_one_character_per_chunk_is_stripped(self, tag, expected_sources):
        """The worst split: no prefix of the tag may reach the client."""
        answer = "Here is the answer, with **bold** and `code`."
        lines = [*(_make_chunk(char) for char in f"{answer}\n{tag}"), _make_finish(), DONE_LINE]
        result = await _collect(stream_with_source_filtering(_fake_stream(lines), self.SOURCES, "test-model"))
        assert _collect_content(result) == answer
        extra = _parse_finish_extra(result)
        assert extra["sources"] == expected_sources
        assert extra["cited_sources"] == expected_sources
        assert extra["citations_reported"] is True

    @pytest.mark.asyncio
    async def test_fully_emphasized_tag_citing_many_sources_does_not_leak(self):
        """A tag longer than the lookahead buffer is still held back while it streams."""
        sources = [{"file": f"{i}.pdf"} for i in range(1, 61)]
        tag = "**[**Sources:** " + ", ".join(f"**{i}**" for i in range(1, 61)) + "]**"
        lines = [_make_chunk("Answer."), *(_make_chunk(char) for char in f"\n{tag}"), _make_finish(), DONE_LINE]
        result = await _collect(stream_with_source_filtering(_fake_stream(lines), sources, "test-model"))
        assert _collect_content(result) == "Answer."
        assert _parse_finish_extra(result)["cited_sources"] == sources

    @pytest.mark.asyncio
    async def test_case3_llm_no_tag_returns_all_sources(self):
        """Case 3: LLM omits tag entirely → treated as unreported, not uncited; all sources kept."""
        lines = [
            _make_chunk("Answer without any sources tag."),
            _make_finish(),
            DONE_LINE,
        ]
        result = await _collect(stream_with_source_filtering(_fake_stream(lines), self.SOURCES, "test-model"))
        assert _collect_content(result) == "Answer without any sources tag."
        assert _parse_finish_sources(result) == self.SOURCES
        # No tag at all → citations_reported is False even though `sources`
        # ends up covering everything, same as an explicit "cite all" case.
        assert _parse_finish_extra(result)["citations_reported"] is False

    @pytest.mark.asyncio
    async def test_structured_output_preserves_source_like_json_values(self):
        structured = '{"answer":"Use [Source 1]","literal_format":"[Sources: 1]"}'
        lines = [
            _make_chunk(structured),
            _make_finish(),
            DONE_LINE,
        ]
        result = await _collect(
            stream_with_source_filtering(
                _fake_stream(lines),
                self.SOURCES,
                "test-model",
                citation_protocol_active=False,
            )
        )
        assert _collect_content(result) == structured
        assert _parse_finish_sources(result) == self.SOURCES
        # citation_protocol_active=False → citations always None → not reported.
        assert _parse_finish_extra(result)["citations_reported"] is False

    @pytest.mark.asyncio
    async def test_direct_output_preserves_terminal_source_marker(self):
        answer = "The requested literal notation is:\n[Sources: 1]"
        lines = [
            _make_chunk(answer),
            _make_finish(),
            DONE_LINE,
        ]
        result = await _collect(
            stream_with_source_filtering(
                _fake_stream(lines),
                [],
                "test-model",
                citation_protocol_active=False,
            )
        )
        assert _collect_content(result) == answer
        assert _parse_finish_sources(result) == []

    @pytest.mark.asyncio
    async def test_multiple_inline_tags_stripped_from_stream(self):
        """Bullet-leak: LLM emits [Sources: X] per bullet. All inline tags must be stripped."""
        lines = [
            _make_chunk("- Claim one about Claude Code.\n"),
            _make_chunk("[Sources: 1]\n"),
            _make_chunk("- Claim two about APEX.\n"),
            _make_chunk("[Sources: 1, 3]\n"),
            _make_finish(),
            DONE_LINE,
        ]
        result = await _collect(stream_with_source_filtering(_fake_stream(lines), self.SOURCES, "test-model"))
        content = _collect_content(result)
        assert "[Sources:" not in content
        assert "Claim one about Claude Code." in content
        assert "Claim two about APEX." in content
        assert _parse_finish_sources(result) == [{"file": "a.pdf"}, {"file": "c.pdf"}]

    @pytest.mark.asyncio
    async def test_context_source_markers_are_stripped_and_rendered_as_sources(self):
        lines = [
            _make_chunk("First claim [Sour"),
            _make_chunk("ce 1]. Second claim [Source 2][Source 3]."),
            _make_finish(),
            DONE_LINE,
        ]
        result = await _collect(stream_with_source_filtering(_fake_stream(lines), self.SOURCES, "test-model"))
        assert _collect_content(result) == "First claim. Second claim."
        assert _parse_finish_sources(result) == self.SOURCES

    @pytest.mark.asyncio
    async def test_literal_source_marker_is_preserved_without_sources(self):
        lines = [
            _make_chunk("The literal notation [Sour"),
            _make_chunk("ce 1] identifies the first source."),
            _make_finish(),
            DONE_LINE,
        ]
        result = await _collect(stream_with_source_filtering(_fake_stream(lines), [], "test-model"))
        assert _collect_content(result) == "The literal notation [Source 1] identifies the first source."
        assert _parse_finish_sources(result) == []

    @pytest.mark.asyncio
    async def test_inline_prose_tag_preserved_in_stream(self):
        """Meta-discussion: a [Sources: 1, 3] inside a sentence must NOT be stripped."""
        lines = [
            _make_chunk("Use the format [Sources: 1, 3]"),
            _make_chunk(" at the very end of your response."),
            _make_finish(),
            DONE_LINE,
        ]
        result = await _collect(stream_with_source_filtering(_fake_stream(lines), self.SOURCES, "test-model"))
        content = _collect_content(result)
        assert content == "Use the format [Sources: 1, 3] at the very end of your response."
        # No line-terminal tag means the model didn't report citations — kept, not dropped.
        assert _parse_finish_sources(result) == self.SOURCES

    @pytest.mark.asyncio
    async def test_mid_response_tag_stripped_plus_trailing_tag(self):
        """Tag at end of a line mid-response + the final terminal tag both stripped."""
        lines = [
            _make_chunk("Paragraph one ending in a tag. [Sources: 2]\n"),
            _make_chunk("Paragraph two ends the response.\n"),
            _make_chunk("[Sources: 2, 3]"),
            _make_finish(),
            DONE_LINE,
        ]
        result = await _collect(stream_with_source_filtering(_fake_stream(lines), self.SOURCES, "test-model"))
        content = _collect_content(result)
        assert "[Sources:" not in content
        assert "Paragraph one ending in a tag." in content
        assert "Paragraph two ends the response." in content
        assert _parse_finish_sources(result) == [{"file": "b.pdf"}, {"file": "c.pdf"}]


# ---------------------------------------------------------------------------
# Regression for #390 — buffer size scales with number of sources so the
# [Sources: 1, 2, ..., N] tag isn't evicted from the buffer before it can match.
# ---------------------------------------------------------------------------


def test_min_sources_tag_buffer_size_fits_many_sources():
    for n in (1, 10, 60, 100):
        tag = "\n[Sources: " + ", ".join(str(i) for i in range(1, n + 1)) + "]"
        assert _min_sources_tag_buffer_size(n) >= len(tag), n
    assert _min_sources_tag_buffer_size(0) >= 1


class TestStreamClosedWithoutDone:
    """Regression for #715 — upstream closing without `data: [DONE]` must not
    silently drop the answer tail or `extra.sources`."""

    SOURCES = [{"file": "a.pdf"}, {"file": "b.pdf"}, {"file": "c.pdf"}]

    @pytest.mark.asyncio
    async def test_tail_and_sources_still_flushed_without_done(self):
        lines = [
            _make_chunk("Here is the answer."),
            _make_chunk("\n[Sources: 1, 3]"),
            _make_finish(),
            # No DONE_LINE: upstream connection drops here.
        ]
        result = await _collect(stream_with_source_filtering(_fake_stream(lines), self.SOURCES, "test-model"))
        assert _collect_content(result) == "Here is the answer."
        assert _parse_finish_sources(result) == [{"file": "a.pdf"}, {"file": "c.pdf"}]
        # A [DONE] marker is still emitted downstream so clients don't hang.
        assert result[-1].strip() == "data: [DONE]"

    @pytest.mark.asyncio
    async def test_finish_chunk_flagged_truncated_without_done(self):
        lines = [
            _make_chunk("Partial answer only."),
            _make_finish(),
        ]
        result = await _collect(stream_with_source_filtering(_fake_stream(lines), self.SOURCES, "test-model"))
        finish_extra = None
        for line in reversed(result):
            if line.startswith("data: ") and line.strip() != "data: [DONE]":
                data = json.loads(line[len("data: ") :])
                extra = data.get("extra")
                if extra:
                    finish_extra = extra
                    break
        assert finish_extra is not None
        assert finish_extra.get("truncated") is True

    @pytest.mark.asyncio
    async def test_clean_done_stream_has_no_truncated_flag(self):
        lines = [
            _make_chunk("Here is the answer."),
            _make_finish(),
            DONE_LINE,
        ]
        result = await _collect(stream_with_source_filtering(_fake_stream(lines), self.SOURCES, "test-model"))
        assert "truncated" not in _parse_finish_extra(result)

    @pytest.mark.asyncio
    async def test_async_terminal_fields_run_after_done(self):
        calls = []

        async def terminal_fields(answer, citations):
            calls.append((answer, citations))
            return {"citation_support": [{"sentence": "Here is the answer.", "status": "supported"}]}

        lines = [
            _make_chunk("Here is the answer."),
            _make_chunk("\n[Sources: 1, 3]"),
            _make_finish(),
            DONE_LINE,
        ]
        result = await _collect(stream_with_source_filtering(_fake_stream(lines), self.SOURCES, "test-model", async_terminal_extra_fields=terminal_fields,))
        assert calls == [("Here is the answer.", {1, 3})]
        extra = _parse_finish_extra(result)
        assert extra["citation_support"] == [{"sentence": "Here is the answer.", "status": "supported"}]

    @pytest.mark.asyncio
    async def test_async_terminal_fields_skipped_after_upstream_error_event(self):
        calls = []

        async def terminal_fields(answer, citations):
            calls.append((answer, citations))
            return {"citation_support": []}

        error_event = {
            "error": {
                "message": "engine died",
                "type": "BadRequestError",
                "code": 400,
            }
        }

        lines = [
            _make_chunk("Partial answer."),
            _make_chunk("\n[Sources: 1]"),
            "data: " + json.dumps(error_event),
            DONE_LINE,
        ]

        result = await _collect(
            stream_with_source_filtering(
                _fake_stream(lines),
                self.SOURCES,
                "test-model",
                async_terminal_extra_fields=terminal_fields,
            )
        )

        # Verification must not run after an upstream error.
        assert calls == []

        extra = _parse_finish_extra(result)
        assert "citation_support" not in extra

        # The stream must still terminate normally.
        assert result[-1].strip() == "data: [DONE]"

    @pytest.mark.asyncio
    async def test_async_terminal_fields_skipped_without_done(self):
        calls = []

        async def terminal_fields(answer, citations):
            calls.append((answer, citations))
            return {"citation_support": []}

        lines = [
            _make_chunk("Partial answer."),
            _make_finish(),
            # No DONE_LINE: the stream is truncated.
        ]
        result = await _collect(stream_with_source_filtering(_fake_stream(lines), self.SOURCES, "test-model", async_terminal_extra_fields=terminal_fields,))
        assert calls == []
        extra = _parse_finish_extra(result)
        assert extra["truncated"] is True
        assert "citation_support" not in extra

    @pytest.mark.asyncio
    async def test_async_terminal_fields_skipped_when_finish_reason_is_length(self):
        calls = []

        async def terminal_fields(answer, citations):
            calls.append((answer, citations))
            return {"citation_support": []}

        lines = [
            _make_chunk("Partial answer."),
            _make_finish(finish_reason="length"),
            DONE_LINE,
        ]

        result = await _collect(
            stream_with_source_filtering(
                _fake_stream(lines),
                self.SOURCES,
                "test-model",
                async_terminal_extra_fields=terminal_fields,
            )
        )

        assert calls == []
        assert "citation_support" not in _parse_finish_extra(result)

    @pytest.mark.asyncio
    async def test_preamble_only_close_still_flags_truncated(self):
        # Upstream drops right after the role-preamble chunk, before any content
        # or finish chunk arrives. There is no `chunk_template`, but the preamble
        # must still let us surface `truncated` so the client can tell the stream
        # was cut off rather than a clean empty completion.
        lines = [_make_preamble()]
        result = await _collect(stream_with_source_filtering(_fake_stream(lines), self.SOURCES, "test-model"))
        assert result[-1].strip() == "data: [DONE]"
        assert _parse_finish_extra(result).get("truncated") is True

    @pytest.mark.asyncio
    async def test_upstream_raises_after_content_flushes_tail_and_sources(self):
        # A read timeout surfaces as the upstream generator raising mid-stream
        # (not a clean close). The buffered tail + sources must still be flushed
        # and flagged truncated, and no exception should propagate to the caller.
        from core.utils.exceptions import InferenceTimeoutError

        lines = [
            _make_chunk("Here is the answer."),
            _make_chunk("\n[Sources: 1, 3]"),
        ]
        stream = _stream_then_raise(lines, InferenceTimeoutError("LLM request timed out"))
        result = await _collect(stream_with_source_filtering(stream, self.SOURCES, "test-model"))
        assert _collect_content(result) == "Here is the answer."
        assert _parse_finish_sources(result) == [{"file": "a.pdf"}, {"file": "c.pdf"}]
        assert _parse_finish_extra(result).get("truncated") is True
        assert result[-1].strip() == "data: [DONE]"

    @pytest.mark.asyncio
    async def test_upstream_raises_before_any_chunk_reraises(self):
        # Nothing was ever streamed, so there is no partial answer to salvage:
        # the real error must propagate instead of a silent, clean-looking [DONE].
        from core.utils.exceptions import InferenceConnectionError

        stream = _stream_then_raise([], InferenceConnectionError("Cannot reach LLM"))
        with pytest.raises(InferenceConnectionError):
            await _collect(stream_with_source_filtering(stream, self.SOURCES, "test-model"))

    @pytest.mark.asyncio
    async def test_client_disconnect_propagates_without_flush(self):
        # CancelledError (client disconnect) is BaseException, not Exception, so it
        # must propagate untouched rather than be captured as a truncation: no flush,
        # no swallow, letting the router's cancellation handling run.
        stream = _stream_then_raise([_make_chunk("partial")], asyncio.CancelledError())
        with pytest.raises(asyncio.CancelledError):
            await _collect(stream_with_source_filtering(stream, self.SOURCES, "test-model"))

    @pytest.mark.asyncio
    async def test_truncated_answer_is_logged(self):
        # Truncation must surface an explicit, visible "Answer truncated" warning
        # carrying the cause and context (model, delivered length, source count) —
        # and must NOT fire on a clean, [DONE]-terminated stream.
        from loguru import logger

        # Truncated: the stream ends without [DONE].
        records: list[str] = []
        sink_id = logger.add(records.append, level="WARNING", format="{message}")
        try:
            lines = [_make_chunk("Partial answer only."), _make_finish()]
            await _collect(stream_with_source_filtering(_fake_stream(lines), self.SOURCES, "test-model"))
        finally:
            logger.remove(sink_id)
        truncation = [r for r in records if "Answer truncated" in r]
        assert truncation, f"expected a truncation warning, got: {records}"
        assert "model=test-model" in truncation[0]
        assert "reason=connection closed" in truncation[0]

        # Clean [DONE]-terminated stream: no truncation warning.
        records = []
        sink_id = logger.add(records.append, level="WARNING", format="{message}")
        try:
            lines = [_make_chunk("Complete answer."), _make_finish(), DONE_LINE]
            await _collect(stream_with_source_filtering(_fake_stream(lines), self.SOURCES, "test-model"))
        finally:
            logger.remove(sink_id)
        assert not any("Answer truncated" in r for r in records)

    async def _logged(self, stream, message: str, **kwargs) -> list[tuple[str, str | None]]:
        """(level, exception type) of each record from WARNING up whose message contains ``message``."""
        from loguru import logger

        records: list[tuple[str, str | None]] = []
        sink_id = logger.add(
            lambda m: records.append(
                (m.record["level"].name, m.record["exception"] and m.record["exception"].type.__name__)
            ),
            level="WARNING",
            filter=lambda r: message in r["message"],
        )
        try:
            await _collect(stream_with_source_filtering(stream, self.SOURCES, "test-model", **kwargs))
        finally:
            logger.remove(sink_id)
        return records

    @pytest.mark.asyncio
    async def test_truncation_level_follows_the_cause(self):
        # An exception after the first chunk means the provider or the transport
        # failed, and the record keeps its type and traceback. A stream that just
        # ends without [DONE] raised nothing, so it stays a warning.
        from core.utils.exceptions import InferenceConnectionError, InferenceTimeoutError

        dropped = _stream_then_raise([_make_chunk("Partial answer.")], RuntimeError(""))
        assert await self._logged(dropped, "Answer truncated") == [("ERROR", "RuntimeError")]

        closed = _fake_stream([_make_chunk("Partial answer."), _make_finish()])
        assert await self._logged(closed, "Answer truncated") == [("WARNING", None)]

        # The answer was complete: only the [DONE] after its finish_reason was lost.
        reset = httpx.ReadError("connection reset")
        complete = _stream_then_raise([_make_chunk("Whole answer."), _make_finish()], reset)
        assert await self._logged(complete, "Answer truncated") == [("WARNING", "ReadError")]
        # An exception nothing says is the upstream's is a bug of OpenRag's own.
        complete = _stream_then_raise([_make_chunk("Whole answer."), _make_finish()], RuntimeError("bug"))
        assert await self._logged(complete, "Answer truncated") == [("ERROR", "RuntimeError")]

        # The caller's own endpoint dropped or timed out: not OpenRag's failure,
        # whether the client marked the exception or the filter was told.
        for exc in (
            InferenceConnectionError("stream broke off", caller_shaped=True),
            InferenceTimeoutError("timed out", caller_shaped=True),
        ):
            theirs = _stream_then_raise([_make_chunk("Partial answer.")], exc)
            assert await self._logged(theirs, "Answer truncated") == [("WARNING", type(exc).__name__)]
        drop = httpx.RemoteProtocolError("peer closed connection")
        theirs = _stream_then_raise([_make_chunk("Partial answer.")], drop)
        assert await self._logged(theirs, "Answer truncated", caller_endpoint=True) == [
            ("WARNING", "RemoteProtocolError")
        ]
        ours = _stream_then_raise([_make_chunk("Partial answer.")], drop)
        assert await self._logged(ours, "Answer truncated") == [("ERROR", "RemoteProtocolError")]

    @staticmethod
    def _failing_once(monkeypatch, name: str, exc: Exception) -> None:
        """Make the filter's own ``name`` raise ``exc`` the first time it runs."""
        import core.utils.source_filtering as module

        real = getattr(module, name)
        calls = []

        def failing(*args, **kwargs):
            calls.append(1)
            if len(calls) == 1:
                raise exc
            return real(*args, **kwargs)

        monkeypatch.setattr(module, name, failing)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("caller_endpoint", [False, True])
    async def test_a_bug_in_the_filter_stays_an_error_whoever_the_endpoint(self, monkeypatch, caller_endpoint):
        self._failing_once(monkeypatch, "_settled_length", RuntimeError("filter bug"))
        lines = [_make_chunk("x" * 2_000), DONE_LINE]
        records = await self._logged(_fake_stream(lines), "Answer truncated", caller_endpoint=caller_endpoint)
        assert records == [("ERROR", "RuntimeError")]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("caller_endpoint", [False, True])
    async def test_a_bug_in_the_filter_after_an_error_event_is_still_logged(self, monkeypatch, caller_endpoint):
        # The error event is logged once; the filter failing on a later event is
        # another failure, which the first record does not hold.
        from loguru import logger

        self._failing_once(monkeypatch, "_settled_length", RuntimeError("filter bug"))
        error = {"error": {"message": "engine died", "type": "InternalServerError", "code": 500}}
        lines = [_make_chunk("Partial answer."), "data: " + json.dumps(error), _make_chunk("x" * 2_000), DONE_LINE]
        records: list = []
        sink_id = logger.add(lambda m: records.append(m.record), level="WARNING")
        try:
            await _collect(
                stream_with_source_filtering(
                    _fake_stream(lines), self.SOURCES, "test-model", caller_endpoint=caller_endpoint
                )
            )
        finally:
            logger.remove(sink_id)
        assert [(r["level"].name, r["message"].split(":")[0]) for r in records] == [
            ("WARNING" if caller_endpoint else "ERROR", "LLM sent an error inside the stream"),
            ("ERROR", "Answer truncated"),
        ]
        assert records[1]["exception"].type is RuntimeError

    @pytest.mark.asyncio
    async def test_an_upstream_failure_after_an_error_event_is_not_logged_twice(self):
        error = {"error": {"message": "engine died", "type": "InternalServerError", "code": 500}}
        stream = _stream_then_raise(
            [_make_chunk("Partial answer."), "data: " + json.dumps(error)], httpx.RemoteProtocolError("closed")
        )
        assert await self._logged(stream, "Answer truncated") == []

    # Events that decode but whose fields the filter reads have another shape.
    MALFORMED_EVENTS = (
        pytest.param("data: {not json", id="not-json"),
        pytest.param("data: " + json.dumps(["a", "list"]), id="not-an-object"),
        pytest.param("data: " + json.dumps({"choices": "text"}), id="choices-not-a-list"),
        pytest.param("data: " + json.dumps({"choices": ["text"]}), id="choice-not-an-object"),
        pytest.param("data: " + json.dumps({"choices": [{"delta": None}]}), id="null-delta"),
        pytest.param("data: " + json.dumps({"choices": [{"delta": {"content": 5}}]}), id="content-not-a-string"),
        pytest.param("data: " + json.dumps({"choices": [{"delta": {}, "finish_reason": 1}]}), id="finish-not-a-string"),
    )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("event", MALFORMED_EVENTS)
    @pytest.mark.parametrize(("caller_endpoint", "level"), [(False, "ERROR"), (True, "WARNING")])
    async def test_malformed_event_after_content_is_the_upstreams_failure(self, event, caller_endpoint, level):
        lines = [_make_chunk("Partial answer."), event]
        records = await self._logged(_fake_stream(lines), "Answer truncated", caller_endpoint=caller_endpoint)
        assert records == [(level, "InferenceError")]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("event", MALFORMED_EVENTS)
    @pytest.mark.parametrize("caller_endpoint", [False, True])
    async def test_malformed_event_before_content_is_raised_typed(self, event, caller_endpoint):
        # The router logs it by the usual rule (ERROR, or INFO for the caller's
        # endpoint) and sends a message that does not echo the event.
        from core.utils.exceptions import InferenceError

        with pytest.raises(InferenceError) as info:
            await _collect(
                stream_with_source_filtering(
                    _fake_stream([event]), self.SOURCES, "test-model", caller_endpoint=caller_endpoint
                )
            )
        assert info.value.code == "LLM_PARSING_ERROR"
        assert info.value.status_code == 502
        assert info.value.caller_shaped is caller_endpoint
        assert info.value.message == "The LLM sent a malformed stream event"

    @pytest.mark.asyncio
    async def test_events_with_absent_or_null_fields_are_well_formed(self):
        lines = [
            "data: " + json.dumps({"choices": None, "usage": {"total_tokens": 3}}),
            "data: " + json.dumps({"choices": [], "usage": {"total_tokens": 3}}),
            "data: " + json.dumps({"choices": [{}]}),
            "data: " + json.dumps({"choices": [{"delta": {"content": None}, "finish_reason": None}]}),
            _make_chunk("Answer."),
            _make_finish(),
            DONE_LINE,
        ]
        assert await self._logged(_fake_stream(lines), "") == []

    @pytest.mark.asyncio
    async def test_error_before_any_content_is_left_to_the_caller_to_log(self):
        # The exception is raised to the router, which logs it at its own level.
        from core.utils.exceptions import InferenceConnectionError
        from loguru import logger

        levels: list[str] = []
        sink_id = logger.add(lambda m: levels.append(m.record["level"].name), level="WARNING")
        stream = _stream_then_raise([], InferenceConnectionError("Cannot reach LLM"))
        try:
            with pytest.raises(InferenceConnectionError):
                await _collect(stream_with_source_filtering(stream, self.SOURCES, "test-model"))
        finally:
            logger.remove(sink_id)
        assert levels == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "event",
        [
            {"error": {"message": "engine died", "type": "BadRequestError", "code": 400}},
            {"object": "error", "message": "engine died", "type": "BadRequestError", "param": None, "code": 400},
        ],
        ids=["error-object", "bare-vllm-error"],
    )
    async def test_error_sent_inside_the_stream_is_logged(self, event):
        # The provider answered 200, then sent its failure as an event: nothing
        # raises, so this is the only record of it.
        lines = [_make_chunk("Partial answer."), "data: " + json.dumps(event), DONE_LINE]
        assert await self._logged(_fake_stream(lines), "error inside the stream") == [("ERROR", None)]
        # The caller's own endpoint failing is theirs.
        records = await self._logged(_fake_stream(lines), "error inside the stream", caller_endpoint=True)
        assert records == [("WARNING", None)]

        clean = _fake_stream([_make_chunk("Answer."), _make_finish(), DONE_LINE])
        assert await self._logged(clean, "error inside the stream") == []

    @pytest.mark.asyncio
    async def test_error_events_log_once_bounded_and_without_a_second_truncation_line(self):
        from loguru import logger

        huge = {"error": {"message": "x" * 200_000, "type": "InternalServerError", "code": 500}}
        # Repeated, then the stream ends without [DONE].
        lines = [_make_chunk("Partial answer.")] + ["data: " + json.dumps(huge)] * 3
        records: list = []
        sink_id = logger.add(lambda m: records.append(m.record), level="WARNING")
        try:
            result = await _collect(stream_with_source_filtering(_fake_stream(lines), self.SOURCES, "test-model"))
        finally:
            logger.remove(sink_id)

        assert [(r["level"].name, r["message"]) for r in records] == [("ERROR", "LLM sent an error inside the stream")]
        assert len(records[0]["extra"]["event"]) <= 500
        # The client is still told the answer was cut off.
        assert _parse_finish_extra(result).get("truncated") is True


def _parse_finish_extra(sse_lines: list[str]) -> dict:
    for line in reversed(sse_lines):
        if line.startswith("data: ") and line.strip() != "data: [DONE]":
            data = json.loads(line[len("data: ") :])
            extra = data.get("extra")
            if extra:
                return extra
    return {}


class TestStreamExtraShape:
    """`extra` is a nested JSON object on every streamed chunk, never a string.

    Worth pinning separately from the source-content tests: the empty sentinel a
    mid-stream chunk carries changed from `"{}"` (a truthy string) to `{}` (a
    falsy object), so any client guarding on `if chunk.extra:` now takes the
    other branch. That flip is invisible to a test that only reads sources.
    """

    SOURCES = [{"source_type": "document", "n": 1}]

    @pytest.mark.asyncio
    async def test_every_chunk_carries_extra_as_an_object(self):
        # Long enough to push past the 100-char citation-tag buffer, so at least
        # one mid-stream content chunk is actually emitted to the client.
        lines = [
            _make_chunk("Answer body. " * 40),
            _make_chunk("\n[Sources: 1]"),
            _make_finish(),
            DONE_LINE,
        ]
        result = await _collect(stream_with_source_filtering(_fake_stream(lines), self.SOURCES, "test-model"))

        payloads = [
            json.loads(line[len("data: ") :])
            for line in result
            if line.startswith("data: ") and line.strip() != "data: [DONE]"
        ]
        assert payloads, "stream produced no data frames"
        assert all(isinstance(p["extra"], dict) for p in payloads), [type(p["extra"]) for p in payloads]

        # Mid-stream chunks carry the empty sentinel; only the tail/finish chunks
        # carry sources. `{}` is falsy, so `if chunk.extra:` now skips the former.
        assert [p for p in payloads if not p["extra"]], "no mid-stream chunk carried the empty sentinel"
        assert payloads[-1]["extra"]["sources"] == self.SOURCES

    @pytest.mark.asyncio
    async def test_terminal_telemetry_failure_does_not_break_the_stream(self):
        def broken_telemetry():
            raise RuntimeError("internal telemetry failure")

        lines = [_make_chunk("Complete answer."), _make_finish(), DONE_LINE]

        result = await _collect(
            stream_with_source_filtering(
                _fake_stream(lines),
                self.SOURCES,
                "test-model",
                terminal_extra_fields=broken_telemetry,
            )
        )

        assert result[-1].strip() == DONE_LINE
        finish = json.loads(result[-2][len("data: ") :])
        assert finish["choices"][0]["finish_reason"] == "stop"
        assert "retrieval_trace" not in finish["extra"]

    @pytest.mark.asyncio
    async def test_terminal_telemetry_is_emitted_when_upstream_only_sends_done(self):
        result = await _collect(
            stream_with_source_filtering(
                _fake_stream([DONE_LINE]),
                self.SOURCES,
                "test-model",
                terminal_extra_fields={"retrieval_trace": {"request_id": "req-1"}},
            )
        )

        assert result[-1].strip() == DONE_LINE
        assert _parse_finish_extra(result)["retrieval_trace"] == {"request_id": "req-1"}


class TestStreamWithManySources:
    @pytest.mark.asyncio
    async def test_60_source_citation_survives_buffer_eviction(self):
        sources = [{"file": f"src-{i}.pdf"} for i in range(60)]
        body = "This is the answer body. " * 30
        cited = ", ".join(str(i) for i in range(1, 61))
        tag = f"\n[Sources: {cited}]"
        lines = [_make_chunk(p) for p in [body[i : i + 5] for i in range(0, len(body), 5)]]
        lines.append(_make_chunk(tag))
        lines.append(_make_finish())
        lines.append(DONE_LINE)

        result = await _collect(stream_with_source_filtering(_fake_stream(lines), sources, "test-model"))

        content = _collect_content(result)
        assert "[Sources:" not in content
        assert content.startswith("This is the answer body.")
        assert content.endswith("This is the answer body.")
        assert _parse_finish_sources(result) == sources


def _content_deltas(sse_lines: list[str]) -> list[str]:
    deltas = []
    for line in sse_lines:
        if line.startswith("data: {"):
            content = json.loads(line[len("data: ") :])["choices"][0]["delta"].get("content")
            if content:
                deltas.append(content)
    return deltas


def _chunked(text: str, size: int) -> list[str]:
    return [_make_chunk(text[i : i + size]) for i in range(0, len(text), size)] + [_make_finish(), DONE_LINE]


class TestStreamOfLongAnswers:
    """Answers several times the lookahead long, where only the end of the answer is re-stripped."""

    SOURCES = [{"file": "a.pdf"}, {"file": "b.pdf"}, {"file": "c.pdf"}]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "body",
        [
            pytest.param("Paris is the capital of France. " * 625, id="prose"),
            # No character outside a tag's alphabet, so there is nowhere to cut:
            # the tail is only re-stripped as it grows.
            pytest.param("sources none " * 1_540, id="nowhere-to-cut"),
        ],
    )
    async def test_streaming_a_long_answer_is_linear(self, body):
        """Re-stripping the whole answer at every delta took about 14 s at this size."""
        start = time.perf_counter()
        result = await _collect(stream_with_source_filtering(_fake_stream(_chunked(body, 4)), self.SOURCES, "m"))
        assert time.perf_counter() - start < 3.0
        assert _collect_content(result) == body.rstrip()

    @pytest.mark.asyncio
    async def test_long_answer_without_the_citation_protocol_is_streamed_as_is(self):
        answer = "Paris is the capital [Source 1]. " * 60 + "[Sources: 1]"
        result = await _collect(
            stream_with_source_filtering(
                _fake_stream(_chunked(answer, 7)), self.SOURCES, "m", citation_protocol_active=False
            )
        )
        assert _collect_content(result) == answer
        assert _parse_finish_sources(result) == self.SOURCES

    @pytest.mark.asyncio
    async def test_long_answer_matches_non_streaming_strip(self):
        answer = "Paris is the capital [Source 1]. Lyon is the third city [Source 2].\n" * 60 + "[Sources: 1, 2]"
        result = await _collect(stream_with_source_filtering(_fake_stream(_chunked(answer, 7)), self.SOURCES, "m"))
        assert _collect_content(result) == extract_and_strip_sources_block(answer)[0]
        assert _parse_finish_sources(result) == self.SOURCES[:2]

    @pytest.mark.asyncio
    async def test_tag_exposed_by_a_marker_is_stripped_from_the_stream(self):
        answer = "The answer, at length. " * 40 + "[Sources: 1, 3][Source 1]"
        result = await _collect(stream_with_source_filtering(_fake_stream(_chunked(answer, 4)), self.SOURCES, "m"))
        assert _collect_content(result) == ("The answer, at length. " * 40).rstrip()
        assert _parse_finish_sources(result) == [self.SOURCES[0], self.SOURCES[2]]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("answer", "chunk_size", "buffer_size"),
        [
            # The end of the text, stripped on its own to measure what is settled,
            # must read the label as the whole answer does.
            pytest.param("x sources: 4 [Sources: none]\n" + "abcd " * 8, 2, 10, id="settled-fragment"),
            # Same for the tail once its head is folded away.
            pytest.param("x" * 50 + " x sources : 3 [Source 2]\nabc", 7, 1, id="folded-tail"),
            pytest.param("sources : 3 [Source 2]\n" + "m" * 12, 3, 1, id="first-line"),
            # A cut before text not yet emitted would lose that text.
            pytest.param("sources ,:x**[Source 1]: 3", 5, 5, id="cut-before-unemitted-text"),
            # IGNORECASE reads "ſ" as "s", so it can be part of a tag: no cut after it.
            pytest.param("Paris. [ſource 1]", 1, 1, id="long-s"),
        ],
    )
    async def test_stream_tells_prose_from_a_tag_as_the_batch_does(self, answer, chunk_size, buffer_size):
        result = await _collect(
            stream_with_source_filtering(_fake_stream(_chunked(answer, chunk_size)), self.SOURCES, "m", buffer_size)
        )
        assert _collect_content(result) == extract_and_strip_sources_block(answer)[0]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "body",
        [
            pytest.param("Москва — столица России. " * 200, id="cyrillic"),
            pytest.param("北京是中国的首都。" * 500, id="cjk"),
            pytest.param("القاهرة هي عاصمة مصر. " * 200, id="arabic"),
        ],
    )
    async def test_answer_in_another_script_streams_incrementally(self, body):
        """Without an ASCII letter to cut at, the answer used to arrive in bursts of an eighth of its length."""
        result = await _collect(stream_with_source_filtering(_fake_stream(_chunked(body, 5)), self.SOURCES, "m"))
        deltas = _content_deltas(result)
        assert "".join(deltas) == body.rstrip()
        # Every delta before the final flush carries about one upstream chunk.
        assert max(len(delta) for delta in deltas[:-1]) <= 10


@pytest.mark.asyncio
async def test_blank_run_taken_by_a_later_marker_is_not_emitted():
    """An inline marker is stripped with the blanks before it, so they wait until the marker is settled."""
    lines = [_make_chunk(" " * 72), _make_chunk("[Source 1, "), _make_chunk("3]See above."), _make_finish(), DONE_LINE]
    result = await _collect(stream_with_source_filtering(_fake_stream(lines), [{"file": "a.pdf"}] * 3, "m"))
    assert _collect_content(result) == "See above."


@pytest.mark.asyncio
async def test_stream_with_a_number_too_long_to_be_an_index_cites_no_source():
    """The streamed answer and its finish chunk survive a citation int() refuses to read."""
    lines = [_make_chunk("The answer."), _make_chunk("\n[Sources: 1, " + "7" * 5_000 + "]"), _make_finish(), DONE_LINE]
    result = await _collect(stream_with_source_filtering(_fake_stream(lines), [{"file": "a.pdf"}], "test-model"))
    assert _collect_content(result) == "The answer."
    assert _parse_finish_sources(result) == [{"file": "a.pdf"}]
