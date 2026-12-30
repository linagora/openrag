"""Indexing's embedding batches take ``embed_indexing`` permits; query embeddings take none (#1588)."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, nullcontext
from unittest.mock import MagicMock

import pytest
from core.embeddings.embedder import embedding_permits, embedding_request_permit
from core.models.chunk import Chunk
from core.ports.concurrency_limiter import LIMITER_NAMES
from services.inference import runtime
from services.inference.local_concurrency_limiter import LocalConcurrencyLimiter
from services.inference.ollama_client import OllamaEmbedder
from services.inference.vllm_client import VLLMEmbedder
from services.workers.pipeline_builder import build_indexing_pipeline
from services.workers.stages.embed import embed_stage


class _RecordingLimiter:
    def __init__(self) -> None:
        self.asked: list[str] = []

    def permit(self, name: str):
        self.asked.append(name)
        return nullcontext()


class _BatchingEmbedder:
    """Sends one request per text, each under the request permit, as the shipped embedders do."""

    async def embed(self, texts: list[str]) -> list[list[float]]:
        vectors = []
        for _ in texts:
            async with embedding_request_permit():
                vectors.append([0.0])
        return vectors


@pytest.mark.asyncio
async def test_the_embed_stage_takes_a_permit_for_each_request(monkeypatch):
    limiter = _RecordingLimiter()
    monkeypatch.setattr(runtime, "_concurrency_limiter", limiter)
    row = {"chunks": [Chunk(text="a", partition="p"), Chunk(text="b", partition="p"), Chunk(text="c", partition="p")]}

    await embed_stage(row, _BatchingEmbedder())

    assert limiter.asked == ["embed_indexing"] * 3
    # The permits stay with the stage: a query embedded afterwards takes none.
    assert embedding_permits.get() is None
    await _BatchingEmbedder().embed(["query"])
    assert limiter.asked == ["embed_indexing"] * 3


@pytest.mark.asyncio
async def test_the_embed_stage_takes_none_with_ray(monkeypatch):
    monkeypatch.setattr(runtime, "_concurrency_limiter", None)
    row = {"chunks": [Chunk(text="a", partition="p")]}

    await embed_stage(row, _BatchingEmbedder())

    assert row["stage"] == "embedded"


def _gate(capacity: int, taken: list[int], peak: list[int]):
    semaphore = asyncio.Semaphore(capacity)
    running = 0

    @asynccontextmanager
    async def permit():
        nonlocal running
        async with semaphore:
            taken.append(1)
            running += 1
            peak[0] = max(peak[0], running)
            try:
                yield
            finally:
                running -= 1

    return permit


@pytest.mark.asyncio
async def test_vllm_embedder_batches_take_the_shared_permits_inside_their_own_bound():
    embedder = VLLMEmbedder(endpoint="http://x", model_name="m", batch_size=1, embed_concurrency=5)

    async def fake_embed_batch(texts: list[str], *, offset: int = 0) -> list[list[float]]:
        await asyncio.sleep(0.01)
        return [[0.0] for _ in texts]

    embedder._embed_batch = fake_embed_batch  # type: ignore[method-assign]
    taken: list[int] = []
    peak = [0]
    token = embedding_permits.set(_gate(2, taken, peak))
    try:
        assert len(await embedder.embed([f"t{i}" for i in range(6)])) == 6
        # One input that fits in one batch takes a permit too.
        await embedder.embed(["single"])
    finally:
        embedding_permits.reset(token)

    assert len(taken) == 7
    # The shared budget (2) binds below the document's own bound (5).
    assert peak[0] == 2


@pytest.mark.asyncio
async def test_vllm_embedder_takes_no_permit_without_one_set():
    """A chat or search query embedding: nothing set, nothing taken."""
    embedder = VLLMEmbedder(endpoint="http://x", model_name="m", batch_size=1, embed_concurrency=5)

    async def fake_embed_batch(texts: list[str], *, offset: int = 0) -> list[list[float]]:
        return [[0.0] for _ in texts]

    embedder._embed_batch = fake_embed_batch  # type: ignore[method-assign]
    assert embedding_permits.get() is None

    assert len(await embedder.embed(["a", "b"])) == 2


async def _settle() -> None:
    for _ in range(10):
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_a_vllm_batch_waiting_on_its_documents_bound_holds_no_shared_permit():
    """The document's own bound first: one large file's queued batches don't hold every shared permit."""
    embedder = VLLMEmbedder(endpoint="http://x", model_name="m", batch_size=1, embed_concurrency=1)
    release = asyncio.Event()

    async def fake_embed_batch(texts: list[str], *, offset: int = 0) -> list[list[float]]:
        await release.wait()
        return [[0.0] for _ in texts]

    embedder._embed_batch = fake_embed_batch  # type: ignore[method-assign]
    taken: list[int] = []

    @asynccontextmanager
    async def shared_permit():
        taken.append(1)
        yield

    token = embedding_permits.set(shared_permit)
    try:
        embedding = asyncio.create_task(embedder.embed(["a", "b", "c"]))
        await _settle()
        # The document's bound (1) is full: the two other batches wait on it, without a permit.
        assert len(taken) == 1
        release.set()
        assert len(await embedding) == 3
    finally:
        embedding_permits.reset(token)
    assert len(taken) == 3


@pytest.mark.asyncio
async def test_ollama_embedder_batches_take_a_permit_each():
    embedder = OllamaEmbedder(endpoint="http://x", model_name="m", batch_size=2)
    held: list[bool] = []
    depth = 0

    async def fake_embed_batch(texts: list[str]) -> list[list[float]]:
        held.append(depth > 0)
        return [[0.0] for _ in texts]

    @asynccontextmanager
    async def shared_permit():
        nonlocal depth
        depth += 1
        try:
            yield
        finally:
            depth -= 1

    embedder._embed_batch = fake_embed_batch  # type: ignore[method-assign]
    token = embedding_permits.set(shared_permit)
    try:
        assert len(await embedder.embed(["a", "b", "c", "d", "e"])) == 5
    finally:
        embedding_permits.reset(token)

    # Three batches of at most 2, each under its own permit.
    assert held == [True, True, True]
    assert depth == 0
    # A query embedding, with nothing set, takes none.
    assert len(await embedder.embed(["query"])) == 1
    assert held == [True, True, True, False]


class _HeldEmbedder:
    """Each request takes the request permit; the first one stays open until released."""

    def __init__(self) -> None:
        self.release = asyncio.Event()
        self.sent: list[str] = []
        self.in_flight = 0
        self.peak = 0

    async def embed(self, texts: list[str]) -> list[list[float]]:
        async with embedding_request_permit():
            self.sent.append(texts[0])
            self.in_flight += 1
            self.peak = max(self.peak, self.in_flight)
            try:
                if texts[0] == "batch":
                    await self.release.wait()
                return [[0.0] for _ in texts]
            finally:
                self.in_flight -= 1


@pytest.mark.asyncio
async def test_the_embedder_health_check_waits_for_indexings_embedding_permit(monkeypatch):
    """With EMBEDDER_GLOBAL_CONCURRENCY=1, the next file's health check waits for the batch in flight.

    It reaches the same endpoint before the parse; a chat or search query
    embedding still goes through at once.
    """
    budgets = dict.fromkeys(LIMITER_NAMES, None) | {"embed_indexing": 1}
    monkeypatch.setattr(runtime, "_concurrency_limiter", LocalConcurrencyLimiter(budgets))
    embedder = _HeldEmbedder()
    pipeline = build_indexing_pipeline(
        parser=MagicMock(), chunker=MagicMock(), embedder=embedder, vector_store=MagicMock()
    )

    batch = asyncio.create_task(embed_stage({"chunks": [Chunk(text="batch", partition="p")]}, embedder))
    await _settle()
    check = asyncio.create_task(pipeline.check_embedder(None))
    await _settle()

    assert embedder.sent == ["batch"]
    # A query embedding takes no permit: it doesn't wait for the batch.
    assert await embedder.embed(["query"]) == [[0.0]]

    embedder.release.set()
    await asyncio.gather(batch, check)
    assert embedder.sent == ["batch", "query", "health check"]
