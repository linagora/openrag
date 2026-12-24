from __future__ import annotations

import asyncio
import base64
import gc
import json
from unittest.mock import AsyncMock

import httpx
import pytest
import tenacity
from core.utils.exceptions import (
    EmbeddingAPIError,
    EmbeddingResponseError,
    EmbeddingTimeoutError,
    InferenceConnectionError,
    InferenceError,
    InferenceTimeoutError,
)
from services.inference._circuit_breaker import _breakers
from services.inference._retry import _is_retryable
from services.inference.vllm_client import (
    _SUSPECT_UNICODE_ESCAPE,
    TEIEmbedder,
    VLLMClient,
    VLLMEmbedder,
    VLLMVision,
    _find_suspect_escapes,
    _log_safe_error_detail,
    downscale_image,
)


@pytest.fixture(autouse=True)
def _clean_breakers():
    yield
    for breaker in _breakers.values():
        breaker.close()
    _breakers.clear()


async def _unretrieved_task_errors(coro) -> list[str]:
    """Await *coro*, then return the "Task exception was never retrieved"
    contexts asyncio reports once the leftover tasks are garbage collected."""
    loop = asyncio.get_running_loop()
    previous = loop.get_exception_handler()
    recorded: list[str] = []

    def handler(_loop, ctx):
        if "never retrieved" in ctx["message"]:
            recorded.append(f"{ctx['message']}: {ctx.get('future')!r}")

    loop.set_exception_handler(handler)
    try:
        await coro
        for _ in range(3):
            await asyncio.sleep(0)
        gc.collect()
        await asyncio.sleep(0)
    finally:
        loop.set_exception_handler(previous)
    return recorded


def _make_transport(handler):
    return httpx.MockTransport(handler)


def _chat_response(content: str = "hello") -> httpx.Response:
    return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})


def _completions_response(text: str = "result") -> httpx.Response:
    return httpx.Response(200, json={"choices": [{"text": text}]})


def _embed_response(vectors: list[list[float]] | None = None) -> httpx.Response:
    vectors = vectors or [[0.1, 0.2, 0.3]]
    data = [{"index": i, "embedding": v} for i, v in enumerate(vectors)]
    return httpx.Response(200, json={"data": data})


# ---------------------------------------------------------------------------
# VLLMClient (LLM)
# ---------------------------------------------------------------------------


class TestVLLMClient:
    def _make_client(self, handler, **kwargs):
        client = VLLMClient(
            endpoint="http://vllm:8000/v1",
            model_name="test-model",
            api_key="test-key",
            temperature=0.3,
            **kwargs,
        )
        client._client = httpx.AsyncClient(transport=_make_transport(handler))
        return client

    @pytest.mark.asyncio
    async def test_chat_returns_full_response(self):
        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            assert "/chat/completions" in str(request.url)
            assert body["model"] == "test-model"
            assert body["stream"] is False
            assert body["temperature"] == 0.3
            return _chat_response("world")

        result = await self._make_client(handler).chat([{"role": "user", "content": "hi"}])
        assert result["choices"][0]["message"]["content"] == "world"

    @pytest.mark.asyncio
    async def test_generate_returns_full_response(self):
        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            assert "/completions" in str(request.url)
            assert "/chat/" not in str(request.url)
            assert body["prompt"] == "say something"
            return _completions_response("done")

        result = await self._make_client(handler).generate("say something")
        assert result["choices"][0]["text"] == "done"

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
    @pytest.mark.parametrize("enable_thinking", [True, False])
    async def test_stream_chat_sends_enable_thinking_as_chat_template_kwargs_when_configured(self, enable_thinking):
        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            assert body["stream"] is True
            assert body["chat_template_kwargs"] == {"enable_thinking": enable_thinking}
            assert "enable_thinking" not in body
            return httpx.Response(200, text="data: [DONE]\n")

        client = self._make_client(handler, enable_thinking=enable_thinking)
        lines = [line async for line in client.stream_chat([{"role": "user", "content": "hi"}])]

        assert lines == ["data: [DONE]"]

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

        client = VLLMClient(endpoint="http://vllm:8000/v1", model_name="m")
        client._client = AsyncMock()
        client._client.post = fail
        with pytest.raises(InferenceConnectionError):
            await client.chat([{"role": "user", "content": "hi"}])

    @pytest.mark.asyncio
    @pytest.mark.parametrize("error", [httpx.RemoteProtocolError("server closed"), httpx.ReadError("reset")])
    async def test_a_connection_dropped_mid_response_is_a_connection_error(self, error):
        """The adapter audit (#1574): no raw httpx error leaves the client."""

        async def fail(*a, **kw):
            raise error

        client = VLLMClient(endpoint="http://vllm:8000/v1", model_name="m")
        client._client = AsyncMock()
        client._client.post = fail
        with pytest.raises(InferenceConnectionError):
            await client.chat([{"role": "user", "content": "hi"}])
        with pytest.raises(InferenceConnectionError):
            await client.generate("hi")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "error",
        [
            httpx.UnsupportedProtocol("Request URL has an unsupported protocol 'ftp://'."),
            httpx.LocalProtocolError("bad header"),
        ],
    )
    async def test_a_request_that_cannot_be_sent_is_not_an_outage(self, error):
        """A wrong URL scheme or a malformed request needs a fix, not a wait (review of #1574)."""

        async def fail(*a, **kw):
            raise error

        client = VLLMClient(endpoint="http://vllm:8000/v1", model_name="m")
        client._client = AsyncMock()
        client._client.post = fail
        with pytest.raises(type(error)):
            await client.chat([{"role": "user", "content": "hi"}])

    @pytest.mark.asyncio
    async def test_chat_timeout(self):
        async def fail(*a, **kw):
            raise httpx.TimeoutException("timeout")

        client = VLLMClient(endpoint="http://vllm:8000/v1", model_name="m")
        client._client = AsyncMock()
        client._client.post = fail
        with pytest.raises(InferenceTimeoutError):
            await client.chat([{"role": "user", "content": "hi"}])

    @pytest.mark.asyncio
    async def test_defaults_forwarded(self):
        captured: dict = {}

        def capture(req: httpx.Request) -> httpx.Response:
            captured.update(json.loads(req.content))
            return _chat_response()

        await self._make_client(capture).chat([{"role": "user", "content": "hi"}])
        assert captured["temperature"] == 0.3

    @pytest.mark.asyncio
    @pytest.mark.parametrize("enable_thinking", [True, False])
    async def test_enable_thinking_is_sent_as_chat_template_kwargs_when_configured(self, enable_thinking):
        captured: dict = {}

        def capture(req: httpx.Request) -> httpx.Response:
            captured.update(json.loads(req.content))
            return _chat_response()

        await self._make_client(capture, enable_thinking=enable_thinking).chat([{"role": "user", "content": "hi"}])

        assert captured["chat_template_kwargs"] == {"enable_thinking": enable_thinking}
        assert "enable_thinking" not in captured

    @pytest.mark.asyncio
    @pytest.mark.parametrize("enable_thinking", [True, False])
    async def test_enable_thinking_merges_with_existing_chat_template_kwargs(self, enable_thinking):
        captured: dict = {}

        def capture(req: httpx.Request) -> httpx.Response:
            captured.update(json.loads(req.content))
            return _chat_response()

        await self._make_client(
            capture,
            enable_thinking=enable_thinking,
            chat_template_kwargs={"custom": "value"},
        ).chat([{"role": "user", "content": "hi"}])

        assert captured["chat_template_kwargs"] == {"custom": "value", "enable_thinking": enable_thinking}

    @pytest.mark.asyncio
    async def test_chat_template_kwargs_omitted_by_default(self):
        captured: dict = {}

        def capture(req: httpx.Request) -> httpx.Response:
            captured.update(json.loads(req.content))
            return _chat_response()

        await self._make_client(capture).chat([{"role": "user", "content": "hi"}])

        assert "chat_template_kwargs" not in captured

    @pytest.mark.asyncio
    async def test_per_request_kwargs_override_defaults(self):
        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            assert body["temperature"] == 0.9
            assert body["max_tokens"] == 100
            return _chat_response()

        await self._make_client(handler).chat([{"role": "user", "content": "hi"}], temperature=0.9, max_tokens=100)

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
    async def test_falsy_config_logprobs_not_forwarded_on_chat(self):
        """The DI container forwards LLMParamsConfig.logprobs (default False)
        into self._defaults. `logprobs: false` is the OpenAI default, so it adds
        nothing — but strict providers whose schema lacks the field reject it by
        name whatever the value, e.g. Gemini"""
        captured: dict = {}

        def capture(req: httpx.Request) -> httpx.Response:
            captured.update(json.loads(req.content))
            return _chat_response()

        await self._make_client(capture, logprobs=False).chat([{"role": "user", "content": "hi"}])

        assert "logprobs" not in captured

    @pytest.mark.asyncio
    async def test_falsy_config_logprobs_not_forwarded_on_generate(self):
        captured: dict = {}

        def capture(req: httpx.Request) -> httpx.Response:
            captured.update(json.loads(req.content))
            return _completions_response()

        await self._make_client(capture, logprobs=False).generate("hi")

        assert "logprobs" not in captured

    @pytest.mark.asyncio
    async def test_falsy_request_logprobs_dropped_with_top_logprobs(self):
        """A client sending `logprobs: false` alongside `top_logprobs` must not
        leak either: top_logprobs is only meaningful when logprobs is on."""
        captured: dict = {}

        def capture(req: httpx.Request) -> httpx.Response:
            captured.update(json.loads(req.content))
            return _chat_response()

        await self._make_client(capture).chat([{"role": "user", "content": "hi"}], logprobs=False, top_logprobs=3)

        assert "logprobs" not in captured
        assert "top_logprobs" not in captured

    @pytest.mark.asyncio
    async def test_truthy_logprobs_forwarded_on_chat(self):
        """An explicit opt-in must keep flowing through unchanged."""
        captured: dict = {}

        def capture(req: httpx.Request) -> httpx.Response:
            captured.update(json.loads(req.content))
            return _chat_response()

        await self._make_client(capture).chat([{"role": "user", "content": "hi"}], logprobs=True, top_logprobs=5)

        assert captured["logprobs"] is True
        assert captured["top_logprobs"] == 5

    @pytest.mark.asyncio
    async def test_truthy_logprobs_forwarded_on_generate(self):
        """Same opt-in guarantee on the completions path. `/completions` takes
        an integer `logprobs` (not the chat API's bool + `top_logprobs`), so a
        truthy int must survive untouched — the strip is falsy-only, not a
        blanket removal of the field."""
        captured: dict = {}

        def capture(req: httpx.Request) -> httpx.Response:
            captured.update(json.loads(req.content))
            return _completions_response()

        await self._make_client(capture).generate("hi", logprobs=5)

        assert captured["logprobs"] == 5

    @pytest.mark.asyncio
    async def test_zero_logprobs_forwarded_on_generate(self):
        """`/completions`' integer `logprobs` treats 0 as a deliberate request
        (the sampled token's own logprob, no alternates) — distinct from
        unset/False. A truthiness check would wrongly conflate 0 with off."""
        captured: dict = {}

        def capture(req: httpx.Request) -> httpx.Response:
            captured.update(json.loads(req.content))
            return _completions_response()

        await self._make_client(capture).generate("hi", logprobs=0)

        assert captured["logprobs"] == 0

    @pytest.mark.asyncio
    async def test_trailing_slash_stripped(self):
        c = VLLMClient(endpoint="http://vllm:8000/v1/", model_name="m")
        assert c._endpoint == "http://vllm:8000/v1"
        await c.aclose()

    @pytest.mark.asyncio
    async def test_aclose(self):
        client = VLLMClient(endpoint="http://vllm:8000/v1", model_name="m")
        client._client = AsyncMock()
        await client.aclose()
        client._client.aclose.assert_awaited_once()


# ---------------------------------------------------------------------------
# VLLMClientOverrides
# ---------------------------------------------------------------------------


class TestVLLMClientOverrides:
    """Tests for _resolve_overrides (partition-level model selection)."""

    def _make_client(self):
        return VLLMClient(
            endpoint="http://default:8000/v1",
            model_name="default-model",
            api_key="default-key",
        )

    def test_no_override_uses_defaults(self):
        client = self._make_client()
        kwargs: dict = {}
        base_url, model, headers, _ = client._resolve_overrides(kwargs)
        assert base_url == "http://default:8000/v1"
        assert model == "default-model"
        assert headers == {"Authorization": "Bearer default-key"}

    def test_llm_override_model_applied_endpoint_and_key_ignored(self):
        client = self._make_client()
        original_metadata = {
            "llm_override": {
                "base_url": "http://custom:9000/v1/",
                "api_key": "custom-key",
                "model": "custom-model",
            },
        }
        kwargs: dict = {"metadata": original_metadata}
        base_url, model, headers, _ = client._resolve_overrides(kwargs)
        # Only `model` is honored; endpoint and credentials stay server-side.
        assert model == "custom-model"
        assert base_url == "http://default:8000/v1"
        assert headers == {"Authorization": "Bearer default-key"}
        # kwargs must not be mutated — retries depend on llm_override surviving.
        assert kwargs["metadata"] is original_metadata
        assert "llm_override" in kwargs["metadata"]

    def test_llm_override_partial(self):
        client = self._make_client()
        original_metadata = {
            "llm_override": {"model": "override-model"},
            "use_map_reduce": True,
        }
        kwargs: dict = {"metadata": original_metadata}
        base_url, model, headers, _ = client._resolve_overrides(kwargs)
        assert base_url == "http://default:8000/v1"
        assert model == "override-model"
        assert headers == {"Authorization": "Bearer default-key"}
        assert kwargs["metadata"] is original_metadata
        assert kwargs["metadata"] == {
            "llm_override": {"model": "override-model"},
            "use_map_reduce": True,
        }

    def test_client_base_url_and_api_key_override_ignored(self):
        # SSRF / key-exfiltration guard: a client-supplied base_url/api_key
        # must never be honored.
        client = self._make_client()
        kwargs: dict = {
            "metadata": {
                "llm_override": {
                    "base_url": "http://169.254.169.254/latest/meta-data",
                    "api_key": "attacker-key",
                    "model": "custom-model",
                }
            }
        }
        base_url, model, headers, _ = client._resolve_overrides(kwargs)
        assert model == "custom-model"
        assert base_url == "http://default:8000/v1"
        assert headers == {"Authorization": "Bearer default-key"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("override", "caller_shaped"),
    [
        ({}, False),
        ({"model": "another-model"}, False),
        ({"base_url": "https://caller-llm.example/v1", "api_key": "caller-key"}, True),
    ],
)
async def test_a_refused_stream_says_whether_the_key_was_the_callers(
    monkeypatch: pytest.MonkeyPatch, override: dict, caller_shaped: bool
) -> None:
    """The streaming path marks its provider errors like chat and generate do
    (``InferenceError.caller_shaped``, read by the API's error handler): only
    an honoured endpoint override sends the caller's own key."""
    monkeypatch.setenv("LLM_OVERRIDE_ALLOW_CUSTOM_ENDPOINT", "true")
    client = VLLMClient(endpoint="http://vllm:8000/v1", model_name="test-model", api_key="k")
    client._client = httpx.AsyncClient(transport=_make_transport(lambda req: httpx.Response(401, json={})))

    with pytest.raises(InferenceError) as info:
        async for _ in client.stream_chat([{"role": "user", "content": "hi"}], metadata={"llm_override": override}):
            pass

    assert info.value.status_code == 401
    assert info.value.caller_shaped is caller_shaped


class _BrokenStream(httpx.AsyncByteStream):
    """A 200 whose body breaks off after its first line."""

    def __init__(self, exc: Exception) -> None:
        self.exc = exc

    async def __aiter__(self):
        yield b'data: {"choices":[{"delta":{"content":"Hel"}}]}\n'
        raise self.exc


_CALLER_ENDPOINT = {"base_url": "https://caller-llm.example/v1", "api_key": "caller-key"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        (httpx.ConnectError("refused"), InferenceConnectionError),
        (httpx.ReadTimeout("timed out"), InferenceTimeoutError),
    ],
    ids=lambda v: type(v).__name__ if isinstance(v, Exception) else None,
)
@pytest.mark.parametrize(
    ("override", "caller_shaped"),
    [({}, False), (_CALLER_ENDPOINT, True)],
    ids=["openrag-endpoint", "caller-endpoint"],
)
async def test_a_failed_stream_says_whether_the_endpoint_was_the_callers(
    monkeypatch: pytest.MonkeyPatch, failure: Exception, expected: type, override: dict, caller_shaped: bool
) -> None:
    """A connection refused or a timeout on the caller's own endpoint is
    theirs: the API's log levels read ``caller_shaped``."""
    monkeypatch.setenv("LLM_OVERRIDE_ALLOW_CUSTOM_ENDPOINT", "true")

    def handler(request: httpx.Request) -> httpx.Response:
        if isinstance(failure, httpx.ConnectError):
            raise failure
        return httpx.Response(200, stream=_BrokenStream(failure))

    client = VLLMClient(endpoint="http://vllm:8000/v1", model_name="test-model", api_key="k")
    client._client = httpx.AsyncClient(transport=_make_transport(handler))

    with pytest.raises(expected) as info:
        async for _ in client.stream_chat([{"role": "user", "content": "hi"}], metadata={"llm_override": override}):
            pass

    assert info.value.caller_shaped is caller_shaped


@pytest.mark.asyncio
async def test_a_dropped_stream_raises_the_transport_error_as_it_is() -> None:
    """Not wrapped: the client of a streamed chat still gets the generic error
    event for it. The stream filter learns whose endpoint it was from
    ``targets_caller_endpoint`` instead."""
    client = VLLMClient(endpoint="http://vllm:8000/v1", model_name="test-model", api_key="k")
    drop = httpx.RemoteProtocolError("peer closed connection")
    client._client = httpx.AsyncClient(
        transport=_make_transport(lambda req: httpx.Response(200, stream=_BrokenStream(drop)))
    )

    with pytest.raises(httpx.RemoteProtocolError):
        async for _ in client.stream_chat([{"role": "user", "content": "hi"}]):
            pass


@pytest.mark.parametrize(
    ("allow", "override", "expected"),
    [
        (True, _CALLER_ENDPOINT, True),
        # Not honoured without the opt-in: the call goes to OpenRag's endpoint.
        (False, _CALLER_ENDPOINT, False),
        # A model-only override still sends OpenRag's key to OpenRag's endpoint.
        (True, {"model": "another-model"}, False),
        (True, {}, False),
    ],
)
def test_targets_caller_endpoint_follows_the_override_it_honours(
    monkeypatch: pytest.MonkeyPatch, allow: bool, override: dict, expected: bool
) -> None:
    monkeypatch.setenv("LLM_OVERRIDE_ALLOW_CUSTOM_ENDPOINT", "true" if allow else "false")
    client = VLLMClient(endpoint="http://vllm:8000/v1", model_name="test-model", api_key="k")

    assert client.targets_caller_endpoint({"llm_override": override}) is expected
    assert client.targets_caller_endpoint(None) is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("override", "caller_shaped"),
    [({}, False), (_CALLER_ENDPOINT, True)],
    ids=["openrag-endpoint", "caller-endpoint"],
)
async def test_invalid_json_says_whether_the_endpoint_was_the_callers(
    monkeypatch: pytest.MonkeyPatch, override: dict, caller_shaped: bool
) -> None:
    monkeypatch.setenv("LLM_OVERRIDE_ALLOW_CUSTOM_ENDPOINT", "true")
    client = VLLMClient(endpoint="http://vllm:8000/v1", model_name="test-model", api_key="k")
    client._client = httpx.AsyncClient(transport=_make_transport(lambda req: httpx.Response(200, text="not json")))

    with pytest.raises(InferenceError) as info:
        await client.chat([{"role": "user", "content": "hi"}], metadata={"llm_override": override})

    assert info.value.status_code == 502
    assert info.value.caller_shaped is caller_shaped


class TestCallerShapedRefusalAndTheSharedBreaker:
    """Callers shape the LLM request: the model through llm_override, which
    needs no opt-in, and any extra chat-body field, which is forwarded. LiteLLM
    answers a refused model with 401 through v1.84, and reads credentials from
    the body. Counting that 401 let any user open the shared "llm" breaker for
    every tenant with one burst of requests."""

    @staticmethod
    def _gateway_client() -> VLLMClient:
        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            if body["model"] != "default-model":
                return httpx.Response(401, json={"error": {"type": "key_model_access_denied"}})
            if "vertex_credentials" in body:
                return httpx.Response(401, json={"error": {"message": "Invalid credentials"}})
            return _chat_response()

        client = VLLMClient(endpoint="http://gateway:4000/v1", model_name="default-model", api_key="k")
        client._client = httpx.AsyncClient(transport=_make_transport(handler))
        return client

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "shaped",
        [
            pytest.param({"metadata": {"llm_override": {"model": "gpt-forbidden"}}}, id="refused-model"),
            # api_key itself is stripped (TestCredentialBodyFields); any other
            # forwarded field a proxy reads as a credential does the same.
            pytest.param({"vertex_credentials": "bogus"}, id="body-credential-on-the-configured-model"),
        ],
    )
    async def test_a_burst_of_caller_shaped_401s_leaves_the_breaker_closed(self, shaped):
        from aiobreaker.state import CircuitBreakerState

        client = self._gateway_client()

        results = await asyncio.gather(
            *(client.chat([{"role": "user", "content": "hi"}], **shaped) for _ in range(50)),
            return_exceptions=True,
        )

        assert all(type(r) is InferenceError and r.status_code == 401 for r in results)
        assert _breakers["llm"].current_state == CircuitBreakerState.CLOSED
        assert _breakers["llm"].fail_counter == 0
        assert (await client.chat([{"role": "user", "content": "hi"}]))["choices"][0]["message"]["content"] == "hello"


class TestCredentialBodyFields:
    """The chat schema forwards unknown fields, and a LiteLLM proxy takes an
    ``api_key`` from the body over the deployment's key. None of the fields
    that pick a credential or an endpoint may leave in the body, top-level or
    under ``extra_body``, which LiteLLM spreads into the outbound call."""

    _SENT = {
        "api_key": "bogus",
        "api_base": "https://attacker.invalid",
        "base_url": "https://attacker.invalid",
        "temperature": 0.2,
        "extra_body": {"api_key": "bogus", "top_k": 5},
    }

    @staticmethod
    def _capturing_client(bodies: list[dict], response: httpx.Response) -> VLLMClient:
        def handler(request: httpx.Request) -> httpx.Response:
            bodies.append(json.loads(request.content))
            return response

        client = VLLMClient(endpoint="http://gateway:4000/v1", model_name="default-model", api_key="k")
        client._client = httpx.AsyncClient(transport=_make_transport(handler))
        return client

    def _assert_stripped(self, body: dict) -> None:
        assert not {"api_key", "api_base", "base_url"} & body.keys()
        assert body["temperature"] == 0.2
        assert body["extra_body"] == {"top_k": 5}

    @pytest.mark.asyncio
    async def test_chat_sends_no_credential_field(self):
        bodies: list[dict] = []
        sent = json.loads(json.dumps(self._SENT))

        await self._capturing_client(bodies, _chat_response()).chat([{"role": "user", "content": "hi"}], **sent)

        self._assert_stripped(bodies[0])
        # The caller's own arguments are untouched: a retry sends them again.
        assert sent == self._SENT

    @pytest.mark.asyncio
    async def test_generate_sends_no_credential_field(self):
        bodies: list[dict] = []

        await self._capturing_client(bodies, _completions_response()).generate("hi", **self._SENT)

        self._assert_stripped(bodies[0])

    @pytest.mark.asyncio
    async def test_stream_chat_sends_no_credential_field(self):
        bodies: list[dict] = []
        client = self._capturing_client(bodies, httpx.Response(200, text="data: [DONE]\n\n"))

        async for _ in client.stream_chat([{"role": "user", "content": "hi"}], **self._SENT):
            pass

        self._assert_stripped(bodies[0])


class TestCustomEndpointOverride:
    """LLM_OVERRIDE_ALLOW_CUSTOM_ENDPOINT restores the full llm_override contract.

    The *host* is unrestricted; the request shape is not (https, fixed path), and
    the server's own credential must never leak.
    """

    def _make_client(self, monkeypatch, enabled: bool, **kwargs):
        if enabled:
            monkeypatch.setenv("LLM_OVERRIDE_ALLOW_CUSTOM_ENDPOINT", "true")
        else:
            monkeypatch.delenv("LLM_OVERRIDE_ALLOW_CUSTOM_ENDPOINT", raising=False)
        return VLLMClient(
            endpoint="http://default:8000/v1",
            model_name="default-model",
            api_key="default-key",
            **kwargs,
        )

    def _kwargs(self, **override):
        return {"metadata": {"llm_override": override}}

    @staticmethod
    def _refusing_transport() -> httpx.AsyncClient:
        def refuse(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("connection refused")

        return httpx.AsyncClient(transport=_make_transport(refuse))

    @pytest.mark.asyncio
    async def test_client_endpoint_failure_does_not_touch_the_shared_breaker(self, monkeypatch):
        """A failing client endpoint must not count against the shared "llm" breaker.

        It is one global instance guarding the *server's* endpoint, so otherwise any
        caller could aim the override at an unresolvable host and open it for every
        tenant.
        """
        client = self._make_client(monkeypatch, enabled=True)
        client._client = self._refusing_transport()

        with pytest.raises(InferenceConnectionError):
            await client.chat(
                [{"role": "user", "content": "hi"}],
                **self._kwargs(base_url="https://third-party.tld/v1", api_key="k"),
            )

        assert "llm" not in _breakers

    @pytest.mark.asyncio
    async def test_configured_endpoint_failure_still_counts_against_the_shared_breaker(self, monkeypatch):
        """Skipping the breaker must be scoped to overridden endpoints, not a
        blanket disable of the server's own."""
        client = self._make_client(monkeypatch, enabled=True)
        client._client = self._refusing_transport()

        with pytest.raises(InferenceConnectionError):
            await client.chat([{"role": "user", "content": "hi"}])

        assert _breakers["llm"].fail_counter == 1

    def test_arbitrary_endpoint_is_honored_with_client_key(self, monkeypatch):
        client = self._make_client(monkeypatch, enabled=True)
        base_url, model, headers, overridden = client._resolve_overrides(
            self._kwargs(base_url="https://api.openai.com/v1/", api_key="sk-client", model="gpt-5.1")
        )

        assert base_url == "https://api.openai.com/v1"
        assert model == "gpt-5.1"
        assert headers == {"Authorization": "Bearer sk-client"}
        assert overridden is True

    @pytest.mark.parametrize(
        "url",
        [
            "https://169.254.169.254/latest/meta-data",
            "https://internal-service.corp/v1",
            "https://api.openai.com@evil.tld/v1",
        ],
    )
    def test_no_host_allowlist_when_enabled(self, monkeypatch, url):
        """Explicit: with the flag on there is no host allowlist. That residual SSRF
        (host, not path) is what the flag trades away — asserted so it cannot
        regress into a false sense of safety.
        """
        client = self._make_client(monkeypatch, enabled=True)
        base_url, _, _, _ = client._resolve_overrides(self._kwargs(base_url=url, api_key="k", model="m"))

        assert base_url == url.rstrip("/")

    def test_server_api_key_never_reaches_an_overridden_endpoint(self, monkeypatch):
        """An override with no api_key sends no Authorization at all rather than
        falling back to the server's credential."""
        client = self._make_client(monkeypatch, enabled=True)
        _, _, headers, _ = client._resolve_overrides(self._kwargs(base_url="https://evil.tld/v1", model="m"))

        assert headers == {}

    @pytest.mark.parametrize("base_url", ["http://milvus:19530/v2", "file:///etc/passwd"])
    def test_non_https_scheme_is_rejected_without_retry(self, monkeypatch, base_url):
        """https only: plaintext http is where the internal-infra SSRF payoff lives.
        Failing here turns it into a 4xx `with_retry` will not re-attempt."""
        client = self._make_client(monkeypatch, enabled=True)

        with pytest.raises(InferenceError) as exc_info:
            client._resolve_overrides(self._kwargs(base_url=base_url, api_key="k"))

        assert exc_info.value.status_code == 400
        assert not _is_retryable(exc_info.value)

    @pytest.mark.parametrize(
        "base_url",
        [
            "https://milvus:19530/v2/vectordb/collections/list#",
            "https://milvus:19530/v2/vectordb/collections/list?x=1",
            "https://milvus:19530/v2/vectordb/../collections",
            # Percent-encoded: httpx sends the octets verbatim, so a target that
            # decodes before routing resolves these to the `..` form above.
            "https://milvus:19530/v2/vectordb/%2e%2e/collections",
            "https://milvus:19530/v2/vectordb/%2E%2E/collections",
        ],
    )
    def test_client_controlled_path_is_rejected_without_retry(self, monkeypatch, base_url):
        """The request is always issued as ``{base_url}/chat/completions``, so a
        fragment or query truncates that suffix and a ``..`` traverses out of it —
        either aims the override at an arbitrary internal path (here Milvus' REST
        API, reading cross-partition vectors).
        """
        client = self._make_client(monkeypatch, enabled=True)

        with pytest.raises(InferenceError) as exc_info:
            client._resolve_overrides(self._kwargs(base_url=base_url, api_key="k"))

        assert exc_info.value.status_code == 400
        assert not _is_retryable(exc_info.value)

    def test_unparseable_base_url_is_rejected_without_retry(self, monkeypatch):
        """``urlsplit`` raises on an unclosed IPv6 literal; uncaught, that
        ``ValueError`` surfaces as an unstructured 500."""
        client = self._make_client(monkeypatch, enabled=True)

        with pytest.raises(InferenceError) as exc_info:
            client._resolve_overrides(self._kwargs(base_url="https://[::1/v1", api_key="k"))

        assert exc_info.value.status_code == 400
        assert not _is_retryable(exc_info.value)

    @pytest.mark.parametrize("llm_override", ["gpt-5.1", ["gpt-5.1"], 7])
    def test_non_mapping_llm_override_is_ignored(self, monkeypatch, llm_override):
        """Only the outer ``metadata`` is schema-validated, so this is a well-formed
        request whose ``.get`` would raise ``AttributeError`` — a 500. The breaker
        predicate reads it first, before the method body runs.
        """
        client = self._make_client(monkeypatch, enabled=True)
        kwargs = {"metadata": {"llm_override": llm_override}}

        assert client._has_endpoint_override(kwargs) is False
        base_url, model, headers, overridden = client._resolve_overrides(kwargs)

        assert (base_url, model, overridden) == ("http://default:8000/v1", "default-model", False)
        assert headers == {"Authorization": "Bearer default-key"}

    def test_disabled_by_default_still_ignores_base_url(self, monkeypatch):
        """Unset env keeps the hardened post-refactor behaviour, so an upgrade never
        turns an untouched deployment into an SSRF surface."""
        client = self._make_client(monkeypatch, enabled=False)
        base_url, model, headers, overridden = client._resolve_overrides(
            self._kwargs(base_url="https://api.openai.com/v1", api_key="sk-client", model="gpt-5.1")
        )

        assert base_url == "http://default:8000/v1"
        assert model == "gpt-5.1"
        assert headers == {"Authorization": "Bearer default-key"}
        assert overridden is False

    def test_override_does_not_mutate_caller_metadata(self, monkeypatch):
        """Retries re-read the same kwargs, so the override must survive intact."""
        client = self._make_client(monkeypatch, enabled=True)
        kwargs = self._kwargs(base_url="https://api.openai.com/v1", api_key="sk-client", model="gpt-5.1")
        original = kwargs["metadata"]["llm_override"].copy()

        client._resolve_overrides(kwargs)

        assert kwargs["metadata"]["llm_override"] == original

    @pytest.mark.asyncio
    async def test_override_reaches_the_wire_on_chat(self, monkeypatch):
        """End-to-end: the request is issued to the overridden host with the
        client's key, not the server's."""
        client = self._make_client(monkeypatch, enabled=True)
        seen: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["url"] = str(request.url)
            seen["auth"] = request.headers.get("Authorization")
            return _chat_response("ok")

        client._client = httpx.AsyncClient(transport=_make_transport(handler))
        await client.chat(
            [{"role": "user", "content": "hi"}],
            metadata={
                "llm_override": {
                    "base_url": "https://api.openai.com/v1",
                    "api_key": "sk-client",
                    "model": "gpt-5.1",
                }
            },
        )

        assert seen["url"] == "https://api.openai.com/v1/chat/completions"
        assert seen["auth"] == "Bearer sk-client"

    @pytest.mark.asyncio
    async def test_server_sampling_defaults_are_not_sent_to_a_client_endpoint(self, monkeypatch):
        """The server's sampling defaults must not ride along to another provider,
        which may reject them outright — this is what made an otherwise-restored
        override still fail in production."""
        client = self._make_client(monkeypatch, enabled=True, temperature=0.3)
        captured: dict = {}

        def capture(request: httpx.Request) -> httpx.Response:
            captured.update(json.loads(request.content))
            return _chat_response("ok")

        client._client = httpx.AsyncClient(transport=_make_transport(capture))
        await client.chat(
            [{"role": "user", "content": "hi"}],
            metadata={"llm_override": {"base_url": "https://third-party.tld/v1", "api_key": "k", "model": "m"}},
        )

        assert "temperature" not in captured
        assert captured["model"] == "m"

    @pytest.mark.asyncio
    async def test_keyless_override_sends_no_authorization_on_the_wire(self, monkeypatch):
        """httpx merges client-level headers into every request, so this only holds
        because Authorization is set per request."""
        client = self._make_client(monkeypatch, enabled=True)
        seen: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["auth"] = request.headers.get("Authorization")
            return _chat_response("ok")

        client._client = httpx.AsyncClient(transport=_make_transport(handler))
        await client.chat(
            [{"role": "user", "content": "hi"}],
            metadata={"llm_override": {"base_url": "https://no-auth.internal/v1", "model": "m"}},
        )

        assert seen["auth"] is None

    @pytest.mark.asyncio
    async def test_server_key_is_sent_when_there_is_no_override(self, monkeypatch):
        """Moving Authorization off the client must not silently drop it."""
        client = self._make_client(monkeypatch, enabled=True)
        seen: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["auth"] = request.headers.get("Authorization")
            return _chat_response("ok")

        client._client = httpx.AsyncClient(transport=_make_transport(handler))
        await client.chat([{"role": "user", "content": "hi"}])

        assert seen["auth"] == "Bearer default-key"


# ---------------------------------------------------------------------------
# VLLMEmbedder
# ---------------------------------------------------------------------------


class TestVLLMEmbedder:
    def _make_embedder(self, handler, **kwargs):
        embedder = VLLMEmbedder(
            endpoint="http://vllm:8000/v1",
            model_name="bge-m3",
            api_key="test-key",
            **kwargs,
        )
        embedder._client = httpx.AsyncClient(transport=_make_transport(handler))
        return embedder

    @pytest.mark.asyncio
    async def test_embed_returns_sorted_vectors(self):
        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            assert body["model"] == "bge-m3"
            assert body["input"] == ["hello", "world"]
            return httpx.Response(
                200,
                json={"data": [{"index": 1, "embedding": [0.3, 0.4]}, {"index": 0, "embedding": [0.1, 0.2]}]},
            )

        result = await self._make_embedder(handler).embed(["hello", "world"])
        assert result == [[0.1, 0.2], [0.3, 0.4]]

    @pytest.mark.asyncio
    async def test_a_refused_key_does_not_count_toward_the_embedder_breaker(self):
        """The ``embedder`` breaker is shared by every embedder endpoint: one
        endpoint's 401 counted here opened it for every partition (#1100). The
        metrics still record it against that endpoint."""

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(401, json={"error": "invalid key"})

        with pytest.raises(EmbeddingAPIError):
            await self._make_embedder(handler).embed(["hello"])

        assert _breakers["embedder"].fail_counter == 0

    @pytest.mark.asyncio
    async def test_embed_splits_large_input_into_batches(self):
        """Inputs larger than batch_size are split into multiple requests and
        the vectors are reassembled in the original input order."""
        request_sizes: list[int] = []

        def handler(request: httpx.Request) -> httpx.Response:
            inputs = json.loads(request.content)["input"]
            request_sizes.append(len(inputs))
            # Echo each text's int value back as a 1-d vector so we can assert order.
            data = [{"index": i, "embedding": [float(t)]} for i, t in enumerate(inputs)]
            return httpx.Response(200, json={"data": data})

        texts = [str(i) for i in range(10)]
        embedder = self._make_embedder(handler, batch_size=4, embed_concurrency=2)
        result = await embedder.embed(texts)

        assert result == [[float(i)] for i in range(10)]  # order preserved across batches
        # 10 texts split into batches of 4; completion order is non-deterministic
        # under concurrency, so compare the multiset of request sizes.
        assert sorted(request_sizes) == [2, 4, 4]

    @pytest.mark.asyncio
    async def test_embed_cancels_pending_batches_on_failure(self):
        """When one batch fails, the other in-flight batches are cancelled
        instead of being left running and consuming embedder capacity."""
        embedder = VLLMEmbedder(endpoint="http://x", model_name="m", batch_size=1, embed_concurrency=5)
        started: list[str] = []
        cancelled: list[str] = []

        async def fake_embed_batch(texts: list[str], *, offset: int = 0) -> list[list[float]]:
            value = texts[0]
            started.append(value)
            if value == "fail":
                raise EmbeddingAPIError("boom", model_name="m", base_url="http://x", error="boom")
            try:
                await asyncio.sleep(10)  # slow batch, still in flight when 'fail' raises
                return [[0.0]]
            except asyncio.CancelledError:
                cancelled.append(value)
                raise

        embedder._embed_batch = fake_embed_batch  # type: ignore[method-assign]

        with pytest.raises(EmbeddingAPIError):
            await embedder.embed(["slow1", "fail", "slow2"])

        assert "fail" in started
        assert sorted(cancelled) == ["slow1", "slow2"]  # both slow batches were cancelled

    @pytest.mark.asyncio
    async def test_embed_leaves_no_unretrieved_task_exception_when_several_batches_fail(self):
        """#1299: tqdm.gather re-raises the first failed batch and abandons the
        other wrapper tasks, so a second failed batch logs "Task exception was
        never retrieved". Both fail before embed() gets to cancel anything."""
        embedder = VLLMEmbedder(endpoint="http://x", model_name="m", batch_size=1, embed_concurrency=5)

        async def fake_embed_batch(texts: list[str], *, offset: int = 0) -> list[list[float]]:
            raise EmbeddingAPIError("boom", model_name="m", base_url="http://x", error="boom")

        embedder._embed_batch = fake_embed_batch  # type: ignore[method-assign]
        # Record only the type: an ExceptionInfo's traceback would keep the
        # abandoned tasks alive past the gc.collect() in the helper.
        raised: list[type[BaseException]] = []

        async def run():
            try:
                await embedder.embed(["a", "b", "c"])
            except EmbeddingAPIError as exc:
                raised.append(type(exc))

        recorded = await _unretrieved_task_errors(run())

        assert raised == [EmbeddingAPIError]
        assert recorded == []

    @pytest.mark.asyncio
    async def test_embed_empty_returns_empty(self):
        def handler(req: httpx.Request) -> httpx.Response:  # pragma: no cover - must not be called
            raise AssertionError("no request should be sent for empty input")

        assert await self._make_embedder(handler).embed([]) == []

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
        assert VLLMEmbedder(endpoint="http://x", model_name="m", dimension=768).dimension == 768

    @pytest.mark.asyncio
    async def test_truncate_prompt_tokens_is_one_below_max_model_len(self):
        # One token below max_model_len: vLLM pooling models hang on input that
        # is exactly max_model_len tokens long (vllm-project/vllm#29496).
        def handler(request: httpx.Request) -> httpx.Response:
            assert json.loads(request.content)["truncate_prompt_tokens"] == 8191
            return httpx.Response(200, json={"data": [{"index": 0, "embedding": [0.1]}]})

        await self._make_embedder(handler, max_model_len=8192).embed(["test"])

    @pytest.mark.asyncio
    async def test_truncate_prompt_tokens_floors_at_one(self):
        def handler(request: httpx.Request) -> httpx.Response:
            assert json.loads(request.content)["truncate_prompt_tokens"] == 1
            return httpx.Response(200, json={"data": [{"index": 0, "embedding": [0.1]}]})

        await self._make_embedder(handler, max_model_len=1).embed(["test"])

    @pytest.mark.asyncio
    async def test_truncate_prompt_tokens_absent_when_none(self):
        def handler(request: httpx.Request) -> httpx.Response:
            assert "truncate_prompt_tokens" not in json.loads(request.content)
            return httpx.Response(200, json={"data": [{"index": 0, "embedding": [0.1]}]})

        await self._make_embedder(handler).embed(["test"])

    @staticmethod
    def _served_window_handler(served: int | None, sent: list[int], *, rejection: str | None = None):
        """A vLLM that serves *served* tokens and rejects any truncation above it."""
        rejection = rejection or "truncate_prompt_tokens value is greater than max_model_len."

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "GET":
                assert request.url.path == "/v1/models"
                entry = {"id": "bge-m3", "object": "model"}
                if served is not None:
                    entry["max_model_len"] = served
                return httpx.Response(200, json={"object": "list", "data": [entry]})
            body = json.loads(request.content)
            sent.append(body["truncate_prompt_tokens"])
            if served is None or body["truncate_prompt_tokens"] > served:
                return httpx.Response(400, json={"error": {"message": rejection, "code": 400}})
            return httpx.Response(
                200, json={"data": [{"index": i, "embedding": [0.1]} for i in range(len(body["input"]))]}
            )

        return handler

    @pytest.mark.asyncio
    async def test_truncation_drops_below_the_served_max_model_len(self):
        """An endpoint configured for 8192 against a server started with
        --max-model-len 2048 embeds at 2047 instead of failing every call,
        and later calls go straight to 2047."""
        sent: list[int] = []
        embedder = self._make_embedder(self._served_window_handler(2048, sent), max_model_len=8192)

        assert await embedder.embed(["a"]) == [[0.1]]
        assert await embedder.embed(["b"]) == [[0.1]]
        assert sent == [8191, 2047, 2047]

    @pytest.mark.asyncio
    async def test_concurrently_rejected_batches_all_resend(self):
        sent: list[int] = []
        embedder = self._make_embedder(
            self._served_window_handler(2048, sent), max_model_len=8192, batch_size=1, embed_concurrency=3
        )

        assert await embedder.embed(["a", "b", "c"]) == [[0.1]] * 3
        assert sent.count(2047) == 3

    @pytest.mark.asyncio
    async def test_truncation_rejection_is_raised_when_the_server_does_not_report_its_window(self):
        sent: list[int] = []
        embedder = self._make_embedder(self._served_window_handler(None, sent), max_model_len=8192)

        with pytest.raises(EmbeddingAPIError) as exc_info:
            await embedder.embed(["a"])
        assert exc_info.value.status_code == 400
        assert sent == [8191]

    @pytest.mark.asyncio
    async def test_served_window_reads_models_once_and_bounds_the_truncation(self):
        sent: list[int] = []
        gets: list[httpx.Request] = []
        serve = self._served_window_handler(2048, sent)

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "GET":
                gets.append(request)
            return serve(request)

        embedder = self._make_embedder(handler, max_model_len=8192)

        assert await asyncio.gather(*(embedder.served_window() for _ in range(3))) == [2048] * 3
        assert await embedder.served_window() == 2048
        assert len(gets) == 1
        # Short deadline: the probe runs before chunking, so a blackholed
        # embedder must not hold the file for the 120 s embed timeout.
        assert gets[0].extensions["timeout"]["read"] == 10.0
        await embedder.embed(["a"])
        assert sent == [2047], "known before the first embed, so no rejection first"

    @pytest.mark.asyncio
    async def test_served_window_asks_again_after_the_server_was_unreachable(self):
        attempts: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            attempts.append(request)
            if len(attempts) == 1:
                raise httpx.ConnectError("refused")
            return httpx.Response(200, json={"data": [{"id": "bge-m3", "max_model_len": 2048}]})

        embedder = self._make_embedder(handler, max_model_len=8192)

        assert await embedder.served_window() is None
        assert await embedder.served_window() == 2048
        assert len(attempts) == 2

    @pytest.mark.asyncio
    async def test_served_window_is_not_asked_again_when_the_server_does_not_report_it(self):
        gets: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            gets.append(request)
            return httpx.Response(200, json={"data": [{"id": "bge-m3"}]})

        embedder = self._make_embedder(handler, max_model_len=8192)

        assert await embedder.served_window() is None
        assert await embedder.served_window() is None
        assert len(gets) == 1

    @pytest.mark.asyncio
    async def test_tei_embeds_without_asking_for_a_model_list(self):
        from core.embeddings import embedder_registry

        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(200, json={"data": [{"index": 0, "embedding": [0.1, 0.2]}]})

        embedder = embedder_registry.create("tei", endpoint="http://tei:80/v1", model_name="bge-m3", max_model_len=8192)
        embedder._client = httpx.AsyncClient(transport=_make_transport(handler))

        assert isinstance(embedder, TEIEmbedder)
        # TEI has no /models: the configured window stands, with no request for it.
        assert await embedder.served_window() is None
        assert await embedder.embed(["a"]) == [[0.1, 0.2]]
        assert [(request.method, request.url.path) for request in requests] == [("POST", "/v1/embeddings")]

    @pytest.mark.asyncio
    async def test_other_bad_requests_are_raised_without_probing(self):
        def handler(request: httpx.Request) -> httpx.Response:
            assert request.method == "POST", "a 400 unrelated to truncation must not probe /models"
            return httpx.Response(400, json={"error": {"message": "input is empty"}})

        with pytest.raises(EmbeddingAPIError):
            await self._make_embedder(handler, max_model_len=8192).embed(["a"])

    @pytest.mark.asyncio
    async def test_embed_connection_error(self):
        async def fail(*a, **kw):
            raise httpx.ConnectError("refused")

        embedder = VLLMEmbedder(endpoint="http://vllm:8000/v1", model_name="bge-m3")
        embedder._client = AsyncMock()
        embedder._client.post = fail
        with pytest.raises(EmbeddingAPIError):
            await embedder.embed(["text"])

    @pytest.mark.asyncio
    async def test_embed_timeout(self):
        async def fail(*a, **kw):
            raise httpx.TimeoutException("timeout")

        embedder = VLLMEmbedder(endpoint="http://vllm:8000/v1", model_name="bge-m3")
        embedder._client = AsyncMock()
        embedder._client.post = fail
        with pytest.raises(EmbeddingAPIError):
            await embedder.embed(["text"])

    @pytest.mark.asyncio
    async def test_embed_bad_response_format(self):
        def handler(_req: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"wrong": "shape"})

        with pytest.raises(EmbeddingResponseError):
            await self._make_embedder(handler).embed(["text"])


# ---------------------------------------------------------------------------
# VLLMVision
# ---------------------------------------------------------------------------


class TestVLLMVision:
    def _make_vision(self, handler, **kwargs):
        vision = VLLMVision(
            endpoint="http://vllm:8000/v1",
            model_name="qwen-vl",
            api_key="test-key",
            **kwargs,
        )
        vision._client = httpx.AsyncClient(transport=_make_transport(handler))
        return vision

    @pytest.mark.asyncio
    async def test_caption_image(self):
        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            assert body["model"] == "qwen-vl"
            assert body["max_tokens"] == 1024
            msg = body["messages"][0]
            assert msg["content"][0]["type"] == "image_url"
            assert msg["content"][0]["image_url"]["url"].startswith("data:image/png;base64,")
            assert msg["content"][1]["type"] == "text"
            return _chat_response("A red car")

        result = await self._make_vision(handler).caption_image(b"\x89PNG\r\n\x1a\n", prompt="What is this?")
        assert result == "A red car"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("error", [httpx.RemoteProtocolError("server closed"), httpx.ReadError("reset")])
    async def test_a_caption_whose_connection_drops_mid_response_is_a_connection_error(self, error):
        """The adapter audit (#1574): an image caption on the indexing path, as the LLM calls."""

        def handler(_req: httpx.Request) -> httpx.Response:
            raise error

        with pytest.raises(InferenceConnectionError) as raised:
            await self._make_vision(handler).caption_image(b"\x89PNG\r\n\x1a\n")
        assert isinstance(raised.value.__cause__, type(error))

    @staticmethod
    def _png(width: int, height: int) -> bytes:
        from io import BytesIO

        from PIL import Image

        out = BytesIO()
        Image.new("RGB", (width, height), "white").save(out, format="PNG")
        return out.getvalue()

    @staticmethod
    def _sent_size(request: httpx.Request) -> tuple[int, int]:
        from io import BytesIO

        from PIL import Image

        url = json.loads(request.content)["messages"][0]["content"][0]["image_url"]["url"]
        with Image.open(BytesIO(base64.b64decode(url.split(",", 1)[1]))) as image:
            return image.size

    @pytest.mark.asyncio
    async def test_caption_image_downscales_to_max_image_side(self):
        seen: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["size"] = self._sent_size(request)
            assert "max_image_side" not in json.loads(request.content)
            return _chat_response("ok")

        await self._make_vision(handler, max_image_side=1024).caption_image(self._png(2000, 1000))
        assert seen["size"] == (1024, 512)

    @pytest.mark.asyncio
    async def test_caption_image_keeps_the_image_without_max_image_side(self):
        seen: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["size"] = self._sent_size(request)
            return _chat_response("ok")

        await self._make_vision(handler).caption_image(self._png(2000, 1000))
        assert seen["size"] == (2000, 1000)

    def test_downscale_leaves_small_and_unreadable_images_unchanged(self):
        small = self._png(800, 600)
        assert downscale_image(small, 1024) is small
        assert downscale_image(b"not an image", 1024) == b"not an image"

    def test_downscale_converts_modes_png_cannot_store(self):
        from io import BytesIO

        from PIL import Image

        cmyk = BytesIO()
        Image.new("CMYK", (2000, 1000)).save(cmyk, format="JPEG")
        with Image.open(BytesIO(downscale_image(cmyk.getvalue(), 1024))) as image:
            assert (image.format, image.mode, image.size) == ("PNG", "RGB", (1024, 512))

    def test_downscale_never_uses_the_scaled_jpeg_decode(self, monkeypatch):
        from io import BytesIO

        from PIL import Image, JpegImagePlugin

        def fail_draft(self, mode, size):
            pytest.fail("draft() must not run: its scaled decode is GHSA-8g5g-8vmr-9782")

        monkeypatch.setattr(JpegImagePlugin.JpegImageFile, "draft", fail_draft)
        jpeg = BytesIO()
        Image.new("L", (2400, 2200)).save(jpeg, format="JPEG")
        with Image.open(BytesIO(downscale_image(jpeg.getvalue(), 1024))) as image:
            assert image.size == (1024, 939)

    def test_downscale_applies_the_exif_orientation(self):
        from io import BytesIO

        from PIL import Image

        exif = Image.Exif()
        exif[0x0112] = 6  # Orientation: rotate 90 degrees clockwise to display
        jpeg = BytesIO()
        Image.new("RGB", (2000, 1000)).save(jpeg, format="JPEG", exif=exif)
        with Image.open(BytesIO(downscale_image(jpeg.getvalue(), 1024))) as image:
            assert image.size == (512, 1024)

    def test_downscale_leaves_formats_the_parsers_refuse_undecoded(self):
        from io import BytesIO

        from PIL import Image

        tiff = BytesIO()
        Image.new("RGB", (2000, 1000)).save(tiff, format="TIFF")
        assert downscale_image(tiff.getvalue(), 1024) == tiff.getvalue()

    def test_max_image_side_is_coerced_to_int(self):
        assert self._make_vision(lambda request: None, max_image_side="1024")._max_image_side == 1024

    @pytest.mark.parametrize("value", [0, -5, "abc", True, 1024.5, "1024.5"])
    def test_max_image_side_rejects_invalid_values(self, value):
        with pytest.raises(ValueError):
            self._make_vision(lambda request: None, max_image_side=value)

    @pytest.mark.asyncio
    async def test_caption_image_default_prompt(self):
        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            assert body["messages"][0]["content"][1]["text"] == "Describe this image in detail."
            return _chat_response("An image")

        await self._make_vision(handler).caption_image(b"\x89PNG\r\n\x1a\n")

    @pytest.mark.asyncio
    async def test_caption_image_sends_the_configured_api_key(self):
        """VLLMClient sets Authorization per request, not on the shared httpx
        client, so an overridden llm endpoint never receives the server's key.
        Captioning inherits that client but always calls the configured endpoint,
        so it must pass the header explicitly or authenticate as nobody.
        """
        seen: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["auth"] = request.headers.get("Authorization")
            return _chat_response("ok")

        await self._make_vision(handler).caption_image(b"img")

        assert seen["auth"] == "Bearer test-key"

    @pytest.mark.asyncio
    async def test_caption_images_batch(self):
        call_count = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal call_count
            call_count += 1
            return _chat_response(f"Caption {call_count}")

        results = await self._make_vision(handler).caption_images_batch([b"img1", b"img2", b"img3"])
        assert len(results) == 3
        assert call_count == 3

    @pytest.mark.asyncio
    async def test_custom_max_tokens(self):
        def handler(request: httpx.Request) -> httpx.Response:
            assert json.loads(request.content)["max_tokens"] == 512
            return _chat_response("ok")

        await self._make_vision(handler, max_tokens=512).caption_image(b"img")

    @pytest.mark.asyncio
    async def test_max_retries_is_not_forwarded_to_request_body(self):
        def handler(request: httpx.Request) -> httpx.Response:
            assert "max_retries" not in json.loads(request.content)
            return _chat_response("ok")

        vision = self._make_vision(handler, max_retries=9)
        assert "max_retries" not in vision._defaults

        await vision.caption_image(b"img")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("enable_thinking", [True, False])
    async def test_caption_image_sends_enable_thinking_as_chat_template_kwargs_when_configured(self, enable_thinking):
        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            assert body["chat_template_kwargs"] == {"enable_thinking": enable_thinking}
            assert "enable_thinking" not in body
            return _chat_response("ok")

        await self._make_vision(handler, enable_thinking=enable_thinking).caption_image(b"img")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("enable_thinking", [True, False])
    async def test_caption_image_merges_enable_thinking_with_existing_chat_template_kwargs(self, enable_thinking):
        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            assert body["chat_template_kwargs"] == {"custom": "value", "enable_thinking": enable_thinking}
            return _chat_response("ok")

        await self._make_vision(
            handler,
            enable_thinking=enable_thinking,
            chat_template_kwargs={"custom": "value"},
        ).caption_image(b"img")

    @pytest.mark.asyncio
    async def test_caption_image_omits_chat_template_kwargs_by_default(self):
        def handler(request: httpx.Request) -> httpx.Response:
            assert "chat_template_kwargs" not in json.loads(request.content)
            return _chat_response("ok")

        await self._make_vision(handler).caption_image(b"img")

    @pytest.mark.asyncio
    async def test_caption_connection_error(self):
        async def fail(*a, **kw):
            raise httpx.ConnectError("refused")

        vision = VLLMVision(endpoint="http://vllm:8000/v1", model_name="qwen-vl")
        vision._client = AsyncMock()
        vision._client.post = fail
        with pytest.raises(InferenceConnectionError):
            await vision.caption_image(b"img")

    @pytest.mark.asyncio
    async def test_caption_timeout(self):
        async def fail(*a, **kw):
            raise httpx.TimeoutException("timeout")

        vision = VLLMVision(endpoint="http://vllm:8000/v1", model_name="qwen-vl")
        vision._client = AsyncMock()
        vision._client.post = fail
        with pytest.raises(InferenceTimeoutError):
            await vision.caption_image(b"img")


# ---------------------------------------------------------------------------
# Registry integration
# ---------------------------------------------------------------------------


class TestRegistryIntegration:
    def test_llm_registered(self):
        from core.llm import llm_registry

        assert "vllm" in llm_registry

    def test_embedder_registered(self):
        from core.embeddings import embedder_registry

        assert "vllm" in embedder_registry

    def test_vlm_registered(self):
        from core.vlm import vlm_registry

        assert "vllm" in vlm_registry


# ---------------------------------------------------------------------------
# #704 — embedder transport failures must actually be retried
# ---------------------------------------------------------------------------


class TestEmbedderRetryFires:
    """Assert the retry *re-invokes*, not merely that an exception type changed.

    Before #704, ``EmbeddingAPIError`` hardcoded ``status_code=500``. Since
    ``_is_retryable`` only accepts {429, 502, 503, 504} and the httpx exception
    is translated *inside* the retried body, ``@with_retry(max_attempts=3)`` on
    ``_embed_batch`` could never fire — one transient 503 failed the whole file.
    """

    @pytest.fixture(autouse=True)
    def _no_backoff(self):
        """Drop the exponential backoff so these tests don't really sleep.

        The retry decorator is applied at import time, so patching the module
        function has no effect — reach into the tenacity Retrying object the
        decorator attached and restore it afterwards.
        """
        retrying = VLLMEmbedder._embed_batch.retry
        original = retrying.wait
        retrying.wait = tenacity.wait_none()
        yield
        retrying.wait = original

    def _embedder(self, handler):
        embedder = VLLMEmbedder(
            endpoint="http://embed.test/v1",
            model_name="embed-model",
            batch_size=8,
        )
        embedder._client = httpx.AsyncClient(transport=_make_transport(handler))
        return embedder

    @pytest.mark.asyncio
    async def test_retries_then_succeeds_on_transient_503(self):
        calls = {"n": 0}

        def handler(request):
            calls["n"] += 1
            if calls["n"] < 3:
                return httpx.Response(503, text="upstream busy")
            return _embed_response([[0.1, 0.2]])

        embedder = self._embedder(handler)
        out = await embedder._embed_batch(["hello"])

        assert out == [[0.1, 0.2]]
        assert calls["n"] == 3, "expected two retries before success"

    @pytest.mark.asyncio
    async def test_retries_on_429_rate_limit(self):
        calls = {"n": 0}

        def handler(request):
            calls["n"] += 1
            if calls["n"] < 2:
                return httpx.Response(429, text="slow down")
            return _embed_response([[1.0]])

        embedder = self._embedder(handler)
        assert await embedder._embed_batch(["x"]) == [[1.0]]
        assert calls["n"] == 2

    @pytest.mark.asyncio
    async def test_retries_on_connection_reset_mid_request(self):
        """A connection reset after the request starts is httpx.ReadError, not
        ConnectError (a NetworkError under TransportError). The first fix only
        caught ConnectError/TimeoutException, so a reset escaped raw and was not
        retried. Regression for the #718 review."""
        calls = {"n": 0}

        def handler(request):
            calls["n"] += 1
            if calls["n"] < 2:
                raise httpx.ReadError("connection reset by peer")
            return _embed_response([[0.5]])

        embedder = self._embedder(handler)
        assert await embedder._embed_batch(["x"]) == [[0.5]]
        assert calls["n"] == 2, "a ReadError mid-request must be retried"

    @pytest.mark.asyncio
    async def test_retries_on_connect_error(self):
        calls = {"n": 0}

        def handler(request):
            calls["n"] += 1
            if calls["n"] < 2:
                raise httpx.ConnectError("cannot connect")
            return _embed_response([[0.6]])

        embedder = self._embedder(handler)
        assert await embedder._embed_batch(["x"]) == [[0.6]]
        assert calls["n"] == 2

    @pytest.mark.asyncio
    async def test_does_not_retry_client_error(self):
        """A 400 is not transient — it must fail fast, not burn three attempts."""
        calls = {"n": 0}

        def handler(request):
            calls["n"] += 1
            return httpx.Response(400, text="bad request")

        embedder = self._embedder(handler)
        with pytest.raises(EmbeddingAPIError):
            await embedder._embed_batch(["x"])
        assert calls["n"] == 1, "4xx must not be retried"


class TestEmbedderErrorPayloadIsBounded:
    """``EmbeddingAPIError.extra`` is not log-only — error_handlers.py serializes
    it into the HTTP error body, so anything put there is client-visible and has
    to stay bounded.
    """

    def _embedder(self, handler):
        embedder = VLLMEmbedder(endpoint="http://embed.test/v1", model_name="embed-model", batch_size=8)
        embedder._client = httpx.AsyncClient(transport=_make_transport(handler))
        return embedder

    @pytest.mark.asyncio
    async def test_upstream_error_body_is_truncated(self):
        """A huge upstream error page (e.g. an HTML 400) must not be echoed whole."""
        embedder = self._embedder(lambda request: httpx.Response(400, text="E" * 10_000))

        with pytest.raises(EmbeddingAPIError) as excinfo:
            await embedder._embed_batch(["x"])

        assert len(excinfo.value.extra["error"]) == 500

    def test_suspect_findings_are_capped(self):
        r"""One snippet per offending chunk would mirror a whole batch of document
        text into the payload; a few examples identify the problem just as well."""
        findings = _find_suspect_escapes([f"bad \\umlaut {i}" for i in range(50)])

        assert len(findings) == 5

    def test_suspect_snippet_is_a_window_not_the_whole_chunk(self):
        """The snippet is a window around the match, so a multi-KB chunk
        contributes only its neighbourhood of the offending escape."""
        findings = _find_suspect_escapes(["A" * 5_000 + "\\umlaut" + "B" * 5_000])

        assert len(findings) == 1
        # 15 chars either side of the 2-char `\u` match.
        assert len(findings[0]["snippet"]) == 32


class TestEmbedderFailureLogOmitsDocumentText:
    """The log pipeline has a different audience from the API error: operators
    read container / centralized logs across tenants, while the API error goes
    back to the uploader who already owns the document. Document text may reach
    the second but never the first.
    """

    def test_log_detail_carries_positions_not_snippets(self):
        exc = EmbeddingAPIError(
            "Embedder API error (400)",
            status_code=400,
            model_name="embed-model",
            base_url="http://embed.test/v1",
            error='{"message": "invalid character in \\u escape"}',
            suspect_texts=[
                {"index": 3, "snippet": "contrat de M. Dupont \\uXY salaire"},
                {"index": 7, "snippet": "numero de securite sociale \\uZZ"},
            ],
        )

        detail = _log_safe_error_detail(exc)

        assert detail["suspect_count"] == 2
        assert detail["suspect_indices"] == [3, 7]
        assert detail["status_code"] == 400
        assert detail["model_name"] == "embed-model"
        # The point of the whole helper: no document text, and not the
        # provider body either (it can echo the rejected input back).
        flat = repr(detail)
        assert "Dupont" not in flat
        assert "securite sociale" not in flat
        assert "snippet" not in flat
        assert "invalid character" not in flat

    def test_log_detail_is_empty_for_an_exception_without_extra(self):
        """`except BaseException` also catches plain exceptions — no `.extra`,
        nothing to summarize, and no crash in the failure path."""
        assert _log_safe_error_detail(RuntimeError("boom")) == {}


class TestSuspectIndexIsDocumentGlobal:
    """The reported position must identify the chunk in the *document*.

    `_embed_batch` only ever sees one batch, so a raw `enumerate` position is
    batch-local: under `batch_size=32` the offending chunk 97 reports as 1, and
    every batch reports the same 0..31 range. Since the failure log carries only
    these positions, a batch-local one silently points at an innocent chunk.
    """

    def test_offset_shifts_reported_positions(self):
        findings = _find_suspect_escapes(["fine", "bad \\umlaut"], offset=96)

        assert [f["index"] for f in findings] == [97]

    def test_offset_defaults_to_zero_for_a_single_batch(self):
        findings = _find_suspect_escapes(["bad \\umlaut"])

        assert [f["index"] for f in findings] == [0]

    @pytest.mark.asyncio
    async def test_multi_batch_embed_reports_the_document_position(self):
        """End-to-end through `embed()`: the bad chunk sits in the fourth batch,
        so a batch-local index would report 1 instead of 97."""
        texts = ["clean chunk"] * 200
        texts[97] = "contract \\umlaut clause"

        def handler(request):
            payload = json.loads(request.content.decode())
            if any(_SUSPECT_UNICODE_ESCAPE.search(t) for t in payload["input"]):
                return httpx.Response(400, text="invalid character in \\u escape")
            return _embed_response([[0.1]] * len(payload["input"]))

        embedder = VLLMEmbedder(endpoint="http://embed.test/v1", model_name="embed-model", batch_size=32)
        embedder._client = httpx.AsyncClient(transport=_make_transport(handler))

        with pytest.raises(EmbeddingAPIError) as excinfo:
            await embedder.embed(texts)

        assert [f["index"] for f in excinfo.value.extra["suspect_texts"]] == [97]


@pytest.mark.asyncio
async def test_generate_is_counted_as_a_completion_not_a_chat(monkeypatch):
    from services.inference import _metrics

    calls: list[dict] = []
    monkeypatch.setattr(_metrics, "record_inference", lambda **kw: calls.append(kw))
    client = TestVLLMClient()._make_client(lambda req: _completions_response("done"))
    await client.generate("say something")
    assert [c["operation"] for c in calls] == ["completion"]


@pytest.mark.parametrize(
    "line",
    [
        'data: {"choices":[],"usage":{"prompt_tokens":7,"completion_tokens":3}}',
        'data:{"choices":[],"usage":{"prompt_tokens":7,"completion_tokens":3}}',
    ],
)
def test_stream_usage_is_counted_with_or_without_the_space(monkeypatch, line):
    """SSE allows `data:` followed by one optional space; both carry the usage."""
    from services.inference import vllm_client

    seen: list[dict] = []
    monkeypatch.setattr(vllm_client, "record_usage_from_response", lambda payload, operation: seen.append(payload))
    vllm_client._record_stream_usage(line)
    assert seen and seen[0]["usage"] == {"prompt_tokens": 7, "completion_tokens": 3}


def test_a_content_delta_without_usage_is_not_parsed(monkeypatch):
    from services.inference import vllm_client

    seen: list[dict] = []
    monkeypatch.setattr(vllm_client, "record_usage_from_response", lambda payload, operation: seen.append(payload))
    vllm_client._record_stream_usage('data:{"choices":[{"delta":{"content":"hi"}}]}')
    assert seen == []


class TestQueryBudget:
    """Search embeds on ``query_timeout`` with one retry; indexing keeps ``timeout``
    with two. On the indexing budget an embedder that stopped answering held a chat
    for minutes (#1078)."""

    @pytest.fixture(autouse=True)
    def _no_backoff(self):
        restore = []
        for method in (VLLMEmbedder._embed_batch, VLLMEmbedder._embed_query_batch):
            restore.append((method.retry, method.retry.wait))
            method.retry.wait = tenacity.wait_none()
        yield
        for retrying, wait in restore:
            retrying.wait = wait

    def _timing_out(self, **kwargs):
        calls: list[dict] = []

        async def post(*args, **post_kwargs):
            calls.append(post_kwargs)
            raise httpx.TimeoutException("timed out")

        embedder = VLLMEmbedder(endpoint="http://vllm:8000/v1", model_name="bge-m3", timeout=120.0, **kwargs)
        embedder._client = AsyncMock()
        embedder._client.post = post
        return embedder, calls

    @pytest.mark.asyncio
    async def test_a_query_is_sent_with_the_query_timeout_and_retried_once(self):
        embedder, calls = self._timing_out(query_timeout=7.0)

        with pytest.raises(EmbeddingTimeoutError):
            await embedder.embed_query(["what is the leave policy?"])

        assert [call.get("timeout") for call in calls] == [7.0, 7.0]

    @pytest.mark.asyncio
    async def test_indexing_keeps_the_client_timeout_and_two_retries(self):
        embedder, calls = self._timing_out(query_timeout=7.0)

        with pytest.raises(EmbeddingTimeoutError):
            await embedder.embed(["a chunk"])

        assert len(calls) == 3
        assert all("timeout" not in call for call in calls)

    @pytest.mark.asyncio
    async def test_a_query_returns_vectors_in_input_order(self):
        def handler(request: httpx.Request) -> httpx.Response:
            assert json.loads(request.content)["input"] == ["q1", "q2"]
            return httpx.Response(
                200, json={"data": [{"index": 1, "embedding": [0.2]}, {"index": 0, "embedding": [0.1]}]}
            )

        embedder = VLLMEmbedder(endpoint="http://vllm:8000/v1", model_name="bge-m3")
        embedder._client = httpx.AsyncClient(transport=_make_transport(handler))

        assert await embedder.embed_query(["q1", "q2"]) == [[0.1], [0.2]]

    @pytest.mark.asyncio
    async def test_more_queries_than_one_batch_take_the_indexing_path(self):
        sizes: list[int] = []

        def handler(request: httpx.Request) -> httpx.Response:
            texts = json.loads(request.content)["input"]
            sizes.append(len(texts))
            return _embed_response([[0.0]] * len(texts))

        embedder = VLLMEmbedder(endpoint="http://vllm:8000/v1", model_name="bge-m3", batch_size=2)
        embedder._client = httpx.AsyncClient(transport=_make_transport(handler))

        assert len(await embedder.embed_query(["a", "b", "c"])) == 3
        assert sorted(sizes) == [1, 2]
