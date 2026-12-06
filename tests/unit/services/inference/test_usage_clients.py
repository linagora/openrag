"""What each model client records of the calls it makes, for whoever the call is for.

The identity is bound by the entry point (a chat request, a file being indexed);
the clients read it back. These tests bind one, make real calls over a mock
transport, and look at what reached the sink: the quantity, the model, and the
cases where nothing must be recorded.
"""

from __future__ import annotations

import json

import httpx
import pytest
import tenacity
from core.usage import Quantity, UsageContext, bind_usage_context
from services.inference._circuit_breaker import _breakers
from services.inference.ollama_client import OllamaClient, OllamaEmbedder
from services.inference.reranker_clients import InfinityReranker, OpenAIReranker, TEIReranker
from services.inference.vllm_client import TEIEmbedder, VLLMClient, VLLMEmbedder, VLLMVision

QUESTION = UsageContext(user_id=4, operation="question", partition="docs", end_user="instance:alice.twake.app")
INDEXING = UsageContext(user_id=4, operation="indexing", partition="docs", end_user="partition:docs")
MESSAGES = [{"role": "user", "content": "hi"}]


@pytest.fixture(autouse=True)
def _clean_breakers():
    yield
    for breaker in _breakers.values():
        breaker.close()
    _breakers.clear()


def transport(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def usage(prompt: int = 100, completion: int = 20, **extra) -> dict:
    return {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion, **extra}


def chat_answer(model: str = "served-model", **fields) -> httpx.Response:
    return httpx.Response(
        200,
        json={"model": model, "choices": [{"message": {"content": "hello"}}], "usage": usage(), **fields},
    )


def sse(*chunks: dict | str) -> httpx.Response:
    lines = [chunk if isinstance(chunk, str) else f"data: {json.dumps(chunk)}" for chunk in chunks]
    return httpx.Response(200, text="\n".join([*lines, "data: [DONE]", ""]))


def delta(text: str) -> dict:
    return {"choices": [{"delta": {"content": text}}]}


def usage_chunk(prompt: int, completion: int) -> dict:
    return {"choices": [], "usage": usage(prompt, completion)}


async def drain(stream) -> list[str]:
    return [line async for line in stream]


def vllm(handler, **kwargs) -> VLLMClient:
    client = VLLMClient(endpoint="http://vllm:8000/v1", model_name="configured-model", **kwargs)
    client._client = transport(handler)
    return client


# ---------------------------------------------------------------------------
# Chat and completion
# ---------------------------------------------------------------------------


async def test_a_chat_answer_records_what_the_response_says_it_consumed(recorded_usage):
    client = vllm(lambda request: chat_answer("served-model"))

    with bind_usage_context(QUESTION):
        await client.chat(MESSAGES)

    assert recorded_usage.added == [(QUESTION, Quantity(model="served-model", input_tokens=100, output_tokens=20))]


async def test_cached_and_reasoning_tokens_are_kept_apart_from_the_rest(recorded_usage):
    details = {
        "prompt_tokens_details": {"cached_tokens": 64},
        "completion_tokens_details": {"reasoning_tokens": 12},
    }
    client = vllm(lambda request: httpx.Response(200, json={"model": "m", "usage": usage(**details), "choices": []}))

    with bind_usage_context(QUESTION):
        await client.chat(MESSAGES)

    assert recorded_usage.quantities == [
        Quantity(model="m", input_tokens=100, output_tokens=20, cached_input_tokens=64, reasoning_tokens=12)
    ]


async def test_a_completion_records_like_a_chat_answer(recorded_usage):
    client = vllm(lambda request: httpx.Response(200, json={"model": "m", "choices": [], "usage": usage(7, 3)}))

    with bind_usage_context(QUESTION):
        await client.generate("say something")

    assert recorded_usage.quantities == [Quantity(model="m", input_tokens=7, output_tokens=3)]


async def test_a_response_that_names_no_model_is_recorded_under_the_configured_one(recorded_usage):
    client = vllm(lambda request: httpx.Response(200, json={"choices": [], "usage": usage()}))

    with bind_usage_context(QUESTION):
        await client.chat(MESSAGES)

    assert [quantity.model for quantity in recorded_usage.quantities] == ["configured-model"]


async def test_a_response_with_no_usage_records_nothing(recorded_usage):
    client = vllm(lambda request: httpx.Response(200, json={"model": "m", "choices": []}))

    with bind_usage_context(QUESTION):
        await client.chat(MESSAGES)

    assert recorded_usage.added == []


async def test_a_call_made_for_nobody_records_nothing(recorded_usage):
    client = vllm(lambda request: chat_answer())

    await client.chat(MESSAGES)

    assert recorded_usage.added == []


async def test_a_failed_call_records_nothing(recorded_usage):
    client = vllm(lambda request: httpx.Response(400, json={"error": "bad request"}))

    with bind_usage_context(QUESTION), pytest.raises(Exception, match="LLM error"):
        await client.chat(MESSAGES)

    assert recorded_usage.added == []


async def test_a_call_retried_after_a_failure_is_recorded_once(recorded_usage, monkeypatch):
    answers = iter([httpx.Response(503, text="busy"), chat_answer()])
    client = vllm(lambda request: next(answers))
    # The decorator is applied at import: reach the tenacity object it attached.
    monkeypatch.setattr(VLLMClient.chat.retry, "wait", tenacity.wait_none())

    with bind_usage_context(QUESTION):
        await client.chat(MESSAGES)

    assert len(recorded_usage.quantities) == 1


class TestAClientSuppliedEndpoint:
    """What a caller's own provider consumed is not what the deployment consumed."""

    def _client(self, monkeypatch, handler) -> VLLMClient:
        monkeypatch.setenv("LLM_OVERRIDE_ALLOW_CUSTOM_ENDPOINT", "true")
        return vllm(handler)

    async def test_nothing_is_recorded_for_a_chat_answer(self, monkeypatch, recorded_usage):
        client = self._client(monkeypatch, lambda request: chat_answer("their-model"))

        with bind_usage_context(QUESTION):
            await client.chat(MESSAGES, metadata={"llm_override": {"base_url": "https://their.provider/v1"}})

        assert recorded_usage.added == []

    async def test_nothing_is_recorded_for_a_streamed_answer(self, monkeypatch, recorded_usage):
        client = self._client(monkeypatch, lambda request: sse(delta("Hi"), usage_chunk(5, 2)))

        with bind_usage_context(QUESTION):
            await drain(
                client.stream_chat(MESSAGES, metadata={"llm_override": {"base_url": "https://their.provider/v1"}})
            )

        assert recorded_usage.added == []

    async def test_a_model_chosen_on_the_deployments_own_endpoint_is_recorded(self, monkeypatch, recorded_usage):
        client = self._client(monkeypatch, lambda request: chat_answer("the-model-they-chose"))

        with bind_usage_context(QUESTION):
            await client.chat(MESSAGES, metadata={"llm_override": {"model": "the-model-they-chose"}})

        assert [quantity.model for quantity in recorded_usage.quantities] == ["the-model-they-chose"]


# ---------------------------------------------------------------------------
# Streamed answers
# ---------------------------------------------------------------------------


async def test_a_streamed_answer_records_the_usage_the_stream_ends_with(recorded_usage):
    client = vllm(lambda request: sse(delta("Hel"), delta("lo"), usage_chunk(100, 20)))

    with bind_usage_context(QUESTION):
        lines = await drain(client.stream_chat(MESSAGES, stream_options={"include_usage": True}))

    assert len(lines) == 4  # two deltas, the usage chunk the caller asked for, [DONE]
    assert recorded_usage.added == [(QUESTION, Quantity(model="configured-model", input_tokens=100, output_tokens=20))]


async def test_the_usage_is_asked_for_and_recorded_when_the_caller_did_not_ask(recorded_usage):
    sent: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        sent.update(json.loads(request.content))
        return sse(delta("Hi"), usage_chunk(30, 6))

    client = vllm(handler)

    with bind_usage_context(QUESTION):
        lines = await drain(client.stream_chat(MESSAGES))

    assert sent["stream_options"] == {"include_usage": True}
    assert all('"usage"' not in line for line in lines), "the caller did not ask for the usage chunk"
    assert recorded_usage.quantities == [Quantity(model="configured-model", input_tokens=30, output_tokens=6)]


async def test_a_server_that_reports_running_totals_is_recorded_for_its_last_report_only(recorded_usage):
    totals = [
        {**delta("a"), "usage": usage(100, 1)},
        {**delta("b"), "usage": usage(100, 2)},
        {**delta("c"), "usage": usage(100, 3)},
    ]
    client = vllm(lambda request: sse(*totals))

    with bind_usage_context(QUESTION):
        await drain(client.stream_chat(MESSAGES))

    assert recorded_usage.quantities == [Quantity(model="configured-model", input_tokens=100, output_tokens=3)]


async def test_a_stream_the_caller_walked_away_from_before_its_usage_records_nothing(recorded_usage):
    client = vllm(lambda request: sse(delta("a"), delta("b"), usage_chunk(100, 20)))

    with bind_usage_context(QUESTION):
        stream = client.stream_chat(MESSAGES)
        await anext(stream)
        await stream.aclose()

    assert recorded_usage.added == []


async def test_a_stream_finished_in_another_context_is_still_attributed_to_the_one_it_started_in(recorded_usage):
    client = vllm(lambda request: sse(delta("a"), usage_chunk(10, 2)))

    with bind_usage_context(QUESTION):
        stream = client.stream_chat(MESSAGES)
        first = await anext(stream)
    # The request that started it has ended: the response finishes it elsewhere.
    with bind_usage_context(INDEXING):
        rest = [line async for line in stream]

    assert first and rest
    assert [context for context, _ in recorded_usage.added] == [QUESTION]


# ---------------------------------------------------------------------------
# Embeddings
# ---------------------------------------------------------------------------


def embeddings(vectors: int, prompt_tokens: int | None = None, **fields) -> httpx.Response:
    body = {"data": [{"index": i, "embedding": [0.1, 0.2]} for i in range(vectors)], **fields}
    if prompt_tokens is not None:
        body["usage"] = {"prompt_tokens": prompt_tokens, "total_tokens": prompt_tokens}
    return httpx.Response(200, json=body)


def embedder(handler, cls=VLLMEmbedder, **kwargs):
    client = cls(endpoint="http://embedder:8000/v1", model_name="configured-embedder", **kwargs)
    client._client = transport(handler)
    return client


async def test_embedding_a_text_records_its_input_tokens(recorded_usage):
    client = embedder(lambda request: embeddings(1, prompt_tokens=12, model="served-embedder"))

    with bind_usage_context(QUESTION):
        await client.embed_single("hello")

    assert recorded_usage.added == [(QUESTION, Quantity(model="served-embedder", input_tokens=12))]


async def test_every_batch_of_a_large_embedding_is_recorded_for_the_file_that_asked(recorded_usage):
    client = embedder(
        lambda request: embeddings(len(json.loads(request.content)["input"]), prompt_tokens=10), batch_size=2
    )

    with bind_usage_context(INDEXING):
        await client.embed([f"chunk {i}" for i in range(5)])

    assert [context for context, _ in recorded_usage.added] == [INDEXING] * 3
    assert sum(quantity.input_tokens for quantity in recorded_usage.quantities) == 30
    assert {quantity.model for quantity in recorded_usage.quantities} == {"configured-embedder"}


async def test_an_embedder_that_reports_no_usage_records_nothing(recorded_usage):
    client = embedder(lambda request: embeddings(1), cls=TEIEmbedder)

    with bind_usage_context(QUESTION):
        await client.embed_single("hello")

    assert recorded_usage.added == []


async def test_embedding_for_nobody_records_nothing(recorded_usage):
    client = embedder(lambda request: embeddings(1, prompt_tokens=12))

    await client.embed_single("hello")

    assert recorded_usage.added == []


async def test_a_batch_that_is_refused_records_nothing(recorded_usage):
    client = embedder(lambda request: httpx.Response(400, text="bad input"))

    with bind_usage_context(QUESTION), pytest.raises(Exception, match="Embedder API error"):
        await client.embed_single("hello")

    assert recorded_usage.added == []


async def test_ollama_embeddings_are_recorded_too(recorded_usage):
    client = OllamaEmbedder(endpoint="http://ollama:11434", model_name="nomic")
    client._client = transport(lambda request: embeddings(1, prompt_tokens=9))

    with bind_usage_context(INDEXING):
        await client.embed_single("hello")

    assert recorded_usage.added == [(INDEXING, Quantity(model="nomic", input_tokens=9))]


# ---------------------------------------------------------------------------
# Image captions and OCR
# ---------------------------------------------------------------------------


async def test_captioning_an_image_records_the_tokens_it_took(recorded_usage):
    client = VLLMVision(endpoint="http://vlm:8000/v1", model_name="configured-vlm")
    client._client = transport(lambda request: chat_answer("served-vlm", usage=usage(900, 80)))

    with bind_usage_context(INDEXING):
        caption = await client.caption_image(b"not really a png")

    assert caption == "hello"
    assert recorded_usage.added == [(INDEXING, Quantity(model="served-vlm", input_tokens=900, output_tokens=80))]


async def test_every_image_of_a_batch_is_recorded(recorded_usage):
    client = VLLMVision(endpoint="http://vlm:8000/v1", model_name="configured-vlm")
    client._client = transport(lambda request: chat_answer("served-vlm", usage=usage(10, 1)))

    with bind_usage_context(INDEXING):
        await client.caption_images_batch([b"a", b"b", b"c"])

    assert sum(quantity.input_tokens for quantity in recorded_usage.quantities) == 30


# ---------------------------------------------------------------------------
# Ollama
# ---------------------------------------------------------------------------


def ollama(handler) -> OllamaClient:
    client = OllamaClient(endpoint="http://ollama:11434", model_name="configured-ollama")
    client._client = transport(handler)
    return client


async def test_an_ollama_answer_is_recorded(recorded_usage):
    client = ollama(lambda request: chat_answer("llama"))

    with bind_usage_context(QUESTION):
        await client.chat(MESSAGES)

    assert recorded_usage.quantities == [Quantity(model="llama", input_tokens=100, output_tokens=20)]


async def test_an_ollama_completion_is_recorded(recorded_usage):
    client = ollama(lambda request: httpx.Response(200, json={"model": "llama", "choices": [], "usage": usage(4, 1)}))

    with bind_usage_context(QUESTION):
        await client.generate("say something")

    assert recorded_usage.quantities == [Quantity(model="llama", input_tokens=4, output_tokens=1)]


async def test_a_streamed_ollama_answer_is_recorded_for_its_last_report_only(recorded_usage):
    chunks = [{**delta("a"), "usage": usage(50, 1)}, {**delta("b"), "usage": usage(50, 2)}]
    client = ollama(lambda request: sse(*chunks))

    with bind_usage_context(QUESTION):
        await drain(client.stream_chat(MESSAGES))

    assert recorded_usage.quantities == [Quantity(model="configured-ollama", input_tokens=50, output_tokens=2)]


# ---------------------------------------------------------------------------
# Rerankers
# ---------------------------------------------------------------------------


def reranker(cls, handler):
    client = cls(endpoint="http://reranker:7997", model_name="configured-reranker")
    client._client = transport(handler)
    return client


def rerank_results(**fields) -> httpx.Response:
    return httpx.Response(200, json={"results": [{"index": 0, "relevance_score": 0.9}], **fields})


async def test_an_infinity_rerank_records_the_tokens_it_read(recorded_usage):
    client = reranker(
        InfinityReranker,
        lambda request: rerank_results(model="served-reranker", usage={"prompt_tokens": 800, "total_tokens": 800}),
    )

    with bind_usage_context(QUESTION):
        await client.rerank("q", ["a", "b"])

    assert recorded_usage.added == [(QUESTION, Quantity(model="served-reranker", input_tokens=800))]


async def test_a_reranker_that_reports_only_a_total_is_counted_as_input(recorded_usage):
    client = reranker(OpenAIReranker, lambda request: rerank_results(usage={"total_tokens": 321}))

    with bind_usage_context(QUESTION):
        await client.rerank("q", ["a", "b"])

    assert recorded_usage.quantities == [Quantity(model="configured-reranker", input_tokens=321)]


async def test_tei_reports_no_usage_so_nothing_is_recorded(recorded_usage):
    client = reranker(TEIReranker, lambda request: httpx.Response(200, json=[{"index": 0, "score": 0.5}]))

    with bind_usage_context(QUESTION):
        await client.rerank("q", ["a", "b"])

    assert recorded_usage.added == []


async def test_a_rerank_for_nobody_records_nothing(recorded_usage):
    client = reranker(InfinityReranker, lambda request: rerank_results(usage={"prompt_tokens": 5, "total_tokens": 5}))

    await client.rerank("q", ["a"])

    assert recorded_usage.added == []
