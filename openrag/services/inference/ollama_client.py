"""Ollama inference clients.

Ollama exposes an OpenAI-compatible ``/v1`` API since v0.1.24, so these
clients are thin wrappers over the vLLM clients with Ollama-specific defaults
and without vLLM-only fields (``truncate_prompt_tokens``).

* ``OllamaClient``   → ``LLM``      (chat completions via /v1/chat/completions)
* ``OllamaEmbedder`` → ``Embedder``  (embeddings via /v1/embeddings)
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator

import httpx
from core.embeddings import Embedder, embedder_registry
from core.embeddings.embedder import embedding_request_permit
from core.llm import LLM, llm_registry
from core.utils.exceptions import (
    EmbeddingAPIError,
    EmbeddingConnectionError,
    EmbeddingResponseError,
    EmbeddingTimeoutError,
    InferenceConnectionError,
    InferenceError,
    InferenceTimeoutError,
)
from core.utils.logging import get_logger
from services.inference.vllm_client import (
    _STREAM_DONE,
    _parse_response,
    _record_stream_usage,
    _request_stream_usage,
    _strip_falsy_logprobs,
)

from ._call_log import log_llm_call
from ._circuit_breaker import with_circuit_breaker
from ._metrics import outcome_for, record_inference, resolve_provider, with_inference_metrics
from ._retry import with_retry

logger = get_logger()
_ERROR_SNIPPET_LIMIT = 500


def _error_snippet(text: str) -> str:
    snippet = " ".join(text.split())[:_ERROR_SNIPPET_LIMIT]
    if len(text) > _ERROR_SNIPPET_LIMIT:
        return f"{snippet}...(truncated)"
    return snippet


# ---------------------------------------------------------------------------
# LLM
# ---------------------------------------------------------------------------


@llm_registry.register("ollama")
class OllamaClient(LLM):
    """Ollama LLM client using the OpenAI-compatible /v1 API.

    *endpoint* should point to the Ollama server root or include the ``/v1``
    prefix, e.g. ``http://localhost:11434/v1``.
    """

    def __init__(
        self,
        endpoint: str,
        model_name: str,
        *,
        timeout: float = 240.0,
        max_retries: int = 2,
        **kwargs,
    ) -> None:
        # See VLLMClient.__init__: accepted here purely so it doesn't fall into
        # **kwargs and leak into the request body — retry attempts are fixed by
        # the @with_retry decorator on each method, not by a per-instance value.
        del max_retries
        self._endpoint = endpoint.rstrip("/")
        if not self._endpoint.endswith("/v1"):
            self._endpoint = f"{self._endpoint}/v1"
        self._model = model_name
        self._defaults: dict = kwargs
        self._client = httpx.AsyncClient(
            timeout=timeout,
            headers={"Content-Type": "application/json"},
        )
        logger.bind(model=self._model, endpoint=self._endpoint, timeout=timeout).debug("OllamaClient ready")

    @with_inference_metrics("completion", capture_usage=True)
    @with_circuit_breaker("llm")
    @with_retry(max_attempts=3)
    async def generate(self, prompt: str, **kwargs) -> dict:
        payload = {**self._defaults, **kwargs, "model": self._model, "prompt": prompt}
        payload.pop("metadata", None)
        _strip_falsy_logprobs(payload)
        log_llm_call(caller="OllamaClient.generate", model=self._model, endpoint=self._endpoint, prompt=prompt)
        try:
            resp = await self._client.post(f"{self._endpoint}/completions", json=payload)
            resp.raise_for_status()
        except httpx.ConnectError as exc:
            raise InferenceConnectionError(f"Cannot reach Ollama at {self._endpoint}") from exc
        except httpx.TimeoutException as exc:
            raise InferenceTimeoutError(f"Ollama request timed out at {self._endpoint}") from exc
        except (httpx.NetworkError, httpx.RemoteProtocolError) as exc:
            # A connection dropped mid-response (a restart): an outage, as a refused one is.
            raise InferenceConnectionError(f"Lost the connection to Ollama at {self._endpoint}") from exc
        except httpx.HTTPStatusError as exc:
            raise InferenceError(
                f"Ollama error ({exc.response.status_code}): {exc.response.text[:500]}",
                status_code=exc.response.status_code,
            ) from exc
        return _parse_response(resp)

    @with_inference_metrics("chat", capture_usage=True)
    @with_circuit_breaker("llm")
    @with_retry(max_attempts=3)
    async def chat(self, messages: list[dict[str, str]], **kwargs) -> dict:
        payload = {**self._defaults, **kwargs, "model": self._model, "messages": messages, "stream": False}
        payload.pop("metadata", None)
        _strip_falsy_logprobs(payload)
        log_llm_call(caller="OllamaClient.chat", model=self._model, endpoint=self._endpoint, messages=messages)
        try:
            resp = await self._client.post(f"{self._endpoint}/chat/completions", json=payload)
            resp.raise_for_status()
        except httpx.ConnectError as exc:
            raise InferenceConnectionError(f"Cannot reach Ollama at {self._endpoint}") from exc
        except httpx.TimeoutException as exc:
            raise InferenceTimeoutError(f"Ollama request timed out at {self._endpoint}") from exc
        except (httpx.NetworkError, httpx.RemoteProtocolError) as exc:
            # A connection dropped mid-response (a restart): an outage, as a refused one is.
            raise InferenceConnectionError(f"Lost the connection to Ollama at {self._endpoint}") from exc
        except httpx.HTTPStatusError as exc:
            raise InferenceError(
                f"Ollama error ({exc.response.status_code}): {exc.response.text[:500]}",
                status_code=exc.response.status_code,
            ) from exc
        return _parse_response(resp)

    async def stream_chat(self, messages: list[dict[str, str]], **kwargs) -> AsyncIterator[str]:
        payload = {
            **self._defaults,
            **kwargs,
            "model": self._model,
            "messages": messages,
            "stream": True,
        }
        forward_usage = _request_stream_usage(payload, add_for_metrics=True)
        payload.pop("metadata", None)
        _strip_falsy_logprobs(payload)
        log_llm_call(
            caller="OllamaClient.stream_chat",
            model=self._model,
            endpoint=self._endpoint,
            messages=messages,
            stream=True,
        )
        provider = resolve_provider(self, kwargs)
        started = time.perf_counter()
        # Pessimistic until `[DONE]` proves the answer complete. The consumer
        # breaks on `[DONE]` and closes this generator, so the loop below never
        # runs to its end on a real chat; a stream that does end without it was
        # truncated. Mirrors the vLLM streaming path.
        outcome = "error"
        try:
            async with self._client.stream("POST", f"{self._endpoint}/chat/completions", json=payload) as resp:
                if resp.status_code >= 400:
                    await resp.aread()
                    error = InferenceError(
                        f"Ollama streaming error ({resp.status_code}): {resp.text[:500]}",
                        status_code=resp.status_code,
                    )
                    outcome = outcome_for(error, operation="chat")
                    raise error
                async for line in resp.aiter_lines():
                    if _record_stream_usage(line) and not forward_usage:
                        continue
                    if line.strip() == _STREAM_DONE:
                        outcome = "success"
                    yield line
        except httpx.ConnectError as exc:
            raise InferenceConnectionError(f"Cannot reach Ollama at {self._endpoint}") from exc
        except httpx.TimeoutException as exc:
            outcome = "timeout"
            raise InferenceTimeoutError(f"Ollama streaming request timed out at {self._endpoint}") from exc
        except (GeneratorExit, asyncio.CancelledError):
            # Closed or cancelled by the consumer. After `[DONE]` that is the
            # normal end; before it, the client gave up — not a provider error.
            if outcome != "success":
                outcome = "cancelled"
            raise
        finally:
            # Hand-instrumented: @with_inference_metrics would time only the
            # creation of this async generator, not the transfer.
            record_inference(
                provider=provider,
                operation="chat",
                outcome=outcome,
                duration_seconds=time.perf_counter() - started,
            )

    async def aclose(self) -> None:
        await self._client.aclose()


# ---------------------------------------------------------------------------
# Embedder
# ---------------------------------------------------------------------------


@embedder_registry.register("ollama")
class OllamaEmbedder(Embedder):
    """Ollama embedding client using the OpenAI-compatible /v1/embeddings API."""

    def __init__(
        self,
        endpoint: str,
        model_name: str,
        *,
        dimension: int | None = None,
        timeout: float = 60.0,
        query_timeout: float = 30.0,
        batch_size: int = 32,
        **_kwargs,
    ) -> None:
        self._endpoint = endpoint.rstrip("/")
        if not self._endpoint.endswith("/v1"):
            self._endpoint = f"{self._endpoint}/v1"
        self._model = model_name
        self._query_timeout = query_timeout
        self._dimension: int | None = dimension
        # The OpenAI-compatible endpoint rejects sufficiently large input
        # arrays.  Indexing one parser batch can produce hundreds of chunks,
        # so respect the endpoint's configured batch size here too.
        self._batch_size = max(1, batch_size)
        self._client = httpx.AsyncClient(timeout=timeout)

    async def embed(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []

        vectors: list[list[float]] = []
        for start in range(0, len(texts), self._batch_size):
            async with embedding_request_permit():
                vectors.extend(await self._embed_batch(texts[start : start + self._batch_size]))
        return vectors

    @with_inference_metrics("embed")
    @with_circuit_breaker("embedder")
    @with_retry(max_attempts=3)
    async def _embed_batch(self, texts: list[str]) -> list[list[float]]:
        return await self._post_embeddings(texts)

    async def embed_query(self, texts: list[str]) -> list[list[float]]:
        """Embed search queries on the query budget: ``query_timeout``, one retry (#1078).

        More queries than one batch take the indexing path.
        """
        if not texts:
            return []
        if len(texts) > self._batch_size:
            return await self.embed(texts)
        return await self._embed_query_batch(texts)

    @with_inference_metrics("embed")
    @with_circuit_breaker("embedder")
    @with_retry(max_attempts=2)
    async def _embed_query_batch(self, texts: list[str]) -> list[list[float]]:
        return await self._post_embeddings(texts, timeout=self._query_timeout)

    async def _post_embeddings(self, texts: list[str], *, timeout: float | None = None) -> list[list[float]]:
        """One embeddings request; *timeout* replaces the client's own when given."""
        body = {"model": self._model, "input": texts}
        post_kwargs = {} if timeout is None else {"timeout": timeout}
        try:
            resp = await self._client.post(f"{self._endpoint}/embeddings", json=body, **post_kwargs)
            resp.raise_for_status()
        # Retryable statuses so the callers' @with_retry actually fires (#704).
        # TimeoutException before TransportError (it is a subclass); the broader
        # net catches a mid-request connection reset (httpx ReadError) too.
        except httpx.TimeoutException as exc:
            raise EmbeddingTimeoutError(
                f"Ollama embedder request timed out at {self._endpoint}",
                model_name=self._model,
                base_url=self._endpoint,
                error=str(exc),
            ) from exc
        except httpx.TransportError as exc:
            raise EmbeddingConnectionError(
                f"Cannot reach Ollama embedder at {self._endpoint}",
                model_name=self._model,
                base_url=self._endpoint,
                error=str(exc),
            ) from exc
        except httpx.HTTPStatusError as exc:
            raise EmbeddingAPIError(
                f"Ollama embedder API error ({exc.response.status_code})",
                status_code=exc.response.status_code,
                model_name=self._model,
                base_url=self._endpoint,
                error=_error_snippet(exc.response.text),
            ) from exc

        try:
            data = resp.json()["data"]
            embeddings = [item["embedding"] for item in sorted(data, key=lambda x: x["index"])]
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise EmbeddingResponseError(
                "Unexpected Ollama embedding response format",
                model_name=self._model,
                base_url=self._endpoint,
                error=str(exc),
            ) from exc

        if self._dimension is None and embeddings:
            self._dimension = len(embeddings[0])
        return embeddings

    async def embed_single(self, text: str) -> list[float]:
        result = await self.embed([text])
        if not result:
            raise EmbeddingResponseError(
                "Empty Ollama embedding response",
                model_name=self._model,
                base_url=self._endpoint,
                error="No vectors returned",
            )
        return result[0]

    @property
    def dimension(self) -> int:
        if self._dimension is None:
            raise RuntimeError("Embedding dimension unknown — call embed() first")
        return self._dimension

    async def aclose(self) -> None:
        await self._client.aclose()
