from __future__ import annotations

import json
from unittest.mock import AsyncMock

import httpx
import pytest
from core.utils.exceptions import (
    EmbeddingAPIError,
    EmbeddingResponseError,
    EmbeddingTimeoutError,
    InferenceConnectionError,
    InferenceError,
    InferenceTimeoutError,
)
from services.inference import _metrics
from services.inference._circuit_breaker import _breakers
from services.inference.ollama_client import OllamaClient, OllamaEmbedder


@pytest.fixture(autouse=True)
def _clean_breakers():
    yield
    for breaker in _breakers.values():
        breaker.close()
    _breakers.clear()


def _make_transport(handler):
    return httpx.MockTransport(handler)


@pytest.fixture
def recorded_inference(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    """Capture what the metric layer was asked to record.

    Patches the symbol the clients call, so a path that is simply not
    instrumented shows up as an empty list rather than passing silently — which
    is how stream_chat and OllamaEmbedder.embed stayed invisible.
    """
    calls: list[dict] = []
    monkeypatch.setattr(_metrics, "record_inference", lambda **kw: calls.append(kw))
    import services.inference.ollama_client as ollama_module

    monkeypatch.setattr(ollama_module, "record_inference", lambda **kw: calls.append(kw), raising=False)
    return calls


def _chat_response(content: str = "hello") -> httpx.Response:
    return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})


def _completions_response(text: str = "result") -> httpx.Response:
    return httpx.Response(200, json={"choices": [{"text": text}]})


def _embed_response(vectors: list[list[float]] | None = None) -> httpx.Response:
    vectors = vectors or [[0.1, 0.2, 0.3]]
    data = [{"index": i, "embedding": v} for i, v in enumerate(vectors)]
    return httpx.Response(200, json={"data": data})


# ---------------------------------------------------------------------------
# OllamaClient (LLM)
# ---------------------------------------------------------------------------


class TestOllamaClient:
    def _make_client(self, handler, endpoint="http://ollama:11434", **kwargs):
        client = OllamaClient(endpoint=endpoint, model_name="llama3", **kwargs)
        client._client = httpx.AsyncClient(transport=_make_transport(handler))
        return client

    @pytest.mark.asyncio
    async def test_chat_returns_full_response(self):
        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            assert "/v1/chat/completions" in str(request.url)
            assert body["model"] == "llama3"
            assert body["stream"] is False
            return _chat_response("world")

        result = await self._make_client(handler).chat([{"role": "user", "content": "hi"}])
        assert result["choices"][0]["message"]["content"] == "world"

    @pytest.mark.asyncio
    async def test_generate_returns_full_response(self):
        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            assert "/v1/completions" in str(request.url)
            assert "/chat/" not in str(request.url)
            assert body["prompt"] == "say something"
            return _completions_response("done")

        result = await self._make_client(handler).generate("say something")
        assert result["choices"][0]["text"] == "done"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("error", [httpx.RemoteProtocolError("server closed"), httpx.ReadError("reset")])
    async def test_a_connection_dropped_mid_response_is_a_connection_error(self, error):
        """The adapter audit (#1574): a connection dropped mid-response is an outage, never a raw httpx error."""

        def handler(_req: httpx.Request) -> httpx.Response:
            raise error

        client = self._make_client(handler)
        with pytest.raises(InferenceConnectionError) as chat:
            await client.chat([{"role": "user", "content": "hi"}])
        with pytest.raises(InferenceConnectionError) as generate:
            await client.generate("hi")
        assert isinstance(chat.value.__cause__, type(error)) and isinstance(generate.value.__cause__, type(error))

    @pytest.mark.asyncio
    async def test_stream_chat_yields_raw_sse_lines(self):
        sse_body = (
            'data: {"choices":[{"delta":{"content":"Hello"}}]}\n'
            'data: {"choices":[{"delta":{"content":" world"}}]}\n'
            "data: [DONE]\n"
        )

        def handler(request: httpx.Request) -> httpx.Response:
            assert json.loads(request.content)["stream"] is True
            return httpx.Response(200, text=sse_body)

        client = self._make_client(handler)
        lines = [line async for line in client.stream_chat([{"role": "user", "content": "hi"}])]
        assert 'data: {"choices":[{"delta":{"content":"Hello"}}]}' in lines
        assert 'data: {"choices":[{"delta":{"content":" world"}}]}' in lines

    @pytest.mark.asyncio
    async def test_stream_chat_records_a_metric_for_the_whole_transfer(self, recorded_inference):
        """A supported deployment stayed partly invisible: stream_chat emitted no
        request or duration metric at all, so Ollama chat traffic never reached
        the inference counters the alerts read."""
        sse_body = 'data: {"choices":[{"delta":{"content":"hi"}}]}\ndata: [DONE]\n'
        client = self._make_client(lambda req: httpx.Response(200, text=sse_body))

        [line async for line in client.stream_chat([{"role": "user", "content": "hi"}])]

        assert [c["outcome"] for c in recorded_inference] == ["success"]
        assert recorded_inference[0]["operation"] == "chat"

    @pytest.mark.asyncio
    async def test_stream_chat_failure_is_recorded_as_a_failure(self, recorded_inference):
        client = self._make_client(lambda req: httpx.Response(503, text="unavailable"))

        with pytest.raises(InferenceError):
            async for _ in client.stream_chat([{"role": "user", "content": "hi"}]):
                pass

        assert [c["outcome"] for c in recorded_inference] == ["error"]

    @pytest.mark.asyncio
    async def test_a_dropped_stream_raises_the_transport_error_as_it_is(self):
        """As vLLM's: a chat client gets the generic error event, with no endpoint URL in it (#1330)."""

        class _Dropped(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b'data: {"choices":[{"delta":{"content":"hi"}}]}\n'
                raise httpx.RemoteProtocolError("peer closed connection")

        client = self._make_client(lambda req: httpx.Response(200, stream=_Dropped()))

        with pytest.raises(httpx.RemoteProtocolError):
            async for _ in client.stream_chat([{"role": "user", "content": "hi"}]):
                pass

    @pytest.mark.asyncio
    async def test_stream_closed_after_done_is_a_success(self, recorded_inference):
        """``stream_with_source_filtering`` breaks on ``[DONE]`` and closes the
        generator, so the loop never runs to completion on a real chat. Success
        has to be proven by ``[DONE]``, not by the loop ending."""
        sse_body = 'data: {"choices":[{"delta":{"content":"hi"}}]}\ndata: [DONE]\n'
        client = self._make_client(lambda req: httpx.Response(200, text=sse_body))

        stream = client.stream_chat([{"role": "user", "content": "hi"}])
        async for line in stream:
            if line.strip() == "data: [DONE]":
                break
        await stream.aclose()

        assert [c["outcome"] for c in recorded_inference] == ["success"]

    @pytest.mark.asyncio
    async def test_stream_truncated_without_done_is_not_a_success(self, recorded_inference):
        sse_body = 'data: {"choices":[{"delta":{"content":"hi"}}]}\n'
        client = self._make_client(lambda req: httpx.Response(200, text=sse_body))

        [line async for line in client.stream_chat([{"role": "user", "content": "hi"}])]

        assert [c["outcome"] for c in recorded_inference] == ["error"]

    @pytest.mark.asyncio
    async def test_stream_closed_before_done_is_cancelled_not_an_error(self, recorded_inference):
        sse_body = 'data: {"choices":[{"delta":{"content":"hi"}}]}\ndata: [DONE]\n'
        client = self._make_client(lambda req: httpx.Response(200, text=sse_body))

        stream = client.stream_chat([{"role": "user", "content": "hi"}])
        async for _line in stream:
            break
        await stream.aclose()

        assert [c["outcome"] for c in recorded_inference] == ["cancelled"]

    @pytest.mark.asyncio
    async def test_a_request_the_provider_refuses_is_rejected_not_an_error(self, recorded_inference):
        """Through the real retry and breaker stack: an unknown model is the
        request's fault, and any user can send one."""
        client = self._make_client(lambda req: httpx.Response(404, text="model not found"))

        with pytest.raises(InferenceError):
            await client.chat([{"role": "user", "content": "hi"}])

        assert [c["outcome"] for c in recorded_inference] == ["rejected"]

    @pytest.mark.asyncio
    async def test_a_refused_stream_is_rejected_not_an_error(self, recorded_inference):
        client = self._make_client(lambda req: httpx.Response(400, text="prompt too long"))

        with pytest.raises(InferenceError):
            async for _ in client.stream_chat([{"role": "user", "content": "hi"}]):
                pass

        assert [c["outcome"] for c in recorded_inference] == ["rejected"]

    @pytest.mark.asyncio
    async def test_throttling_stays_a_provider_error(self, recorded_inference):
        """429 is the provider out of capacity, which the error ratio must show."""
        client = self._make_client(lambda req: httpx.Response(429, text="slow down"))

        with pytest.raises(InferenceError):
            async for _ in client.stream_chat([{"role": "user", "content": "hi"}]):
                pass

        assert [c["outcome"] for c in recorded_inference] == ["error"]

    @pytest.mark.asyncio
    async def test_stream_chat_counts_the_usage_chunk(self, monkeypatch):
        """Ollama's OpenAI-compatible endpoint only sends usage on a stream when
        asked, and the final usage chunk must reach the token counter."""
        from core.observability import inference_metrics

        tokens: list[dict] = []
        monkeypatch.setattr(inference_metrics, "record_tokens", lambda **kw: tokens.append(kw))
        bodies: list[dict] = []

        def handler(req: httpx.Request) -> httpx.Response:
            bodies.append(json.loads(req.content))
            return httpx.Response(
                200,
                text=(
                    'data: {"choices":[{"delta":{"content":"hi"}}]}\n'
                    'data: {"choices":[],"usage":{"prompt_tokens":7,"completion_tokens":3}}\n'
                    "data: [DONE]\n"
                ),
            )

        client = self._make_client(handler)
        [line async for line in client.stream_chat([{"role": "user", "content": "hi"}])]

        assert bodies[0]["stream_options"] == {"include_usage": True}
        assert tokens == [{"operation": "chat", "prompt": 7, "completion": 3}]

    _USAGE_CHUNK = 'data: {"choices":[],"usage":{"prompt_tokens":7,"completion_tokens":3}}'
    _USAGE_STREAM = f'data: {{"choices":[{{"delta":{{"content":"hi"}}}}]}}\n{_USAGE_CHUNK}\ndata: [DONE]\n'

    @pytest.mark.asyncio
    async def test_the_usage_chunk_is_withheld_from_a_caller_that_did_not_ask(self):
        """Requested for the token metric only: a client that never asked gets
        no ``"choices": []`` chunk to index into, and no prompt size."""
        client = self._make_client(lambda req: httpx.Response(200, text=self._USAGE_STREAM))

        lines = [line async for line in client.stream_chat([{"role": "user", "content": "hi"}])]

        assert self._USAGE_CHUNK not in lines
        assert "data: [DONE]" in lines

    @pytest.mark.asyncio
    async def test_a_caller_that_asked_for_usage_still_receives_it(self):
        bodies: list[dict] = []

        def handler(req: httpx.Request) -> httpx.Response:
            bodies.append(json.loads(req.content))
            return httpx.Response(200, text=self._USAGE_STREAM)

        client = self._make_client(handler)
        lines = [
            line
            async for line in client.stream_chat(
                [{"role": "user", "content": "hi"}],
                stream_options={"include_usage": True, "continuous_usage_stats": True},
            )
        ]

        assert self._USAGE_CHUNK in lines
        assert bodies[0]["stream_options"] == {"include_usage": True, "continuous_usage_stats": True}

    @pytest.mark.asyncio
    async def test_stream_chat_error_raises(self):
        client = self._make_client(lambda req: httpx.Response(503, text="unavailable"))
        with pytest.raises(InferenceError):
            async for _ in client.stream_chat([{"role": "user", "content": "hi"}]):
                pass

    @pytest.mark.asyncio
    async def test_chat_connection_error(self):
        async def fail(*a, **kw):
            raise httpx.ConnectError("refused")

        client = OllamaClient(endpoint="http://ollama:11434", model_name="llama3")
        client._client = AsyncMock()
        client._client.post = fail
        with pytest.raises(InferenceConnectionError):
            await client.chat([{"role": "user", "content": "hi"}])

    @pytest.mark.asyncio
    async def test_chat_timeout(self):
        async def fail(*a, **kw):
            raise httpx.TimeoutException("timeout")

        client = OllamaClient(endpoint="http://ollama:11434", model_name="llama3")
        client._client = AsyncMock()
        client._client.post = fail
        with pytest.raises(InferenceTimeoutError):
            await client.chat([{"role": "user", "content": "hi"}])

    @pytest.mark.asyncio
    async def test_chat_http_error_raises_inference_error(self):
        client = self._make_client(lambda req: httpx.Response(500, text="server error"))
        with pytest.raises(InferenceError):
            await client.chat([{"role": "user", "content": "hi"}])

    @pytest.mark.asyncio
    async def test_defaults_forwarded(self):
        captured: dict = {}

        def capture(req: httpx.Request) -> httpx.Response:
            captured.update(json.loads(req.content))
            return _chat_response()

        await self._make_client(capture, temperature=0.7).chat([{"role": "user", "content": "hi"}])
        assert captured["temperature"] == 0.7

    @pytest.mark.asyncio
    async def test_per_request_kwargs_override_defaults(self):
        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            assert body["temperature"] == 0.1
            assert body["max_tokens"] == 256
            return _chat_response()

        await self._make_client(handler, temperature=0.9).chat(
            [{"role": "user", "content": "hi"}], temperature=0.1, max_tokens=256
        )

    @pytest.mark.asyncio
    async def test_max_retries_is_not_forwarded_to_request_body(self):
        """max_retries is a config field (LLMParamsConfig), not a sampling param —
        it must not leak into **kwargs/self._defaults and end up in the outgoing
        chat payload the way batch_size once did for the embedder (#712)."""
        captured: dict = {}

        def capture(req: httpx.Request) -> httpx.Response:
            captured.update(json.loads(req.content))
            return _chat_response()

        client = self._make_client(capture, max_retries=9)
        assert "max_retries" not in client._defaults

        await client.chat([{"role": "user", "content": "hi"}])

        assert "max_retries" not in captured

    @pytest.mark.asyncio
    async def test_metadata_stripped_from_payload(self):
        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            assert "metadata" not in body
            return _chat_response()

        await self._make_client(handler).chat([{"role": "user", "content": "hi"}], metadata={"llm_override": {}})

    @pytest.mark.asyncio
    async def test_metadata_default_stripped_from_generate_payload(self):
        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            assert "metadata" not in body
            return _completions_response()

        await self._make_client(handler, metadata={"llm_override": {}}).generate("hi")

    @pytest.mark.asyncio
    async def test_metadata_default_stripped_from_chat_payload(self):
        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            assert "metadata" not in body
            return _chat_response()

        await self._make_client(handler, metadata={"llm_override": {}}).chat([{"role": "user", "content": "hi"}])

    @pytest.mark.asyncio
    async def test_metadata_default_stripped_from_stream_payload(self):
        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            assert "metadata" not in body
            return httpx.Response(200, text="data: [DONE]\n")

        client = self._make_client(handler, metadata={"llm_override": {}})
        lines = [line async for line in client.stream_chat([{"role": "user", "content": "hi"}])]
        assert lines == ["data: [DONE]"]

    @pytest.mark.asyncio
    async def test_falsy_logprobs_default_stripped_from_chat_payload(self):
        """``llm.logprobs`` defaults to False in config and lands in ``_defaults``,
        so without stripping it is sent on every request -- and Ollama's
        OpenAI-compatible API does not support the field."""

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            assert "logprobs" not in body
            assert "top_logprobs" not in body
            return _chat_response()

        await self._make_client(handler, logprobs=False).chat([{"role": "user", "content": "hi"}])

    @pytest.mark.asyncio
    async def test_falsy_logprobs_default_stripped_from_stream_payload(self):
        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            assert "logprobs" not in body
            return httpx.Response(200, text="data: [DONE]\n")

        client = self._make_client(handler, logprobs=False)
        lines = [line async for line in client.stream_chat([{"role": "user", "content": "hi"}])]
        assert lines == ["data: [DONE]"]

    @pytest.mark.asyncio
    async def test_falsy_logprobs_default_stripped_from_generate_payload(self):
        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            assert "logprobs" not in body
            return _completions_response()

        await self._make_client(handler, logprobs=False).generate("hi")

    @pytest.mark.asyncio
    async def test_request_supplied_falsy_logprobs_stripped(self):
        """A client sending an explicit ``logprobs: false`` is asking for nothing,
        so it must not reach the provider either."""

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            assert "logprobs" not in body
            return _chat_response()

        await self._make_client(handler).chat([{"role": "user", "content": "hi"}], logprobs=False)

    @pytest.mark.asyncio
    async def test_truthy_logprobs_forwarded(self):
        """A truthy logprobs is a deliberate opt-in and is passed through with its
        dependent top_logprobs."""

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            assert body["logprobs"] is True
            assert body["top_logprobs"] == 3
            return _chat_response()

        await self._make_client(handler).chat([{"role": "user", "content": "hi"}], logprobs=True, top_logprobs=3)

    @pytest.mark.asyncio
    async def test_zero_logprobs_forwarded_on_generate(self):
        """On /v1/completions logprobs is an *integer* count, where 0 is a
        meaningful request ("the sampled token's own logprob, no alternates")
        rather than an off state -- so it must survive the strip."""

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            assert body["logprobs"] == 0
            return _completions_response()

        await self._make_client(handler).generate("hi", logprobs=0)

    def test_endpoint_v1_appended_when_missing(self):
        client = OllamaClient(endpoint="http://ollama:11434", model_name="llama3")
        assert client._endpoint == "http://ollama:11434/v1"

    def test_endpoint_v1_not_doubled(self):
        client = OllamaClient(endpoint="http://ollama:11434/v1", model_name="llama3")
        assert client._endpoint == "http://ollama:11434/v1"

    def test_trailing_slash_stripped(self):
        client = OllamaClient(endpoint="http://ollama:11434/v1/", model_name="llama3")
        assert client._endpoint == "http://ollama:11434/v1"

    def test_no_auth_header_sent_by_default(self):
        client = OllamaClient(endpoint="http://ollama:11434", model_name="llama3")
        assert "Authorization" not in client._client.headers

    @pytest.mark.asyncio
    async def test_aclose(self):
        client = OllamaClient(endpoint="http://ollama:11434", model_name="llama3")
        client._client = AsyncMock()
        await client.aclose()
        client._client.aclose.assert_awaited_once()


# ---------------------------------------------------------------------------
# OllamaEmbedder
# ---------------------------------------------------------------------------


class TestOllamaEmbedder:
    @pytest.mark.asyncio
    async def test_embed_records_a_metric(self, recorded_inference):
        """OllamaEmbedder.embed carried no metrics decorator, so embedding traffic
        on a supported backend never reached openrag_inference_requests_total."""
        embedder = OllamaEmbedder(endpoint="http://ollama:11434/v1", model_name="nomic-embed-text")
        embedder._client = httpx.AsyncClient(transport=_make_transport(lambda req: _embed_response()))

        await embedder.embed(["hello"])

        assert [c["outcome"] for c in recorded_inference] == ["success"]
        assert recorded_inference[0]["operation"] == "embed"

    def _make_embedder(self, handler, endpoint="http://ollama:11434", **kwargs):
        embedder = OllamaEmbedder(endpoint=endpoint, model_name="nomic-embed-text", **kwargs)
        embedder._client = httpx.AsyncClient(transport=_make_transport(handler))
        return embedder

    @pytest.mark.asyncio
    async def test_embed_returns_sorted_vectors(self):
        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            assert body["model"] == "nomic-embed-text"
            assert body["input"] == ["hello", "world"]
            return httpx.Response(
                200,
                json={"data": [{"index": 1, "embedding": [0.3, 0.4]}, {"index": 0, "embedding": [0.1, 0.2]}]},
            )

        result = await self._make_embedder(handler).embed(["hello", "world"])
        assert result == [[0.1, 0.2], [0.3, 0.4]]

    @pytest.mark.asyncio
    async def test_embed_single(self):
        def handler(req: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"data": [{"index": 0, "embedding": [0.5, 0.6, 0.7]}]})

        result = await self._make_embedder(handler).embed_single("test")
        assert result == [0.5, 0.6, 0.7]

    @pytest.mark.asyncio
    async def test_dimension_auto_detected(self):
        def handler(req: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"data": [{"index": 0, "embedding": [0.1, 0.2, 0.3]}]})

        embedder = self._make_embedder(handler)

        with pytest.raises(RuntimeError, match="unknown"):
            _ = embedder.dimension

        await embedder.embed(["test"])
        assert embedder.dimension == 3

    def test_dimension_from_init(self):
        assert OllamaEmbedder(endpoint="http://ollama:11434", model_name="m", dimension=768).dimension == 768

    @pytest.mark.asyncio
    async def test_no_truncate_prompt_tokens_in_payload(self):
        """Ollama doesn't support truncate_prompt_tokens — must never be sent."""

        def handler(request: httpx.Request) -> httpx.Response:
            assert "truncate_prompt_tokens" not in json.loads(request.content)
            return httpx.Response(200, json={"data": [{"index": 0, "embedding": [0.1]}]})

        await self._make_embedder(handler).embed(["test"])

    @pytest.mark.asyncio
    async def test_embed_splits_large_input_into_configured_batches_in_order(self):
        """Large parser batches must not become one oversized Ollama request."""
        requests: list[list[str]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            batch = body["input"]
            requests.append(batch)
            # Deliberately reverse the provider response: each request is still
            # normalized by its batch-local indexes before concatenation.
            data = [
                {"index": index, "embedding": [float(int(text.removeprefix("chunk-")))]}
                for index, text in reversed(list(enumerate(batch)))
            ]
            return httpx.Response(200, json={"data": data})

        embedder = self._make_embedder(handler, batch_size=2)
        vectors = await embedder.embed(["chunk-0", "chunk-1", "chunk-2", "chunk-3", "chunk-4"])

        assert requests == [["chunk-0", "chunk-1"], ["chunk-2", "chunk-3"], ["chunk-4"]]
        assert vectors == [[0.0], [1.0], [2.0], [3.0], [4.0]]

    @pytest.mark.asyncio
    async def test_embed_retry_does_not_resend_completed_batches(self):
        import tenacity

        retrying = OllamaEmbedder._embed_batch.retry
        original_wait = retrying.wait
        retrying.wait = tenacity.wait_none()
        requests: list[list[str]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            batch = json.loads(request.content)["input"]
            requests.append(batch)
            if batch == ["chunk-2"] and requests.count(["chunk-2"]) == 1:
                raise httpx.ReadError("connection reset by peer")
            return _embed_response([[float(int(text.removeprefix("chunk-")))] for text in batch])

        try:
            embedder = self._make_embedder(handler, batch_size=2)
            vectors = await embedder.embed(["chunk-0", "chunk-1", "chunk-2"])
        finally:
            retrying.wait = original_wait

        assert requests == [["chunk-0", "chunk-1"], ["chunk-2"], ["chunk-2"]]
        assert vectors == [[0.0], [1.0], [2.0]]

    @pytest.mark.asyncio
    async def test_embed_connection_error(self):
        async def fail(*a, **kw):
            raise httpx.ConnectError("refused")

        embedder = OllamaEmbedder(endpoint="http://ollama:11434", model_name="nomic-embed-text")
        embedder._client = AsyncMock()
        embedder._client.post = fail
        with pytest.raises(EmbeddingAPIError):
            await embedder.embed(["text"])

    @pytest.mark.asyncio
    async def test_embed_retries_on_connection_reset(self):
        """A mid-request reset is httpx.ReadError (NetworkError), not
        ConnectError. It must be retried, not escape raw. Regression for #718."""
        import tenacity

        retrying = OllamaEmbedder._embed_batch.retry
        original_wait = retrying.wait
        retrying.wait = tenacity.wait_none()
        calls = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            if calls["n"] < 2:
                raise httpx.ReadError("connection reset by peer")
            return httpx.Response(200, json={"data": [{"index": 0, "embedding": [0.7]}]})

        try:
            embedder = self._make_embedder(handler)
            assert await embedder.embed(["text"]) == [[0.7]]
            assert calls["n"] == 2, "a ReadError mid-request must be retried"
        finally:
            retrying.wait = original_wait

    @pytest.mark.asyncio
    async def test_embed_timeout(self):
        async def fail(*a, **kw):
            raise httpx.TimeoutException("timeout")

        embedder = OllamaEmbedder(endpoint="http://ollama:11434", model_name="nomic-embed-text")
        embedder._client = AsyncMock()
        embedder._client.post = fail
        with pytest.raises(EmbeddingAPIError):
            await embedder.embed(["text"])

    @pytest.mark.asyncio
    async def test_embed_http_error_raises_embedding_api_error(self):
        def handler(_req: httpx.Request) -> httpx.Response:
            return httpx.Response(503, text="service unavailable")

        with pytest.raises(EmbeddingAPIError):
            await self._make_embedder(handler).embed(["text"])

    @pytest.mark.asyncio
    async def test_embed_http_error_truncates_response_body(self):
        body = "secret-token " + ("x" * 1000)

        def handler(_req: httpx.Request) -> httpx.Response:
            return httpx.Response(503, text=body)

        with pytest.raises(EmbeddingAPIError) as exc_info:
            await self._make_embedder(handler).embed(["text"])

        error = exc_info.value.extra["error"]
        assert len(error) < len(body)
        assert error.endswith("...(truncated)")

    @pytest.mark.asyncio
    async def test_embed_bad_response_format(self):
        def handler(_req: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"wrong": "shape"})

        with pytest.raises(EmbeddingResponseError):
            await self._make_embedder(handler).embed(["text"])

    @pytest.mark.asyncio
    async def test_embed_single_empty_response_raises_embedding_response_error(self):
        def handler(_req: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"data": []})

        with pytest.raises(EmbeddingResponseError, match="Empty Ollama embedding response"):
            await self._make_embedder(handler).embed_single("text")

    def test_endpoint_v1_appended_when_missing(self):
        embedder = OllamaEmbedder(endpoint="http://ollama:11434", model_name="m")
        assert embedder._endpoint == "http://ollama:11434/v1"

    def test_endpoint_v1_not_doubled(self):
        embedder = OllamaEmbedder(endpoint="http://ollama:11434/v1", model_name="m")
        assert embedder._endpoint == "http://ollama:11434/v1"

    @pytest.mark.asyncio
    async def test_aclose(self):
        embedder = OllamaEmbedder(endpoint="http://ollama:11434", model_name="m")
        embedder._client = AsyncMock()
        await embedder.aclose()
        embedder._client.aclose.assert_awaited_once()


# ---------------------------------------------------------------------------
# Registry integration
# ---------------------------------------------------------------------------


class TestRegistryIntegration:
    def test_llm_registered(self):
        from core.llm import llm_registry

        assert "ollama" in llm_registry

    def test_embedder_registered(self):
        from core.embeddings import embedder_registry

        assert "ollama" in embedder_registry


@pytest.mark.asyncio
async def test_generate_is_counted_as_a_completion_not_a_chat(recorded_inference):
    """`generate` calls /v1/completions: counting it under `chat` merged two
    different call shapes into one series."""
    client = TestOllamaClient()._make_client(lambda req: _completions_response("done"))
    await client.generate("say something")
    assert [c["operation"] for c in recorded_inference] == ["completion"]


class TestOllamaQueryBudget:
    """Search embeds on ``query_timeout`` with one retry; indexing keeps ``timeout``
    with two (#1078)."""

    @pytest.fixture(autouse=True)
    def _no_backoff(self):
        import tenacity

        restore = []
        for method in (OllamaEmbedder._embed_batch, OllamaEmbedder._embed_query_batch):
            restore.append((method.retry, method.retry.wait))
            method.retry.wait = tenacity.wait_none()
        yield
        for retrying, wait in restore:
            retrying.wait = wait

    def _timing_out(self):
        calls: list[dict] = []

        async def post(*args, **post_kwargs):
            calls.append(post_kwargs)
            raise httpx.TimeoutException("timed out")

        embedder = OllamaEmbedder(
            endpoint="http://ollama:11434", model_name="nomic-embed-text", timeout=60.0, query_timeout=7.0
        )
        embedder._client = AsyncMock()
        embedder._client.post = post
        return embedder, calls

    @pytest.mark.asyncio
    async def test_a_query_is_sent_with_the_query_timeout_and_retried_once(self):
        embedder, calls = self._timing_out()

        with pytest.raises(EmbeddingTimeoutError):
            await embedder.embed_query(["what is the leave policy?"])

        assert [call.get("timeout") for call in calls] == [7.0, 7.0]

    @pytest.mark.asyncio
    async def test_indexing_keeps_the_client_timeout_and_two_retries(self):
        embedder, calls = self._timing_out()

        with pytest.raises(EmbeddingTimeoutError):
            await embedder.embed(["a chunk"])

        assert len(calls) == 3
        assert all("timeout" not in call for call in calls)

    @pytest.mark.asyncio
    async def test_no_query_sends_no_request(self):
        embedder, calls = self._timing_out()

        assert await embedder.embed_query([]) == []
        assert calls == []

    @pytest.mark.asyncio
    async def test_more_queries_than_one_batch_take_the_indexing_path(self):
        requests: list[list[str]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            batch = json.loads(request.content)["input"]
            requests.append(batch)
            return httpx.Response(200, json={"data": [{"index": i, "embedding": [0.0]} for i in range(len(batch))]})

        embedder = OllamaEmbedder(endpoint="http://ollama:11434", model_name="nomic-embed-text", batch_size=2)
        embedder._client = httpx.AsyncClient(transport=_make_transport(handler))

        assert len(await embedder.embed_query(["a", "b", "c"])) == 3
        assert requests == [["a", "b"], ["c"]]
