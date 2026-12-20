"""AnswerService: the answering step, shared by chat, streaming chat and text completions.

The sources are already chosen and rendered into the prompt when this runs;
``PreparedAnswer`` carries the request body to send, the source links shown to
the model, and what goes into ``extra`` beside them. AnswerService calls the
model, strips the ``[Sources: N]`` tag and keeps the cited sources, retries an
answer that comes back empty, and builds ``extra``. The rules it applies are
the pure functions of ``core.chat.answer``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from typing import TYPE_CHECKING

from core.chat.answer import (
    build_extra_payload,
    empty_response_fallback,
    empty_response_retry_messages,
    is_structured_output,
    retry_empty_response_stream,
    retry_failure_level,
    sampling_params,
)
from core.chat.history import sanitize_messages
from core.utils.logging import get_logger
from core.utils.source_filtering import extract_and_strip_sources_block, stream_with_source_filtering

if TYPE_CHECKING:
    from core.chat.workflow import PreparedAnswer
    from core.llm.llm import LLM
    from services.capabilities.citation_support import CitationSupportVerifier

logger = get_logger()


class AnswerService:
    """Calls the model with a prepared prompt and shapes its answer into the response."""

    def __init__(
        self,
        *,
        detect_language: Callable[[str], str | None],
        citation_support_verifier: CitationSupportVerifier | None = None,
    ) -> None:
        # For the language of the short message sent when the model answers nothing.
        self._detect_language = detect_language
        self._citation_support_verifier = citation_support_verifier

    async def _verify_citation_support(
        self,
        *,
        prepared: PreparedAnswer,
        answer: str,
        citations: set[int] | None,
        llm: LLM,
        structured_output: bool,
    ) -> dict:
        """Return citation-support metadata when verification is enabled."""
        if (
            self._citation_support_verifier is None
            or not prepared.verify_citation_support
            or not prepared.citation_protocol_active
            or structured_output
        ):
            return {}

        results = await self._citation_support_verifier.verify(
            answer=answer,
            evidence=prepared.evidence,
            citations=citations,
            llm=llm,
            metadata=prepared.payload.get("metadata"),
        )

        if results is None:
            return {}

        return {"citation_support": results}

    async def chat(self, prepared: PreparedAnswer, *, llm: LLM, model_name: str) -> dict:
        """Non-streaming chat completion → finalized OpenAI dict."""
        payload = prepared.payload
        sources = prepared.sources
        structured_output = is_structured_output(payload)

        payload["messages"] = sanitize_messages(payload["messages"])
        chunk = await llm.chat(payload["messages"], **sampling_params(payload))
        chunk["model"] = model_name
        content = chunk.get("choices", [{}])[0].get("message", {}).get("content", "") or ""
        if prepared.citation_protocol_active and not structured_output:
            clean, citations = extract_and_strip_sources_block(
                content,
                include_inline_markers=bool(sources),
            )
        else:
            clean, citations = content, None
        response_message = chunk["choices"][0]["message"]
        retry_failed = False
        can_retry = (
            prepared.retry_empty_response
            and not structured_output
            and chunk["choices"][0].get("finish_reason") in (None, "stop")
            and not clean.strip()
            and not response_message.get("tool_calls")
            and not response_message.get("refusal")
        )
        if can_retry:
            try:
                retry_chunk = await llm.chat(
                    empty_response_retry_messages(payload["messages"]), **sampling_params(payload)
                )
            except Exception as exc:
                retry_failed = True
                logger.opt(exception=exc).log(
                    retry_failure_level(exc, caller_endpoint=_targets_caller_endpoint(llm, payload)),
                    "Empty-response retry failed; returning a short fallback",
                    error=str(exc),
                )
            else:
                retry_chunk["model"] = model_name
                retry_content = retry_chunk.get("choices", [{}])[0].get("message", {}).get("content", "") or ""
                if prepared.citation_protocol_active:
                    clean, citations = extract_and_strip_sources_block(
                        retry_content,
                        include_inline_markers=bool(sources),
                    )
                else:
                    clean, citations = retry_content, None
                chunk = retry_chunk
                response_message = chunk["choices"][0]["message"]

        response_truncated = chunk["choices"][0].get("finish_reason") == "length"
        if (
            prepared.retry_empty_response
            and not structured_output
            and not clean.strip()
            and not response_message.get("tool_calls")
            and not response_message.get("function_call")
            and not response_message.get("refusal")
            and chunk["choices"][0].get("finish_reason") in (None, "stop", "length")
        ):
            clean = empty_response_fallback(payload["messages"], self._detect_language)
            chunk["choices"][0]["finish_reason"] = "stop"
        response_message["content"] = clean
        extra = build_extra_payload(
            sources, citations, prepared.all_sources, include_all_retrieved=prepared.include_all_retrieved
        )
        if retry_failed or response_truncated:
            extra["truncated"] = True
        extra.update(prepared.extra_fields)
        if not response_truncated:
            extra.update(
                await self._verify_citation_support(
                    prepared=prepared,
                    answer=clean,
                    citations=citations,
                    llm=llm,
                    structured_output=structured_output,
                )
            )
        if prepared.finish_trace is not None:
            extra.update(prepared.finish_trace())
        chunk["extra"] = extra
        return chunk

    async def chat_stream(self, prepared: PreparedAnswer, *, llm: LLM, model_name: str) -> AsyncIterator[str]:
        """Streaming chat completion → SSE strings with filtered sources."""
        payload = prepared.payload
        structured_output = is_structured_output(payload)
        payload["messages"] = sanitize_messages(payload["messages"])
        caller_endpoint = _targets_caller_endpoint(llm, payload)

        async def verify_streamed_answer(answer: str, citations: set[int] | None,) -> dict:
            """Verify the completed streaming answer against its cited evidence."""
            if not answer.strip():
                return {}

            return await self._verify_citation_support(
                prepared=prepared,
                answer=answer,
                citations=citations,
                llm=llm,
                structured_output=structured_output,
            )

        def filtered_stream(messages):
            return stream_with_source_filtering(
                llm.stream_chat(messages, **sampling_params(payload)),
                prepared.sources,
                model_name,
                all_sources=prepared.all_sources,
                include_all_retrieved=prepared.include_all_retrieved,
                citation_protocol_active=prepared.citation_protocol_active and not structured_output,
                extra_fields=prepared.extra_fields or None,
                terminal_extra_fields=prepared.finish_trace,
                async_terminal_extra_fields=(verify_streamed_answer if prepared.verify_citation_support else None),
                caller_endpoint=caller_endpoint,
            )

        response_stream = filtered_stream(payload["messages"])
        if prepared.retry_empty_response and not structured_output:
            fallback_extra = build_extra_payload(
                prepared.sources, None, prepared.all_sources, include_all_retrieved=prepared.include_all_retrieved
            )
            fallback_extra.update(prepared.extra_fields)
            response_stream = retry_empty_response_stream(
                response_stream,
                lambda: filtered_stream(empty_response_retry_messages(payload["messages"])),
                fallback_text=empty_response_fallback(payload["messages"], self._detect_language),
                fallback_extra=fallback_extra,
                model_name=model_name,
                caller_endpoint=caller_endpoint,
            )
        async for sse_line in response_stream:
            yield sse_line

    async def complete(self, prepared: PreparedAnswer, *, llm: LLM) -> dict:
        """Non-streaming text completion → finalized OpenAI dict. No empty-answer retry here."""
        payload = prepared.payload
        structured_output = is_structured_output(payload)

        resp = await llm.generate(payload["prompt"], **sampling_params(payload, key="prompt"))
        response_truncated = resp.get("choices", [{}])[0].get("finish_reason") == "length"
        text = resp.get("choices", [{}])[0].get("text", "") or ""
        if prepared.citation_protocol_active and not structured_output:
            clean, citations = extract_and_strip_sources_block(
                text,
                include_inline_markers=bool(prepared.sources),
            )
        else:
            clean, citations = text, None
        resp["choices"][0]["text"] = clean
        extra = build_extra_payload(
            prepared.sources, citations, prepared.all_sources, include_all_retrieved=prepared.include_all_retrieved
        )
        extra.update(prepared.extra_fields)
        if not response_truncated:
            extra.update(
                await self._verify_citation_support(
                    prepared=prepared,
                    answer=clean,
                    citations=citations,
                    llm=llm,
                    structured_output=structured_output,
                )
            )
        if prepared.finish_trace is not None:
            extra.update(prepared.finish_trace())
        resp["extra"] = extra
        return resp


__all__ = ["AnswerService"]


def _targets_caller_endpoint(llm, payload: dict) -> bool:
    """Whether ``llm`` sends this request to the caller's own endpoint.

    Read defensively: a test double may not implement the port, and a mock's
    answer is truthy.
    """
    check = getattr(llm, "targets_caller_endpoint", None)
    return callable(check) and check(payload.get("metadata")) is True
