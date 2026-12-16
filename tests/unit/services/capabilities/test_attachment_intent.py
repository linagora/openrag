"""The router: a summary of the attached files, or a question about them."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from services.capabilities.attachment_intent import AttachmentIntentRouter


class FakeLLM:
    def __init__(self, reply=None, error=None, delay=0.0):
        self._reply, self._error, self._delay = reply, error, delay
        self.calls: list[list[dict]] = []

    async def chat(self, messages, **kwargs):
        self.calls.append(messages)
        self.kwargs = kwargs
        await asyncio.sleep(self._delay)
        if self._error:
            raise self._error
        return {"choices": [{"message": {"content": self._reply}}]}


@asynccontextmanager
async def _no_semaphore():
    yield


def _router(timeout: float = 1.0) -> AttachmentIntentRouter:
    config = SimpleNamespace(attachment_summary=SimpleNamespace(router_timeout=timeout))
    return AttachmentIntentRouter(config=config, semaphore=_no_semaphore)


_MESSAGES = [{"role": "user", "content": "Résume ce document"}]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        (json.dumps({"intent": "summary"}), "summary"),
        ('```json\n{"intent": "Summary"}\n```', "summary"),
        (json.dumps({"intent": "question"}), "question"),
        (json.dumps({"intent": "maybe"}), "question"),
        ("not json at all", "question"),
        (json.dumps({"other": 1}), "question"),
    ],
)
async def test_only_a_clear_summary_is_a_summary(reply, expected):
    assert await _router().classify(FakeLLM(reply=reply), _MESSAGES) == expected


@pytest.mark.asyncio
async def test_a_failing_call_is_a_question():
    assert await _router().classify(FakeLLM(error=RuntimeError("down")), _MESSAGES) == "question"


@pytest.mark.asyncio
async def test_a_slow_call_is_a_question():
    llm = FakeLLM(reply=json.dumps({"intent": "summary"}), delay=0.5)

    assert await _router(timeout=0.01).classify(llm, _MESSAGES) == "question"


@pytest.mark.asyncio
async def test_the_router_reads_the_last_turns_so_a_follow_up_is_understood():
    llm = FakeLLM(reply=json.dumps({"intent": "summary"}))
    history = [
        {"role": "system", "content": "client prompt"},
        {"role": "user", "content": "Summarize the file"},
        {"role": "assistant", "content": "It covers three topics."},
        {"role": "user", "content": "and shorter?"},
    ]

    await _router().classify(llm, history)

    prompt = llm.calls[0][1]["content"]
    assert "Summarize the file" in prompt
    assert "and shorter?" in prompt
    assert "client prompt" not in prompt


@pytest.mark.asyncio
async def test_the_call_leaves_a_reasoning_model_room_to_think():
    llm = FakeLLM(reply=json.dumps({"intent": "summary"}))

    await _router().classify(llm, _MESSAGES)

    assert llm.kwargs["max_completion_tokens"] >= 512
    assert "max_tokens" not in llm.kwargs


def test_a_question_about_what_the_file_is_about_is_a_summary():
    from core.prompts.attachment_summary_builder import SYSTEM_PROMPT_INTENT

    assert "what is this document about" in SYSTEM_PROMPT_INTENT
    assert "de quoi parle ce fichier" in SYSTEM_PROMPT_INTENT


@pytest.mark.asyncio
async def test_the_wait_for_a_free_slot_counts_towards_the_timeout():
    sem = asyncio.Semaphore(0)
    config = SimpleNamespace(attachment_summary=SimpleNamespace(router_timeout=0.05))
    router = AttachmentIntentRouter(config=config, semaphore=lambda: sem)
    llm = FakeLLM(reply=json.dumps({"intent": "summary"}))

    assert await asyncio.wait_for(router.classify(llm, _MESSAGES), timeout=2) == "question"
    assert llm.calls == []
