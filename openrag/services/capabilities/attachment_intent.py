"""The ``intent`` step's router: does the last message ask for a summary of the attached files?

One small LLM call, made only when the request attached files. Anything but a
clear "summary" is a question, which keeps today's search.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from typing import TYPE_CHECKING, Literal

from core.prompts import build_intent_messages
from core.utils.logging import get_logger
from core.utils.string_utils import json_object_slice

if TYPE_CHECKING:
    from core.config.root import Settings
    from core.llm.llm import LLM

logger = get_logger()

Intent = Literal["summary", "question"]

_MAX_COMPLETION_TOKENS = 512


class AttachmentIntentRouter:
    """Tells a request for a summary of the attached files from a question about them.

    *semaphore* bounds the concurrent LLM calls, shared with the rest of the process.
    """

    def __init__(self, *, config: Settings, semaphore: Callable[[], AbstractAsyncContextManager]) -> None:
        self._timeout = config.attachment_summary.router_timeout
        self._semaphore = semaphore

    async def classify(self, llm: LLM, messages: list[dict]) -> Intent:
        """``"summary"`` when the LLM says so; ``"question"`` on any failure, timeout or other reply."""
        try:
            # The wait for the semaphore counts towards the timeout.
            resp = await asyncio.wait_for(self._ask(llm, messages), timeout=self._timeout)
            data = json.loads(json_object_slice(resp["choices"][0]["message"]["content"]))
            intent = str(data.get("intent", "")).strip().lower()
        except Exception as e:
            logger.warning("Attachment intent routing failed, treating the request as a question", error=str(e))
            return "question"
        return "summary" if intent == "summary" else "question"

    async def _ask(self, llm: LLM, messages: list[dict]) -> dict:
        async with self._semaphore():
            return await llm.chat(
                build_intent_messages(messages),
                # Room for a reasoning model to think before the JSON.
                max_completion_tokens=_MAX_COMPLETION_TOKENS,
                temperature=0,
                response_format={"type": "json_object"},
            )
