"""Unit tests for :class:`RetrievalService` (Phase 8C.1).

The searcher is faked (the service is constructed with a
``RetrievalSearcher`` stub, where the container injects a
``VectorStoreSearcher``). Default config uses the ``single`` retriever with
the reranker disabled, so the core pipeline path is exercised end-to-end
without inference services.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from core.config.indexation_pipeline import IndexationPipelineConfig
from core.config.retrieval_pipeline import RetrievalPipelineConfig
from core.models.chunk import Chunk
from core.models.preset import PartitionConfig
from core.models.query import Query, SearchQueries
from core.retrieval.trace import RetrievalTraceBuilder
from core.utils.consts import MAX_RERANK_CANDIDATES
from core.utils.exceptions import PartitionNotFoundError, ServiceUnavailableError
from di.retrieval import create_retrieval_service
from services.orchestrators.retrieval_service import RetrievalService
from services.storage.vector_store_searcher import VectorStoreSearcher


def _chunk(cid: str, text: str = "t") -> Chunk:
    return Chunk(id=cid, text=text, metadata={"_id": cid})


class FakeSearcher:
    def __init__(self):
        self.search_calls: list[dict] = []
        self.search_result: list[Chunk] = []
        self.related_result: list[Chunk] = []
        self.ancestor_result: list[Chunk] = []
        self.surrounding_calls: list[dict] = []
        self.surrounding_result: list[Chunk] = []
        self.search_error: Exception | None = None

    async def search(self, **kwargs):
        self.search_calls.append(kwargs)
        if self.search_error is not None:
            raise self.search_error
        return list(self.search_result)

    async def get_surrounding_chunks(self, **kwargs):
        self.surrounding_calls.append(kwargs)
        return list(self.surrounding_result)

    async def get_related_chunks(self, **kwargs):
        return list(self.related_result)

    async def get_ancestor_chunks(self, **kwargs):
        return list(self.ancestor_result)


def _config(rtype: str = "single", reranker_enabled: bool = False) -> SimpleNamespace:
    return SimpleNamespace(
        retriever=SimpleNamespace(
            type=rtype,
            top_k=6,
            similarity_threshold=0.5,
            with_surrounding_chunks=False,
            include_related=False,
            include_ancestors=False,
            related_limit=10,
            max_ancestor_depth=None,
            allow_filterless_fallback=True,
            max_partition_concurrency=16,
        ),
        reranker=SimpleNamespace(enabled=reranker_enabled, top_k=5),
        partitions={},
        models=SimpleNamespace(reranker={}),
    )


def _partition(
    *,
    name: str = "tenant-a",
    embedder: str = "embed-a",
    retrieval: RetrievalPipelineConfig | None = None,
    chat_llm: str | None = None,
) -> PartitionConfig:
    return PartitionConfig(
        name=name,
        embedder=embedder,
        indexation=IndexationPipelineConfig(),
        retrieval=retrieval or RetrievalPipelineConfig(),
        chat_llm=chat_llm,
    )


class FakeReranker:
    def __init__(self):
        self.calls: list[dict] = []

    async def rerank(self, *, query, documents, top_k):
        self.calls.append({"query": query, "documents": documents, "top_k": top_k})
        return [(idx, 1.0) for idx in range(len(documents))]


def _svc(searcher, *, rtype="single", reranker_enabled=False) -> RetrievalService:
    return create_retrieval_service(
        searcher=searcher,
        reranker=None,
        config=_config(rtype, reranker_enabled),
    )


async def _retrieve(svc: RetrievalService, *, query: Query, **kwargs):
    """One query through ``retrieve_multi``, the path chat and completions take."""
    return await svc.retrieve_multi(search_queries=SearchQueries(query_list=[query]), **kwargs)


def _svc_with_partition_p(searcher) -> RetrievalService:
    """A service whose partition cache holds ``p``, retrieved with the default searcher."""
    cfg = _config()
    cfg.partitions = {"p": _partition(name="p", embedder="default")}
    return create_retrieval_service(searcher=searcher, reranker=None, config=cfg)


# --------------------------------------------------------------------------- #
# search() — powers routers/search.py
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_search_normalizes_str_partition_and_passes_params():
    s = FakeSearcher()
    s.search_result = [_chunk("1"), _chunk("2")]
    out = await _svc(s).search(
        text="hello",
        partitions="p1",
        top_k=7,
        similarity_threshold=0.8,
        filter="file_id == 'x'",
        filter_params={"a": 1},
    )
    assert [c.id for c in out] == ["1", "2"]
    call = s.search_calls[0]
    assert call["partition"] == ["p1"]  # str normalized to list
    assert call["query"] == "hello"
    assert call["top_k"] == 7
    assert call["similarity_threshold"] == 0.8
    assert call["filter"] == "file_id == 'x'"
    assert call["filter_params"] == {"a": 1}
    assert call["with_surrounding_chunks"] is True


@pytest.mark.asyncio
async def test_search_no_expansion_when_flags_off():
    s = FakeSearcher()
    s.search_result = [_chunk("1")]
    s.related_result = [_chunk("rel")]
    out = await _svc(s).search(text="q", partitions=["p"], top_k=5, similarity_threshold=0.5)
    assert [c.id for c in out] == ["1"]  # related NOT included


@pytest.mark.asyncio
async def test_search_expands_related_when_requested():
    s = FakeSearcher()
    # The core expand helper only fetches related chunks for source
    # chunks that carry both a partition and a relationship_id.
    src = Chunk(id="1", text="t", partition="p", metadata={"_id": "1", "relationship_id": "r1"})
    s.search_result = [src]
    s.related_result = [_chunk("rel")]
    out = await _svc(s).search(
        text="q",
        partitions=["p"],
        top_k=5,
        similarity_threshold=0.5,
        include_related=True,
        related_limit=3,
    )
    ids = {c.id for c in out}
    assert "1" in ids and "rel" in ids


def _embedder_svc(
    partitions: dict[str, str], fields: dict[str, str], *, reranker_enabled: bool = False, reranker_factory=None
):
    """A service whose partitions map to embedders, and embedders to vector fields.

    Returns the service, the default searcher and one searcher per embedder name.
    """
    cfg = _config(reranker_enabled=reranker_enabled)
    cfg.partitions = {name: _partition(name=name, embedder=embedder) for name, embedder in partitions.items()}
    cfg.models = SimpleNamespace(
        reranker={}, embedder={name: SimpleNamespace(vector_field=field) for name, field in fields.items()}
    )
    searchers: dict[str, FakeSearcher] = {}
    default_searcher = FakeSearcher()
    svc = create_retrieval_service(
        searcher=default_searcher,
        reranker=None,
        config=cfg,
        searcher_factory=lambda name: searchers.setdefault(name, FakeSearcher()),
        reranker_factory=reranker_factory,
    )
    return svc, default_searcher, searchers


@pytest.mark.asyncio
async def test_search_uses_the_partition_embedder():
    # The default embedder's field holds no vectors of this partition.
    svc, default_searcher, searchers = _embedder_svc({"p1": "embed-a"}, {"embed-a": "vector_embed_a"})
    searchers["embed-a"] = FakeSearcher()
    searchers["embed-a"].search_result = [_chunk("a")]

    out = await svc.search(text="q", partitions="p1", top_k=5, similarity_threshold=0.5)

    assert [c.id for c in out] == ["a"]
    assert default_searcher.search_calls == []
    call = searchers["embed-a"].search_calls[0]
    assert call["partition"] == ["p1"]
    assert call["with_surrounding_chunks"] is True


class SwappingPresetService:
    """Another process completed a swap of every partition onto *embedder*; a refresh loads it."""

    def __init__(self, config, embedder: str) -> None:
        self.config, self.embedder, self.refreshes = config, embedder, 0

    async def try_refresh_if_stale(self) -> None:
        self.refreshes += 1
        self.config.partitions = {
            name: _partition(name=name, embedder=self.embedder) for name in self.config.partitions
        }


@pytest.mark.asyncio
async def test_search_reloads_an_embedder_switched_by_another_process():
    svc, _, searchers = _embedder_svc({"p1": "embed-a"}, {"embed-a": "vector_embed_a", "embed-b": "vector_embed_b"})
    svc._preset_service = SwappingPresetService(svc._config, "embed-b")

    await svc.search(text="q", partitions="p1", top_k=5, similarity_threshold=0.5)

    assert list(searchers) == ["embed-b"]


@pytest.mark.asyncio
async def test_retrieve_reloads_an_embedder_switched_by_another_process():
    svc, _, searchers = _embedder_svc({"p1": "embed-a"}, {"embed-a": "vector_embed_a", "embed-b": "vector_embed_b"})
    svc._preset_service = SwappingPresetService(svc._config, "embed-b")

    await svc.retrieve_multi(partitions=["p1"], search_queries=SearchQueries(query_list=[Query(query="q")]))

    assert list(searchers) == ["embed-b"]


@pytest.mark.asyncio
async def test_search_across_embedders_fuses_hits_then_adds_surrounding():
    svc, _, searchers = _embedder_svc(
        {"p1": "embed-a", "p2": "embed-b"}, {"embed-a": "vector_embed_a", "embed-b": "vector_embed_b"}
    )
    searchers["embed-a"] = FakeSearcher()
    searchers["embed-a"].search_result = [_chunk("a1"), _chunk("a2")]
    searchers["embed-a"].surrounding_result = [_chunk("a1-next"), _chunk("b1")]
    searchers["embed-b"] = FakeSearcher()
    searchers["embed-b"].search_result = [_chunk("b1"), _chunk("b2")]

    out = await svc.search(
        text="q",
        partitions=["p1", "p2"],
        top_k=3,
        similarity_threshold=0.5,
        filter_params={"file_id": ["f"]},
    )

    # Each field is searched once with its own partitions and no surrounding
    # chunks, so neighbours cannot take a hit's place in the top_k.
    for name, partitions in (("embed-a", ["p1"]), ("embed-b", ["p2"])):
        (call,) = searchers[name].search_calls
        assert call["partition"] == partitions
        assert call["top_k"] == 3
        assert call["with_surrounding_chunks"] is False
    # Hits interleave by rank and are cut to top_k; neighbours follow, once.
    assert [c.id for c in out] == ["a1", "b1", "a2", "a1-next"]
    (surrounding_call,) = searchers["embed-a"].surrounding_calls
    assert [c.id for c in surrounding_call["chunks"]] == ["a1", "b1", "a2"]
    assert surrounding_call["allowed_file_ids"] == ["f"]


@pytest.mark.asyncio
async def test_search_merges_raw_trace_across_embedder_groups():
    svc, _, searchers = _embedder_svc(
        {"p1": "embed-a", "p2": "embed-b"}, {"embed-a": "vector_embed_a", "embed-b": "vector_embed_b"}
    )
    trace = RetrievalTraceBuilder("request-1", "q")

    for searcher in (searchers.setdefault("embed-a", FakeSearcher()), searchers.setdefault("embed-b", FakeSearcher())):

        async def traced_search(_searcher=searcher, **kwargs):
            _searcher.search_calls.append(kwargs)
            kwargs["trace"].record_stage("dense_before_threshold", status="complete", candidates=[])
            return []

        searcher.search = traced_search

    await svc.search(text="q", partitions=["p1", "p2"], top_k=5, similarity_threshold=0.5, trace=trace)

    assert trace.stages["original_query"].status == "complete"
    assert trace.stages["dense_before_threshold"].status == "unavailable"
    assert len(trace.query_traces) == 2
    assert {child.partition for child in trace.query_traces} == {"p1", "p2"}
    assert all(
        next(stage for stage in child.stages if stage.name == "dense_before_threshold").status == "complete"
        for child in trace.query_traces
    )
    assert all(call["trace"] is not trace for searcher in searchers.values() for call in searcher.search_calls)


@pytest.mark.asyncio
async def test_search_records_pre_top_k_partition_fusion_candidates():
    svc, _, searchers = _embedder_svc(
        {"p1": "embed-a", "p2": "embed-b"}, {"embed-a": "vector_embed_a", "embed-b": "vector_embed_b"}
    )
    searchers.setdefault("embed-a", FakeSearcher()).search_result = [_chunk("a1")]
    searchers.setdefault("embed-b", FakeSearcher()).search_result = [_chunk("b1")]
    trace = RetrievalTraceBuilder("request-1", "q")

    results = await svc.search(text="q", partitions=["p1", "p2"], top_k=1, similarity_threshold=0.5, trace=trace)

    assert [chunk.id for chunk in results] == ["a1"]
    fused = trace.stages["partition_fused"]
    assert fused.status == "complete"
    assert fused.candidate_count == 2
    assert [candidate.id for candidate in fused.candidates] == ["a1", "b1"]
    assert fused.candidates[0].removal_reason is None
    assert fused.candidates[1].removal_reason.code == "partition_top_k"


@pytest.mark.asyncio
async def test_search_keeps_the_default_alias_and_its_embedder_in_one_search():
    # "default" points at embed-a: both write the same field.
    svc, _, searchers = _embedder_svc(
        {"p1": "default", "p2": "embed-a"}, {"default": "vector_embed_a", "embed-a": "vector_embed_a"}
    )

    await svc.search(text="q", partitions=["p1", "p2"], top_k=5, similarity_threshold=0.5)

    assert list(searchers) == ["default"]
    (call,) = searchers["default"].search_calls
    assert call["partition"] == ["p1", "p2"]
    assert call["with_surrounding_chunks"] is True


@pytest.mark.asyncio
async def test_search_all_on_one_embedder_stays_unscoped():
    svc, _, searchers = _embedder_svc({"p1": "embed-a", "p2": "embed-a"}, {"embed-a": "vector_embed_a"})

    await svc.search(text="q", partitions=["all"], top_k=5, similarity_threshold=0.5)

    assert searchers["embed-a"].search_calls[0]["partition"] == ["all"]


@pytest.mark.asyncio
async def test_search_all_expands_per_embedder():
    svc, _, searchers = _embedder_svc(
        {"p1": "embed-a", "p2": "embed-b", "p3": "embed-a"},
        {"embed-a": "vector_embed_a", "embed-b": "vector_embed_b"},
    )

    await svc.search(text="q", partitions=["all"], top_k=5, similarity_threshold=0.5)

    assert searchers["embed-a"].search_calls[0]["partition"] == ["p1", "p3"]
    assert searchers["embed-b"].search_calls[0]["partition"] == ["p2"]


@pytest.mark.asyncio
async def test_search_across_embedders_drops_a_failing_one():
    svc, _, searchers = _embedder_svc(
        {"p1": "embed-a", "p2": "embed-b"}, {"embed-a": "vector_embed_a", "embed-b": "vector_embed_b"}
    )
    searchers["embed-a"] = FakeSearcher()
    searchers["embed-a"].search_result = [_chunk("a1")]
    searchers["embed-b"] = FakeSearcher()
    searchers["embed-b"].search_error = RuntimeError("embedder down")

    out = await svc.search(text="q", partitions=["p1", "p2"], top_k=5, similarity_threshold=0.5)

    assert [c.id for c in out] == ["a1"]


@pytest.mark.asyncio
async def test_search_across_embedders_records_failed_group_in_child_trace():
    svc, _, searchers = _embedder_svc(
        {"p1": "embed-a", "p2": "embed-b"}, {"embed-a": "vector_embed_a", "embed-b": "vector_embed_b"}
    )
    searchers["embed-a"] = FakeSearcher()
    searchers["embed-a"].search_result = [_chunk("a1")]
    searchers["embed-b"] = FakeSearcher()
    searchers["embed-b"].search_error = RuntimeError("embedder down")
    trace = RetrievalTraceBuilder("request-1", "q")

    out = await svc.search(text="q", partitions=["p1", "p2"], top_k=5, similarity_threshold=0.5, trace=trace)

    assert [chunk.id for chunk in out] == ["a1"]
    traces_by_partition = {child.partition: child for child in trace.query_traces}
    failed_errors = traces_by_partition["p2"].errors
    assert any(error.stage == "partition_search" and error.kind == "RuntimeError" for error in failed_errors)
    assert traces_by_partition["p1"].errors == []


@pytest.mark.asyncio
async def test_search_across_embedders_keeps_hits_when_surrounding_lookup_fails():
    svc, _, searchers = _embedder_svc(
        {"p1": "embed-a", "p2": "embed-b"}, {"embed-a": "vector_embed_a", "embed-b": "vector_embed_b"}
    )
    # The first group's searcher also reads the neighbours; its backend is down.
    searchers["embed-a"] = FakeSearcher()
    searchers["embed-a"].search_error = RuntimeError("milvus down")

    async def _fail(**kwargs):
        raise RuntimeError("milvus down")

    searchers["embed-a"].get_surrounding_chunks = _fail
    searchers["embed-b"] = FakeSearcher()
    searchers["embed-b"].search_result = [_chunk("b1")]

    out = await svc.search(text="q", partitions=["p1", "p2"], top_k=5, similarity_threshold=0.5)

    assert [c.id for c in out] == ["b1"]


class ReversingReranker:
    """Ranks the last candidate first, scoring by rank."""

    def __init__(self):
        self.calls: list[dict] = []

    async def rerank(self, *, query, documents, top_k):
        self.calls.append({"query": query, "documents": documents, "top_k": top_k})
        order = list(reversed(range(len(documents))))
        return [(idx, 1.0 - rank / 10) for rank, idx in enumerate(order)]


@pytest.mark.asyncio
async def test_search_rerank_fetches_candidates_reorders_and_cuts_to_top_k():
    s = FakeSearcher()
    s.search_result = [_chunk("1", "one"), _chunk("2", "two"), _chunk("3", "three")]
    reranker = ReversingReranker()
    svc = create_retrieval_service(searcher=s, reranker=reranker, config=_config(reranker_enabled=True))

    out = await svc.search(
        text="hello", partitions="p1", top_k=2, similarity_threshold=0.5, rerank=True, rerank_candidates=30
    )

    assert [c.id for c in out] == ["3", "2"]
    assert [c.rerank_score for c in out] == [1.0, 0.9]
    assert reranker.calls == [{"query": "hello", "documents": ["one", "two", "three"], "top_k": None}]
    call = s.search_calls[0]
    assert call["top_k"] == 30
    # Only the requested candidates reach the reranker, not their neighbours.
    assert call["with_surrounding_chunks"] is False


@pytest.mark.asyncio
async def test_search_rerank_records_the_rerank_stages_in_the_trace():
    s = FakeSearcher()
    s.search_result = [_chunk("1", "one"), _chunk("2", "two"), _chunk("3", "three")]
    svc = create_retrieval_service(searcher=s, reranker=ReversingReranker(), config=_config(reranker_enabled=True))
    trace = RetrievalTraceBuilder("request-1", "hello")

    out = await svc.search(
        text="hello", partitions="p1", top_k=2, similarity_threshold=0.5, rerank=True, rerank_candidates=3, trace=trace
    )

    assert [c.id for c in out] == ["3", "2"]
    pre, post, final = (trace.stages[name] for name in ("pre_rerank", "post_rerank", "final"))
    # Same shape as RetrieverPipeline.retrieve_docs: pre_rerank marks what the
    # cut removed, post_rerank holds what was kept.
    assert (pre.status, pre.candidate_count, [c.id for c in pre.candidates]) == ("complete", 3, ["1", "2", "3"])
    assert [c.removal_reason.code if c.removal_reason else None for c in pre.candidates] == [
        "reranker_top_n",
        None,
        None,
    ]
    assert (post.status, post.candidate_count, [c.id for c in post.candidates]) == ("complete", 2, ["3", "2"])
    assert [c.scores["reranker"] for c in post.candidates] == [1.0, 0.9]
    assert post.duration_seconds is not None
    assert "reranking" in trace.timings
    assert [c.id for c in final.candidates] == ["3", "2"]


@pytest.mark.asyncio
async def test_search_rerank_survives_a_trace_failure():
    s = FakeSearcher()
    s.search_result = [_chunk("1", "one"), _chunk("2", "two")]
    svc = create_retrieval_service(searcher=s, reranker=ReversingReranker(), config=_config(reranker_enabled=True))
    trace = RetrievalTraceBuilder("request-1", "hello")
    original = trace.record_stage

    def failing_record_stage(name, **kwargs):
        if name in {"pre_rerank", "post_rerank"}:
            raise RuntimeError("trace broke")
        return original(name, **kwargs)

    trace.record_stage = failing_record_stage

    out = await svc.search(text="hello", partitions="p1", top_k=1, similarity_threshold=0.5, rerank=True, trace=trace)

    assert [c.id for c in out] == ["2"]
    assert {error.stage for error in trace.errors} >= {"pre_rerank", "post_rerank"}


@pytest.mark.asyncio
async def test_search_rerank_candidates_default_to_retriever_top_k_and_never_below_top_k():
    s = FakeSearcher()
    svc = create_retrieval_service(searcher=s, reranker=ReversingReranker(), config=_config(reranker_enabled=True))

    await svc.search(text="q", partitions=["p1", "p2"], top_k=2, similarity_threshold=0.5, rerank=True)
    await svc.search(text="q", partitions=["p1"], top_k=40, similarity_threshold=0.5, rerank=True, rerank_candidates=10)

    assert [call["top_k"] for call in s.search_calls] == [6, 40]


@pytest.mark.asyncio
async def test_search_rerank_candidates_are_capped():
    s = FakeSearcher()
    svc = create_retrieval_service(searcher=s, reranker=ReversingReranker(), config=_config(reranker_enabled=True))

    # A direct caller bypasses the router's bound, and a top_k above the cap
    # would otherwise raise the candidate count past it.
    await svc.search(
        text="q",
        partitions=["p1"],
        top_k=5,
        similarity_threshold=0.5,
        rerank=True,
        rerank_candidates=MAX_RERANK_CANDIDATES + 1,
    )
    await svc.search(
        text="q", partitions=["p1"], top_k=MAX_RERANK_CANDIDATES * 2, similarity_threshold=0.5, rerank=True
    )

    assert [call["top_k"] for call in s.search_calls] == [MAX_RERANK_CANDIDATES, MAX_RERANK_CANDIDATES]


@pytest.mark.asyncio
async def test_search_rerank_uses_single_partition_preset():
    s = FakeSearcher()
    s.search_result = [_chunk("1")]
    reranker_calls: list[str] = []
    cfg = _config(reranker_enabled=True)
    cfg.partitions = {
        "tenant-a": _partition(
            # With the deployment's reranker enabled, enable_reranker only
            # governs the chat pipeline: an explicit rerank=true still reranks.
            retrieval=RetrievalPipelineConfig(top_k=25, enable_reranker=False, reranker="fast-ranker")
        ),
        "tenant-b": _partition(name="tenant-b"),
    }
    svc = create_retrieval_service(
        searcher=s,
        reranker=None,
        config=cfg,
        reranker_factory=lambda name: reranker_calls.append(name) or ReversingReranker(),
    )

    await svc.search(text="q", partitions=["tenant-a"], top_k=5, similarity_threshold=0.5, rerank=True)
    await svc.search(text="q", partitions=["tenant-a", "tenant-b"], top_k=5, similarity_threshold=0.5, rerank=True)

    # One partition: its preset. Several: one list, so the default reranker.
    assert reranker_calls == ["fast-ranker", "default"]
    assert [call["top_k"] for call in s.search_calls] == [25, 6]


@pytest.mark.asyncio
async def test_search_rerank_keeps_expansion_after_the_cut():
    s = FakeSearcher()
    s.search_result = [
        Chunk(id="1", text="t", partition="p", metadata={"_id": "1", "relationship_id": "r1"}),
        Chunk(id="2", text="t", partition="p", metadata={"_id": "2", "relationship_id": "r1"}),
    ]
    s.related_result = [_chunk("rel")]
    svc = create_retrieval_service(searcher=s, reranker=ReversingReranker(), config=_config(reranker_enabled=True))

    out = await svc.search(
        text="q", partitions=["p"], top_k=1, similarity_threshold=0.5, rerank=True, include_related=True
    )

    assert [c.id for c in out] == ["2", "rel"]
    assert not hasattr(out[1], "rerank_score")


@pytest.mark.asyncio
async def test_search_rerank_without_reranker_is_rejected_before_searching():
    s = FakeSearcher()
    with pytest.raises(ServiceUnavailableError) as exc:
        await _svc(s, reranker_enabled=True).search(
            text="q", partitions=["p"], top_k=5, similarity_threshold=0.5, rerank=True
        )

    assert exc.value.status_code == 503
    assert exc.value.code == "RERANKER_UNAVAILABLE"
    assert s.search_calls == []


@pytest.mark.asyncio
async def test_search_rerank_with_reranker_disabled_is_rejected_even_if_the_catalog_has_one():
    # A deployment with reranker.enabled=false still seeds the reranker endpoint
    # into the catalog (Helm points RERANKER_BASE_URL at a Service that doesn't
    # exist), so a resolvable "default" reranker proves nothing: the request
    # must fail as unavailable, not with a connection error after the search.
    s = FakeSearcher()
    reranker = ReversingReranker()
    cfg = _config(reranker_enabled=False)
    # Seeded retrieval presets inherit reranker.enabled, so neither partition opts in.
    off = RetrievalPipelineConfig(enable_reranker=False)
    cfg.partitions = {"tenant-a": _partition(retrieval=off), "tenant-b": _partition(name="tenant-b", retrieval=off)}
    svc = create_retrieval_service(searcher=s, reranker=None, config=cfg, reranker_factory=lambda name: reranker)

    for partitions in (["tenant-a"], ["tenant-a", "tenant-b"], ["unknown"]):
        with pytest.raises(ServiceUnavailableError) as exc:
            await svc.search(text="q", partitions=partitions, top_k=5, similarity_threshold=0.5, rerank=True)
        assert exc.value.code == "RERANKER_UNAVAILABLE"

    assert s.search_calls == []
    assert reranker.calls == []


@pytest.mark.asyncio
async def test_search_rerank_with_reranker_disabled_honours_the_partition_opt_in():
    s = FakeSearcher()
    s.search_result = [_chunk("1", "one"), _chunk("2", "two")]
    reranker_calls: list[str] = []
    cfg = _config(reranker_enabled=False)
    cfg.partitions = {
        "opted-in": _partition(name="opted-in", retrieval=RetrievalPipelineConfig(enable_reranker=True, reranker="r")),
        "other": _partition(name="other", retrieval=RetrievalPipelineConfig(enable_reranker=True)),
    }
    svc = create_retrieval_service(
        searcher=s,
        reranker=None,
        config=cfg,
        reranker_factory=lambda name: reranker_calls.append(name) or ReversingReranker(),
    )

    out = await svc.search(text="q", partitions=["opted-in"], top_k=1, similarity_threshold=0.5, rerank=True)
    # The opt-in is per partition: a search spanning several partitions reranks
    # one list with the default reranker, which the deployment has disabled.
    with pytest.raises(ServiceUnavailableError):
        await svc.search(text="q", partitions=["opted-in", "other"], top_k=1, similarity_threshold=0.5, rerank=True)

    assert [c.id for c in out] == ["2"]
    assert reranker_calls == ["r"]
    assert len(s.search_calls) == 1


@pytest.mark.asyncio
# The fused list is cut on a separate path when the trace is on.
@pytest.mark.parametrize("traced", [False, True])
async def test_search_rerank_across_embedders_reranks_the_fused_candidates(traced):
    reranker = ReversingReranker()
    svc, _, searchers = _embedder_svc(
        {"p1": "embed-a", "p2": "embed-b"},
        {"embed-a": "vector_embed_a", "embed-b": "vector_embed_b"},
        reranker_enabled=True,
        reranker_factory=lambda name: reranker,
    )
    searchers["embed-a"] = FakeSearcher()
    searchers["embed-a"].search_result = [_chunk("a1"), _chunk("a2")]
    searchers["embed-b"] = FakeSearcher()
    searchers["embed-b"].search_result = [_chunk("b1"), _chunk("b2")]

    out = await svc.search(
        text="q",
        partitions=["p1", "p2"],
        top_k=2,
        similarity_threshold=0.5,
        rerank=True,
        rerank_candidates=3,
        trace=RetrievalTraceBuilder("request-1", "q") if traced else None,
    )

    for name in ("embed-a", "embed-b"):
        (call,) = searchers[name].search_calls
        assert call["top_k"] == 3
        assert call["with_surrounding_chunks"] is False
    # The fused list is cut to the candidates, reranked, then cut to top_k.
    assert len(reranker.calls[0]["documents"]) == 3
    assert [c.id for c in out] == ["a2", "b1"]
    assert searchers["embed-a"].surrounding_calls == []


# --------------------------------------------------------------------------- #
# retrieve_multi / fuse — chat and completions
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_retrieve_single_query_via_pipeline():
    s = FakeSearcher()
    s.search_result = [_chunk("a"), _chunk("b")]
    out = await _retrieve(_svc_with_partition_p(s), partitions=["p"], query=Query(query="hi"))
    assert [c.id for c in out] == ["a", "b"]


@pytest.mark.asyncio
async def test_retrieve_multi_fuses_subqueries():
    s = FakeSearcher()
    s.search_result = [_chunk("a"), _chunk("b")]
    sq = SearchQueries(query_list=[Query(query="q1"), Query(query="q2")])
    out = await _svc_with_partition_p(s).retrieve_multi(partitions=["p"], search_queries=sq)
    assert {c.id for c in out} == {"a", "b"}


@pytest.mark.asyncio
async def test_retrieve_multi_with_no_partition_searches_nothing():
    """A user with no partition on ``openrag-all``: never a search over every partition."""
    s = FakeSearcher()
    s.search_result = [_chunk("of another user")]

    out = await _svc_with_partition_p(s).retrieve_multi(
        partitions=[], search_queries=SearchQueries(query_list=[Query(query="q1"), Query(query="q2")])
    )

    assert out == []
    assert s.search_calls == []


def test_fuse_rrf_merges_and_dedupes():
    a, b, c = _chunk("a"), _chunk("b"), _chunk("c")
    fused = RetrievalService.fuse([[a, b], [b, c]])
    ids = [x.id for x in fused]
    assert set(ids) == {"a", "b", "c"}
    assert ids[0] == "b"  # appears in both lists -> highest RRF score


def test_fuse_respects_top_k():
    a, b, c = _chunk("a"), _chunk("b"), _chunk("c")
    assert len(RetrievalService.fuse([[a, b], [b, c]], top_k=2)) == 2


# --------------------------------------------------------------------------- #
# Phase 14J.1 — per-partition retrieval pipeline config
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_retrieve_uses_partition_retrieval_config_and_named_reranker():
    s = FakeSearcher()
    s.search_result = [_chunk("a"), _chunk("b"), _chunk("c")]
    reranker = FakeReranker()
    searcher_calls: list[str] = []
    reranker_calls: list[str] = []
    cfg = _config()
    cfg.partitions = {
        "tenant-a": _partition(
            retrieval=RetrievalPipelineConfig(
                top_k=3,
                top_n=2,
                similarity_threshold=0.77,
                include_related=False,
                include_ancestors=False,
                enable_reranker=True,
                reranker="fast-ranker",
            )
        )
    }

    svc = create_retrieval_service(
        searcher=s,
        reranker=None,
        config=cfg,
        searcher_factory=lambda name: searcher_calls.append(name) or s,
        reranker_factory=lambda name: reranker_calls.append(name) or reranker,
    )

    out = await _retrieve(svc, partitions=["tenant-a"], query=Query(query="hello"))

    assert [c.id for c in out] == ["a", "b"]
    assert searcher_calls == ["embed-a"]
    assert reranker_calls == ["fast-ranker"]
    assert reranker.calls[0]["query"] == "hello"
    call = s.search_calls[0]
    assert call["partition"] == ["tenant-a"]
    assert call["top_k"] == 3
    assert call["similarity_threshold"] == 0.77


@pytest.mark.asyncio
async def test_retrieve_falls_back_to_default_reranker_when_preset_stale():
    """A partition's ``reranker`` preset can go stale (renamed/deleted after
    assignment — this field has no create/PATCH-time validation, unlike
    ``chat_llm``). The stale name must fall back to the catalog default
    instead of raising."""
    s = FakeSearcher()
    s.search_result = [_chunk("a")]
    default_reranker = FakeReranker()
    reranker_calls: list[str] = []

    def factory(name: str):
        reranker_calls.append(name)
        if name == "default":
            return default_reranker
        raise KeyError(name)

    cfg = _config()
    cfg.partitions = {
        "tenant-a": _partition(retrieval=RetrievalPipelineConfig(enable_reranker=True, reranker="stale-ranker"))
    }

    svc = create_retrieval_service(
        searcher=s,
        reranker=None,
        config=cfg,
        reranker_factory=factory,
    )

    out = await _retrieve(svc, partitions=["tenant-a"], query=Query(query="hello"))

    assert [c.id for c in out] == ["a"]
    assert reranker_calls == ["stale-ranker", "default"]
    assert default_reranker.calls[0]["query"] == "hello"


@pytest.mark.asyncio
async def test_retrieve_falls_back_to_legacy_reranker_when_no_catalog_default():
    """No ``is_default`` reranker endpoint registered yet — fall back to the
    static reranker built at startup instead of raising."""
    s = FakeSearcher()
    s.search_result = [_chunk("a")]
    legacy_reranker = FakeReranker()

    cfg = _config()
    cfg.partitions = {"tenant-a": _partition(retrieval=RetrievalPipelineConfig(enable_reranker=True))}

    svc = create_retrieval_service(
        searcher=s,
        reranker=legacy_reranker,
        config=cfg,
        reranker_factory=lambda name: (_ for _ in ()).throw(KeyError(name)),
    )

    out = await _retrieve(svc, partitions=["tenant-a"], query=Query(query="hello"))

    assert [c.id for c in out] == ["a"]
    assert legacy_reranker.calls[0]["query"] == "hello"


@pytest.mark.asyncio
async def test_retrieve_uses_partition_searcher_factory_for_named_embedder():
    default_searcher = FakeSearcher()
    tenant_searcher = FakeSearcher()
    tenant_searcher.search_result = [_chunk("tenant")]
    searcher_names: list[str] = []
    cfg = _config()
    cfg.partitions = {"tenant-a": _partition(embedder="embed-a")}

    svc = create_retrieval_service(
        searcher=default_searcher,
        reranker=None,
        config=cfg,
        searcher_factory=lambda name: searcher_names.append(name) or tenant_searcher,
    )

    out = await _retrieve(svc, partitions=["tenant-a"], query=Query(query="hello"))

    assert [c.id for c in out] == ["tenant"]
    assert searcher_names == ["embed-a"]
    assert default_searcher.search_calls == []
    assert tenant_searcher.search_calls[0]["partition"] == ["tenant-a"]


@pytest.mark.asyncio
async def test_retrieve_rejects_unknown_partition_when_partition_configs_exist():
    cfg = _config()
    cfg.partitions = {"tenant-a": _partition()}
    svc = create_retrieval_service(searcher=FakeSearcher(), reranker=None, config=cfg)

    with pytest.raises(PartitionNotFoundError, match="tenant-b"):
        await _retrieve(svc, partitions=["tenant-b"], query=Query(query="hello"))


# --- #708: "all" must expand to per-partition pipelines (right embedder + top_n) ---


@pytest.mark.asyncio
async def test_retrieve_all_expands_to_per_partition_embedders():
    """Super-admin `openrag-all` reaches this layer as the literal ["all"].

    It previously collapsed to the default-embedder legacy pipeline and searched
    partition=["all"], so a partition indexed with a named embedder was queried
    with the wrong model. It must instead fan out to one pipeline per partition,
    each using that partition's embedder — the path named-partition search
    already uses.
    """
    per_embedder: dict[str, FakeSearcher] = {}

    def factory(name: str) -> FakeSearcher:
        s = per_embedder.setdefault(name, FakeSearcher())
        s.search_result = [_chunk(f"{name}-hit")]
        return s

    default_searcher = FakeSearcher()
    cfg = _config()
    cfg.partitions = {
        "p1": _partition(name="p1", embedder="embed-1"),
        "p2": _partition(name="p2", embedder="embed-2"),
    }
    svc = create_retrieval_service(
        searcher=default_searcher,
        reranker=None,
        config=cfg,
        searcher_factory=factory,
    )

    out = await _retrieve(svc, partitions=["all"], query=Query(query="hello"))

    # Each partition searched with its OWN embedder, scoped to itself — never the
    # default searcher, never partition=["all"].
    assert set(per_embedder) == {"embed-1", "embed-2"}
    assert default_searcher.search_calls == []
    assert per_embedder["embed-1"].search_calls[0]["partition"] == ["p1"]
    assert per_embedder["embed-2"].search_calls[0]["partition"] == ["p2"]
    assert {c.id for c in out} == {"embed-1-hit", "embed-2-hit"}


@pytest.mark.asyncio
async def test_retrieve_all_applies_partition_top_n():
    """The reranker top_n was dropped on the `all` path (default_top_k was None).
    With expansion, each group's top_n truncates its results."""
    s = FakeSearcher()
    s.search_result = [_chunk("a"), _chunk("b"), _chunk("c")]
    reranker = FakeReranker()
    cfg = _config()
    cfg.partitions = {
        "solo": _partition(
            name="solo",
            retrieval=RetrievalPipelineConfig(top_k=3, top_n=2, enable_reranker=True, reranker="r"),
        )
    }
    svc = create_retrieval_service(
        searcher=s,
        reranker=None,
        config=cfg,
        searcher_factory=lambda name: s,
        reranker_factory=lambda name: reranker,
    )

    out = await _retrieve(svc, partitions=["all"], query=Query(query="hello"))

    assert [c.id for c in out] == ["a", "b"]  # truncated to top_n=2, not the full 3
    # One group: "all" is kept, so the search stays unscoped.
    assert s.search_calls[0]["partition"] == ["all"]


@pytest.mark.asyncio
async def test_unset_top_n_follows_global_reranker_top_k():
    """A preset without top_n truncates to the global reranker.top_k (RERANKER_TOP_K)."""
    s = FakeSearcher()
    s.search_result = [_chunk(c) for c in "abcdefg"]
    cfg = _config()  # reranker.top_k = 5
    cfg.partitions = {
        "solo": _partition(
            name="solo",
            retrieval=RetrievalPipelineConfig(
                top_k=7, enable_reranker=False, include_related=False, include_ancestors=False
            ),
        )
    }
    svc = create_retrieval_service(searcher=s, reranker=None, config=cfg, searcher_factory=lambda name: s)

    out = await _retrieve(svc, partitions=["solo"], query=Query(query="hello"))

    assert [c.id for c in out] == ["a", "b", "c", "d", "e"]


@pytest.mark.asyncio
async def test_retrieval_depth_override_preserves_preset_final_top_n():
    searcher = FakeSearcher()
    searcher.search_result = [_chunk(str(index)) for index in range(20)]
    cfg = _config()
    cfg.partitions = {
        "solo": _partition(
            name="solo",
            retrieval=RetrievalPipelineConfig(
                top_k=50,
                top_n=10,
                enable_reranker=False,
                include_related=False,
                include_ancestors=False,
            ),
        )
    }
    service = create_retrieval_service(
        searcher=searcher,
        reranker=None,
        config=cfg,
        searcher_factory=lambda _name: searcher,
    )
    results = await service.retrieve_multi(
        partitions=["solo"],
        search_queries=SearchQueries(query_list=[Query(query="question")]),
        top_k=None,
        retrieval_top_k=100,
    )

    assert len(results) == 10
    assert searcher.search_calls[0]["top_k"] == 100


@pytest.mark.asyncio
async def test_retrieve_all_searches_nothing_when_no_partition_exists():
    """With no partition config loaded, "all" names no partition: nothing is searched."""
    searcher = FakeSearcher()
    searcher.search_result = [_chunk("x")]
    svc = create_retrieval_service(searcher=searcher, reranker=None, config=_config())

    out = await _retrieve(svc, partitions=["all"], query=Query(query="hello"))

    assert out == []
    assert searcher.search_calls == []


@pytest.mark.asyncio
async def test_retrieve_a_partition_without_config_is_not_found():
    """A partition missing from the config cache is not searched with static settings."""
    searcher = FakeSearcher()
    svc = create_retrieval_service(searcher=searcher, reranker=None, config=_config())

    with pytest.raises(PartitionNotFoundError):
        await _retrieve(svc, partitions=["p"], query=Query(query="hello"))
    assert searcher.search_calls == []


# --- partitions on one embedder and one retrieval preset share a pipeline ---


def _grouping_svc(partitions: list[PartitionConfig], fields: dict[str, str], **kwargs):
    """A service over these partitions, with the embedders' vector fields.

    Returns the service and one searcher per embedder name.
    """
    cfg = _config()
    cfg.partitions = {p.name: p for p in partitions}
    cfg.models = SimpleNamespace(
        reranker={}, embedder={name: SimpleNamespace(vector_field=field) for name, field in fields.items()}
    )
    searchers: dict[str, FakeSearcher] = {}
    svc = create_retrieval_service(
        searcher=FakeSearcher(),
        reranker=None,
        config=cfg,
        searcher_factory=lambda name: searchers.setdefault(name, FakeSearcher()),
        **kwargs,
    )
    return svc, searchers


@pytest.mark.asyncio
async def test_retrieve_shares_one_pipeline_across_partitions_on_one_embedder_and_preset():
    reranker = FakeReranker()
    preset = RetrievalPipelineConfig(enable_reranker=True, reranker="r")
    svc, searchers = _grouping_svc(
        [_partition(name="p1", retrieval=preset), _partition(name="p2", retrieval=preset)],
        {"embed-a": "vector_embed_a"},
        reranker_factory=lambda name: reranker,
    )
    searchers["embed-a"] = FakeSearcher()
    searchers["embed-a"].search_result = [
        Chunk(id="a", text="from p1", partition="p1"),
        Chunk(id="b", text="from p2", partition="p2"),
    ]

    out = await _retrieve(svc, partitions=["p1", "p2"], query=Query(query="hello"))

    # One embedding and one search over both partitions, one rerank pass over
    # their pooled candidates: no per-partition lists to fuse by rank.
    (call,) = searchers["embed-a"].search_calls
    assert call["partition"] == ["p1", "p2"]
    (rerank_call,) = reranker.calls
    assert rerank_call["documents"] == ["from p1", "from p2"]
    assert [c.id for c in out] == ["a", "b"]


@pytest.mark.asyncio
async def test_retrieve_all_on_one_embedder_and_preset_stays_unscoped():
    svc, searchers = _grouping_svc(
        [_partition(name="p1"), _partition(name="p2")],
        {"embed-a": "vector_embed_a"},
    )

    await _retrieve(svc, partitions=["all"], query=Query(query="hello"))

    (call,) = searchers["embed-a"].search_calls
    assert call["partition"] == ["all"]


@pytest.mark.asyncio
async def test_retrieve_all_groups_partitions_per_embedder():
    svc, searchers = _grouping_svc(
        [
            _partition(name="p1", embedder="embed-a"),
            _partition(name="p2", embedder="embed-b"),
            _partition(name="p3", embedder="embed-a"),
        ],
        {"embed-a": "vector_embed_a", "embed-b": "vector_embed_b"},
    )

    await svc.retrieve_multi(partitions=["all"], search_queries=SearchQueries(query_list=[Query(query="hello")]))

    assert [c["partition"] for c in searchers["embed-a"].search_calls] == [["p1", "p3"]]
    assert [c["partition"] for c in searchers["embed-b"].search_calls] == [["p2"]]


@pytest.mark.asyncio
async def test_retrieve_keeps_the_default_alias_and_its_embedder_in_one_pipeline():
    # "default" points at embed-a: both write the same field.
    svc, searchers = _grouping_svc(
        [_partition(name="p1", embedder="default"), _partition(name="p2", embedder="embed-a")],
        {"default": "vector_embed_a", "embed-a": "vector_embed_a"},
    )

    await _retrieve(svc, partitions=["p1", "p2"], query=Query(query="hello"))

    assert list(searchers) == ["default"]
    (call,) = searchers["default"].search_calls
    assert call["partition"] == ["p1", "p2"]


@pytest.mark.asyncio
async def test_retrieve_splits_one_embedder_by_retrieval_preset():
    # Same embedder, but p2 keeps fewer results: each needs its own pipeline.
    svc, searchers = _grouping_svc(
        [
            _partition(name="p1"),
            _partition(name="p2", retrieval=RetrievalPipelineConfig(top_n=3)),
            _partition(name="p3"),
        ],
        {"embed-a": "vector_embed_a"},
    )

    groups = svc._pipeline_groups(["p1", "p2", "p3"])

    assert [(group.partitions, group.default_top_k) for group in groups] == [(("p1", "p3"), 5), (("p2",), 3)]
    await _retrieve(svc, partitions=["p1", "p2", "p3"], query=Query(query="hello"))
    assert [c["partition"] for c in searchers["embed-a"].search_calls] == [["p1", "p3"], ["p2"]]


def _embedding_svc(partitions: list[PartitionConfig], fields: dict[str, str]):
    """A service whose searchers are real ``VectorStoreSearcher``s over an empty store.

    Returns the service, the store and one embedder per embedder name.
    """
    store = MagicMock()
    store.search = AsyncMock(return_value=[])
    embedders: dict[str, MagicMock] = {}

    def embedder_for(name: str) -> MagicMock:
        if name not in embedders:
            embedder = MagicMock()
            embedder.embed_query = AsyncMock(side_effect=lambda texts: [[0.1] * 8 for _ in texts])
            embedders[name] = embedder
        return embedders[name]

    cfg = _config()
    cfg.partitions = {p.name: p for p in partitions}
    cfg.models = SimpleNamespace(
        reranker={}, embedder={name: SimpleNamespace(vector_field=field) for name, field in fields.items()}
    )
    svc = create_retrieval_service(
        searcher=FakeSearcher(),
        reranker=None,
        config=cfg,
        searcher_factory=lambda name: VectorStoreSearcher(
            vector_store=store,
            embedder=embedder_for(name),
            document_repo=MagicMock(),
            collection="col",
            vector_field=fields[name],
        ),
    )
    return svc, store, embedders


_DATED_QUERY = Query(query="hello", temporal_filters=[{"operator": ">=", "value": "2026-01-01T00:00:00+00:00"}])


@pytest.mark.asyncio
async def test_retrieve_embeds_the_query_once_per_vector_space():
    # p1 and p2 share an embedder but not a preset, so they search apart, and
    # each retries without the date filter that emptied its results: four
    # searches, one embedding.
    svc, store, embedders = _embedding_svc(
        [_partition(name="p1"), _partition(name="p2", retrieval=RetrievalPipelineConfig(top_n=3))],
        {"embed-a": "vector_embed_a"},
    )

    await _retrieve(svc, partitions=["p1", "p2"], query=_DATED_QUERY)

    assert store.search.await_count == 4
    embedders["embed-a"].embed_query.assert_awaited_once_with(["hello"])


@pytest.mark.asyncio
async def test_retrieve_multi_shares_embeddings_across_its_queries():
    svc, store, embedders = _embedding_svc(
        [_partition(name="p1"), _partition(name="p2", embedder="embed-b")],
        {"embed-a": "vector_embed_a", "embed-b": "vector_embed_b"},
    )

    await svc.retrieve_multi(
        partitions=["p1", "p2"], search_queries=SearchQueries(query_list=[_DATED_QUERY, _DATED_QUERY])
    )

    assert store.search.await_count == 8
    embedders["embed-a"].embed_query.assert_awaited_once_with(["hello"])
    embedders["embed-b"].embed_query.assert_awaited_once_with(["hello"])


@pytest.mark.asyncio
async def test_preset_fields_the_pipeline_does_not_read_do_not_split_partitions():
    no_rerank = {"enable_reranker": False}
    svc, _ = _grouping_svc(
        [
            _partition(name="p1", retrieval=RetrievalPipelineConfig(**no_rerank)),
            # Reranking is off, so which reranker is named does not matter.
            _partition(name="p2", retrieval=RetrievalPipelineConfig(**no_rerank, reranker="r")),
            # A stored preset of the removed hyde retriever retrieves like any other.
            _partition(
                name="p3",
                retrieval=RetrievalPipelineConfig(
                    **no_rerank, type="hyde", llm="llm-1", hyde_prompt_name="h", multi_query_prompt_name="m"
                ),
            ),
            # ChatService reads the contextualizer prompt, the pipeline does not.
            _partition(name="p4", retrieval=RetrievalPipelineConfig(**no_rerank, query_contextualizer_prompt_name="c")),
        ],
        {"embed-a": "vector_embed_a"},
    )

    plan = await svc.resolve_retrieval_plan(["p1", "p2", "p3", "p4"], contextualizer_prompt=_CONTEXTUALIZER_PROMPT)

    assert [group.partitions for group in plan.groups] == [("p1", "p2", "p3", "p4")]


@pytest.mark.asyncio
async def test_caller_overrides_merge_presets_that_differ_only_in_what_they_override():
    svc, _ = _grouping_svc(
        [
            _partition(name="p1"),
            _partition(
                name="p2",
                retrieval=RetrievalPipelineConfig(
                    top_k=20, similarity_threshold=0.3, reranker="r", include_related=False
                ),
            ),
        ],
        {"embed-a": "vector_embed_a"},
    )
    overrides = {"top_k": 10, "similarity_threshold": 0.5, "disable_reranker": True, "disable_expansion": True}

    as_configured = svc._pipeline_groups(["p1", "p2"])
    overridden = svc._pipeline_groups(["p1", "p2"], **overrides)
    plan = await svc.resolve_retrieval_plan(["p1", "p2"], contextualizer_prompt=_CONTEXTUALIZER_PROMPT, **overrides)

    assert [group.partitions for group in as_configured] == [("p1",), ("p2",)]
    assert [group.partitions for group in overridden] == [("p1", "p2")]
    assert [group.partitions for group in plan.groups] == [("p1", "p2")]


@pytest.mark.asyncio
async def test_groups_fuse_in_proportion_to_their_partition_count():
    """A group's list ranks several partitions together, so RRF divides its
    ranks by the partition count: three partitions on one pipeline take three
    of every four fused places next to a partition on its own, as they did when
    each partition was fused as a list of its own."""
    preset = RetrievalPipelineConfig(top_n=9)
    svc, searchers = _grouping_svc(
        [
            _partition(name="p1", retrieval=preset),
            _partition(name="p2", retrieval=preset),
            _partition(name="p3", retrieval=preset),
            _partition(name="lone", embedder="embed-b", retrieval=preset),
        ],
        {"embed-a": "vector_embed_a", "embed-b": "vector_embed_b"},
    )
    searchers["embed-a"] = FakeSearcher()
    searchers["embed-a"].search_result = [_chunk(f"a{i}") for i in range(1, 10)]
    searchers["embed-b"] = FakeSearcher()
    searchers["embed-b"].search_result = [_chunk(f"b{i}") for i in range(1, 10)]

    out = await _retrieve(svc, partitions=["p1", "p2", "p3", "lone"], query=Query(query="hello"))

    assert [c.id for c in out[:8]] == ["a1", "a2", "a3", "b1", "a4", "a5", "a6", "b2"]


_CONTEXTUALIZER_PROMPT = SimpleNamespace(content_hash="hash", name=None, source="default")


@pytest.mark.asyncio
async def test_resolved_plan_groups_partitions_as_retrieve_does():
    svc, searchers = _grouping_svc(
        [
            _partition(name="p1"),
            _partition(name="p2", retrieval=RetrievalPipelineConfig(top_n=3)),
            _partition(name="p3"),
        ],
        {"embed-a": "vector_embed_a"},
    )

    plan = await svc.resolve_retrieval_plan(["p1", "p2", "p3"], contextualizer_prompt=_CONTEXTUALIZER_PROMPT)

    assert [(group.partitions, group.default_top_k) for group in plan.groups] == [(("p1", "p3"), 5), (("p2",), 3)]
    assert [partition["name"] for partition in plan.public_configuration["partitions"]] == ["p1", "p2", "p3"]
    await _retrieve(svc, partitions=["p1", "p2", "p3"], query=Query(query="hello"), resolved_plan=plan)
    assert [c["partition"] for c in searchers["embed-a"].search_calls] == [["p1", "p3"], ["p2"]]


@pytest.mark.asyncio
async def test_resolved_plan_for_all_on_one_pipeline_stays_unscoped():
    svc, _ = _grouping_svc([_partition(name="p1"), _partition(name="p2")], {"embed-a": "vector_embed_a"})

    plan = await svc.resolve_retrieval_plan(["all"], contextualizer_prompt=_CONTEXTUALIZER_PROMPT)

    (group,) = plan.groups
    assert group.partitions == ("all",)


# --- #708: the "all" fan-out must be concurrency-bounded (production safety) ---


def _tracking_factory(state: dict):
    """searcher_factory whose searchers share a live-concurrency tracker."""

    def factory(_name: str) -> FakeSearcher:
        s = FakeSearcher()

        async def tracked_search(**kwargs):
            state["live"] += 1
            state["max"] = max(state["max"], state["live"])
            for _ in range(5):  # yield so queued searches get a chance to start
                await asyncio.sleep(0)
            state["live"] -= 1
            return [_chunk("hit")]

        s.search = tracked_search
        return s

    return factory


@pytest.mark.asyncio
async def test_retrieve_all_bounds_partition_fanout():
    """A large `all` fan-out must not launch one search per partition at once.
    With the cap at 2 over 6 partitions, no more than 2 run concurrently."""
    state = {"live": 0, "max": 0}
    cfg = _config()
    cfg.retriever.max_partition_concurrency = 2
    cfg.partitions = {f"p{i}": _partition(name=f"p{i}", embedder=f"e{i}") for i in range(6)}
    svc = create_retrieval_service(
        searcher=FakeSearcher(),
        reranker=None,
        config=cfg,
        searcher_factory=_tracking_factory(state),
    )

    await _retrieve(svc, partitions=["all"], query=Query(query="hi"))

    assert state["max"] <= 2, f"fan-out exceeded the cap: {state['max']}"
    assert state["max"] == 2, "the cap should still allow parallelism up to the limit"
    assert state["live"] == 0


@pytest.mark.asyncio
async def test_retrieve_small_fanout_stays_fully_parallel():
    """The fast path: a fan-out within the cap runs fully parallel — regular
    multi-partition users are not throttled and keep the prior behaviour."""
    state = {"live": 0, "max": 0}
    cfg = _config()
    cfg.retriever.max_partition_concurrency = 16
    cfg.partitions = {f"p{i}": _partition(name=f"p{i}", embedder=f"e{i}") for i in range(3)}
    svc = create_retrieval_service(
        searcher=FakeSearcher(),
        reranker=None,
        config=cfg,
        searcher_factory=_tracking_factory(state),
    )

    await _retrieve(svc, partitions=["all"], query=Query(query="hi"))

    assert state["max"] == 3, "all 3 partitions should run concurrently under the cap"


@pytest.mark.asyncio
async def test_a_partitions_rrf_k_reaches_its_pipeline():
    """A partition's rrf_k must reach its RetrieverPipeline (#707)."""
    cfg = _config()
    cfg.partitions = {"tenant-a": _partition(retrieval=RetrievalPipelineConfig(rrf_k=42))}
    svc = create_retrieval_service(searcher=FakeSearcher(), reranker=None, config=cfg)
    (group,) = svc._pipeline_groups(["tenant-a"])
    assert group.pipeline.rrf_k == 42


class _RecordingPromptService:
    def __init__(self, resolved: str):
        self._resolved = resolved
        self.calls: list[tuple[str, tuple]] = []

    async def resolve_prompt(self, prompt_type, names=None):
        self.calls.append((prompt_type, tuple(names or ())))
        return self._resolved


@pytest.mark.asyncio
async def test_building_a_pipeline_resolves_no_prompt():
    """The retriever rewrites nothing, so building its pipeline never calls PromptService."""
    cfg = _config()
    cfg.partitions = {"tenant-a": _partition()}
    rec = _RecordingPromptService("unused")
    svc = create_retrieval_service(searcher=FakeSearcher(), reranker=None, config=cfg, prompt_service=rec)
    svc._pipeline_groups(["tenant-a"])
    assert rec.calls == []


# --------------------------------------------------------------------------- #
# Partition fan-out resilience (#736)
# --------------------------------------------------------------------------- #


class ExplodingSearcher(FakeSearcher):
    """A searcher whose partition is unreachable — e.g. its embedder endpoint is
    down, which is the realistic per-leg failure now that every partition shares
    one Milvus collection."""

    async def search(self, **kwargs):
        raise RuntimeError("embedder endpoint unreachable")


def _mixed_factory(failing: set[str]):
    """Searcher factory where the named embedders raise and the rest answer."""
    made: dict[str, FakeSearcher] = {}

    def factory(name: str) -> FakeSearcher:
        if name not in made:
            s = ExplodingSearcher() if name in failing else FakeSearcher()
            s.search_result = [_chunk(f"{name}-hit")]
            made[name] = s
        return made[name]

    return factory


@pytest.mark.asyncio
async def test_retrieve_survives_one_failing_partition():
    """One unhealthy partition must not wipe out the healthy ones (#736).

    The fan-out gathers one leg per partition group. Without
    ``return_exceptions`` a single raising leg aborts the whole gather, so a
    user with several memberships — or a super-admin on ``all`` — gets nothing
    back instead of the partitions that answered fine.
    """
    cfg = _config()
    cfg.partitions = {
        "good": _partition(name="good", embedder="embed-good"),
        "bad": _partition(name="bad", embedder="embed-bad"),
    }
    svc = create_retrieval_service(
        searcher=FakeSearcher(),
        reranker=None,
        config=cfg,
        searcher_factory=_mixed_factory({"embed-bad"}),
    )

    out = await _retrieve(svc, partitions=["all"], query=Query(query="hello"))

    assert [c.id for c in out] == ["embed-good-hit"]


@pytest.mark.asyncio
async def test_retrieve_multi_survives_one_failing_partition():
    """The multi-query fan-out shares the same choke point, so it degrades too."""
    cfg = _config()
    cfg.partitions = {
        "good": _partition(name="good", embedder="embed-good"),
        "bad": _partition(name="bad", embedder="embed-bad"),
    }
    svc = create_retrieval_service(
        searcher=FakeSearcher(),
        reranker=None,
        config=cfg,
        searcher_factory=_mixed_factory({"embed-bad"}),
    )

    out = await svc.retrieve_multi(partitions=["all"], search_queries=SearchQueries(query_list=[Query(query="hello")]))

    assert [c.id for c in out] == ["embed-good-hit"]


@pytest.mark.asyncio
async def test_retrieve_raises_when_every_partition_fails():
    """Fail-open stops at total failure.

    With no leg left there is nothing to degrade to, and an empty list reads as
    "the corpus has no match" — the caller would answer from no context instead
    of surfacing the outage. The original error type is preserved so the API
    keeps mapping it as before.
    """
    cfg = _config()
    cfg.partitions = {
        "a": _partition(name="a", embedder="embed-a"),
        "b": _partition(name="b", embedder="embed-b"),
    }
    svc = create_retrieval_service(
        searcher=FakeSearcher(),
        reranker=None,
        config=cfg,
        searcher_factory=_mixed_factory({"embed-a", "embed-b"}),
    )

    with pytest.raises(RuntimeError, match="embedder endpoint unreachable"):
        await _retrieve(svc, partitions=["all"], query=Query(query="hello"))


@pytest.mark.asyncio
async def test_retrieve_propagates_cancellation_rather_than_degrading():
    """A cancelled request is not a degraded partition.

    ``return_exceptions=True`` captures ``CancelledError`` like any other
    exception, which would silently turn a client disconnect or a timeout into
    a partial result. It must unwind instead.
    """

    class CancellingSearcher(FakeSearcher):
        async def search(self, **kwargs):
            raise asyncio.CancelledError()

    def factory(name: str) -> FakeSearcher:
        if name == "embed-cancel":
            return CancellingSearcher()
        s = FakeSearcher()
        s.search_result = [_chunk(f"{name}-hit")]
        return s

    cfg = _config()
    cfg.partitions = {
        "good": _partition(name="good", embedder="embed-good"),
        "gone": _partition(name="gone", embedder="embed-cancel"),
    }
    svc = create_retrieval_service(searcher=FakeSearcher(), reranker=None, config=cfg, searcher_factory=factory)

    with pytest.raises(asyncio.CancelledError):
        await _retrieve(svc, partitions=["all"], query=Query(query="hello"))


@pytest.mark.asyncio
async def test_bounded_fanout_also_degrades_per_partition():
    """Resilience must hold on the throttled path too, not just the fast one.

    Above ``max_partition_concurrency`` the legs run through a semaphore
    wrapper, which is a separate gather call — the earlier fix would have been
    easy to apply to only one of them.
    """
    cfg = _config()
    cfg.retriever.max_partition_concurrency = 2
    cfg.partitions = {f"p{i}": _partition(name=f"p{i}", embedder=f"e{i}") for i in range(5)}
    svc = create_retrieval_service(
        searcher=FakeSearcher(),
        reranker=None,
        config=cfg,
        searcher_factory=_mixed_factory({"e1", "e3"}),
    )

    out = await _retrieve(svc, partitions=["all"], query=Query(query="hi"))

    assert sorted(c.id for c in out) == ["e0-hit", "e2-hit", "e4-hit"]


@pytest.mark.asyncio
async def test_dropped_partition_is_named_in_the_log():
    """Degrading silently would hide a broken partition indefinitely: results
    still come back, so nobody notices until someone asks why a tenant's
    documents stopped being cited. The warning names the partitions (#736)."""
    from loguru import logger as _logger

    messages: list[str] = []
    sink_id = _logger.add(lambda m: messages.append(str(m)), level="WARNING")
    try:
        cfg = _config()
        cfg.partitions = {
            "healthy": _partition(name="healthy", embedder="embed-good"),
            "broken": _partition(name="broken", embedder="embed-bad"),
        }
        svc = create_retrieval_service(
            searcher=FakeSearcher(),
            reranker=None,
            config=cfg,
            searcher_factory=_mixed_factory({"embed-bad"}),
        )
        await _retrieve(svc, partitions=["all"], query=Query(query="hello"))
    finally:
        _logger.remove(sink_id)

    dropped = [m for m in messages if "broken" in m]
    assert dropped, f"the dropped partition was not logged: {messages}"
    assert "RuntimeError" in dropped[0]
    assert "healthy" not in dropped[0], "only the failed partition should be named"


class _RefreshingPromptService:
    """A prompt service during whose lookup another request refreshes the partition configs."""

    def __init__(self, resolved: str):
        self._resolved = resolved
        self.refresh = lambda: None

    async def resolve_prompt(self, prompt_type, names=None):
        self.refresh()
        return self._resolved


@pytest.mark.asyncio
async def test_resolved_plan_describes_the_settings_its_pipelines_were_built_from():
    """The contextualizer prompt lookup is the plan's one await after the partition
    settings are read, and a refresh can land during it. The pipelines, the vector
    fields and the public description are those of the settings read before it."""
    prompt_service = _RefreshingPromptService("Rewrite the question")
    svc, searchers = _grouping_svc(
        [_partition(name="p1", retrieval=RetrievalPipelineConfig(rrf_k=11))],
        {"embed-a": "vector_embed_a", "embed-b": "vector_embed_b"},
        prompt_service=prompt_service,
    )
    prompt_service.refresh = lambda: svc._config.partitions.update(
        p1=_partition(name="p1", embedder="embed-b", retrieval=RetrievalPipelineConfig(rrf_k=7))
    )

    plan = await svc.resolve_retrieval_plan(["p1"])

    (group,) = plan.groups
    assert group.pipeline.rrf_k == 11
    assert plan.vector_fields == {"p1": "vector_embed_a"}
    (public,) = plan.public_configuration["partitions"]
    assert public["embedder"]["name"] == "embed-a"
    assert public["retrieval"]["rrf_k"] == 11
    assert "embed-b" not in searchers

    next_plan = await svc.resolve_retrieval_plan(["p1"])
    assert next_plan.vector_fields == {"p1": "vector_embed_b"}
    (next_public,) = next_plan.public_configuration["partitions"]
    assert next_public["embedder"]["name"] == "embed-b"
    assert next_public["retrieval"]["rrf_k"] == 7


@pytest.mark.asyncio
async def test_resolved_plan_keeps_the_model_of_its_searcher():
    prompt = _RefreshingPromptService("Rewrite the question")
    svc, _ = _grouping_svc(
        [_partition(name="support")],
        {"embed-a": "vector_embed_a"},
        prompt_service=prompt,
    )
    endpoints = svc._config.models.embedder
    endpoints["embed-a"].model_name = "old-model"

    def searcher_factory(name):
        searcher = FakeSearcher()
        searcher.model_name = endpoints[name].model_name
        return searcher

    svc._pipelines._searcher_factory = searcher_factory
    prompt.refresh = lambda: endpoints.update(
        {"embed-a": SimpleNamespace(vector_field="vector_embed_a", model_name="new-model")}
    )
    plan = await svc.resolve_retrieval_plan(["support"])
    assert plan.groups[0].pipeline.retriever.searcher.model_name == "old-model"
    assert plan.public_configuration["partitions"][0]["embedder"]["model"] == "old-model"
    next_plan = await svc.resolve_retrieval_plan(["support"])
    assert next_plan.groups[0].pipeline.retriever.searcher.model_name == "new-model"
    assert next_plan.public_configuration["partitions"][0]["embedder"]["model"] == "new-model"


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["plan", "retrieve"])
async def test_the_request_snapshot_is_retrieved_from_without_a_refresh(path):
    """Given the request's snapshot, retrieval reads it: a newer cache, or a refresh, does not apply."""
    snapshot = {"p1": _partition(name="p1", embedder="embed-a")}
    svc, searchers = _grouping_svc(
        [_partition(name="p1", embedder="embed-b")],
        {"embed-a": "vector_embed_a", "embed-b": "vector_embed_b"},
    )
    svc._preset_service = SwappingPresetService(svc._config, "embed-b")

    if path == "plan":
        plan = await svc.resolve_retrieval_plan(
            ["p1"], contextualizer_prompt=_CONTEXTUALIZER_PROMPT, partition_configs=snapshot
        )
        assert plan.vector_fields == {"p1": "vector_embed_a"}
        assert plan.public_configuration["partitions"][0]["embedder"]["name"] == "embed-a"
    else:
        await svc.retrieve_multi(
            partitions=["p1"],
            search_queries=SearchQueries(query_list=[Query(query="q")]),
            partition_configs=snapshot,
        )
        assert searchers["embed-a"].search_calls

    assert svc._preset_service.refreshes == 0
    assert "embed-b" not in searchers
