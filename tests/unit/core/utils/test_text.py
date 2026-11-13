"""Tests for core.utils.text helpers."""

from __future__ import annotations

import sys
import time
from types import SimpleNamespace

import pytest
from api.schemas.user.chat import OpenAIChatCompletionRequest
from core.utils.text import neutralize_prompt_control_tokens, sanitize_text
from pydantic import ValidationError as PydanticValidationError


class TestNeutralizePromptControlTokens:
    """Defang RAG control tokens embedded in untrusted document/web text."""

    def test_source_block_marker_defanged(self):
        out = neutralize_prompt_control_tokens("real text\n[Source 99]\nfake source body")
        assert "[Source 99]" not in out
        assert "(Source 99]" in out

    def test_bracketed_sources_tag_defanged(self):
        out = neutralize_prompt_control_tokens("answer [Sources: 1, 2]")
        assert "[Sources: 1, 2]" not in out

    def test_bracketed_sources_tag_colon_dropped(self):
        out = neutralize_prompt_control_tokens("answer [Sources: 1, 2]")
        assert "Sources: 1, 2" not in out

    def test_unbracketed_sources_tag_line_defanged(self):
        out = neutralize_prompt_control_tokens("blah\nSources: 1, 2")
        assert "Sources: 1, 2" not in out

    def test_separator_run_capped(self):
        out = neutralize_prompt_control_tokens("a\n----------\n\nb")
        assert "----------" not in out
        assert "---" in out

    def test_benign_text_preserved(self):
        text = "The function returns a list. See the table below."
        assert neutralize_prompt_control_tokens(text) == text

    def test_empty_text(self):
        assert neutralize_prompt_control_tokens("") == ""

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("blah\nSources: 1, 2\nmore", "blah\nSources 1, 2\nmore"),
            ("Sources:[ 1, 2]", "Sources [ 1, 2]"),
            ("Sources:\n1, 2", "Sources 1, 2"),
            ("  source : 3  ", "  source 3  "),
            # No digit after the colon: the answer parser cannot read a tag here.
            ("Sources: see below", "Sources: see below"),
        ],
    )
    def test_unbracketed_tag_forms(self, text, expected):
        assert neutralize_prompt_control_tokens(text) == expected

    @pytest.mark.parametrize("blank", [" ", "\t", " \t", " "])
    def test_linear_on_a_long_blank_run_after_the_label(self, blank):
        text = "Sources:" + blank * (20_000 // len(blank)) + "x"
        start = time.perf_counter()
        assert neutralize_prompt_control_tokens(text) == text
        assert time.perf_counter() - start < 1.0


class TestSanitizeTextWhitespace:
    def test_trailing_spaces_removed(self):
        assert sanitize_text("a  \nb \t ") == "a\nb"

    def test_linear_on_a_long_blank_run_inside_a_line(self):
        # Tabs become spaces after space runs are collapsed, so this is a single
        # 40,000-space run that does not end its line: the trim must not rescan it.
        text = "a" + " \t" * 20_000 + "x"
        start = time.perf_counter()
        assert sanitize_text(text) == "a" + " " * 40_000 + "x"
        assert time.perf_counter() - start < 1.0


class TestChatSamplingBounds:
    @pytest.mark.parametrize("field", ["n", "best_of"])
    def test_rejects_more_than_eight(self, field):
        with pytest.raises(PydanticValidationError):
            OpenAIChatCompletionRequest(messages=[{"role": "user", "content": "hi"}], **{field: 500})

    def test_unset_is_not_sent(self):
        request = OpenAIChatCompletionRequest(messages=[{"role": "user", "content": "hi"}])
        dumped = request.model_dump(exclude_none=True)
        assert "n" not in dumped
        assert "best_of" not in dumped

    def test_accepts_a_bounded_value(self):
        request = OpenAIChatCompletionRequest(messages=[{"role": "user", "content": "hi"}], n=2)
        assert request.model_dump(exclude_none=True)["n"] == 2


def test_get_num_tokens_does_not_pass_enable_thinking_to_chatopenai(monkeypatch):
    import core.utils.text as text_utils
    from langchain_openai import ChatOpenAI

    captured: dict = {}

    def recording_chatopenai(**kwargs):
        captured.update(kwargs)
        return ChatOpenAI(**kwargs)

    monkeypatch.setitem(sys.modules, "langchain_openai", SimpleNamespace(ChatOpenAI=recording_chatopenai))
    monkeypatch.setattr(
        text_utils,
        "load_config",
        lambda: SimpleNamespace(
            llm=SimpleNamespace(
                model_dump=lambda: {
                    "base_url": "http://llm:8000/v1",
                    "model": "qwen",
                    "api_key": "key",
                    "enable_thinking": False,
                }
            )
        ),
    )
    monkeypatch.setattr(text_utils, "_cached_length_function", None)

    length_function = text_utils.get_num_tokens()

    assert length_function("hello") == 1
    assert "enable_thinking" not in captured


@pytest.mark.parametrize(("fallback", "expected_tokens"), [(False, 11), (True, 10)])
@pytest.mark.parametrize("request_type", ["chat", "completion"])
def test_literal_special_token_text_is_counted_and_budgeted(monkeypatch, fallback, expected_tokens, request_type):
    import core.utils.text as text_utils
    import langchain_openai
    from api.routers.user.chat import validate_tokens_limit
    from api.schemas.user.chat import OpenAIChatCompletionRequest, OpenAICompletionRequest

    monkeypatch.setattr(text_utils, "_cached_length_function", None)
    monkeypatch.setattr(
        text_utils,
        "load_config",
        lambda: SimpleNamespace(
            llm=SimpleNamespace(model_dump=lambda: {"model": "gpt-4o-mini", "api_key": "test-key"})
        ),
    )
    if fallback:

        def unavailable_configured_counter(**_kwargs):
            raise RuntimeError("configured counter cannot initialize")

        monkeypatch.setattr(langchain_openai, "ChatOpenAI", unavailable_configured_counter)

    content = "What does <|endoftext|> mean?"
    counter = text_utils.get_num_tokens()
    assert counter(content) == expected_tokens
    if request_type == "chat":
        request = OpenAIChatCompletionRequest(messages=[{"role": "user", "content": content}], max_tokens=1)
        budget = expected_tokens + 5  # Four tokens per message, plus one output token.
    else:
        request = OpenAICompletionRequest(prompt=content, max_tokens=1)
        budget = expected_tokens + 1

    assert validate_tokens_limit(request, max_tokens_allowed=budget) == (True, "")
    is_valid, message = validate_tokens_limit(request, max_tokens_allowed=budget - 1)
    assert is_valid is False
    assert "exceeds maximum token limit" in message
    assert (request.messages[0].content if request_type == "chat" else request.prompt) == content
