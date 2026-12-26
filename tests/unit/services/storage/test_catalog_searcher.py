import re
from datetime import UTC, datetime, timedelta, timezone
from unittest.mock import AsyncMock, call

import grpc
import pytest
from core.models.chunk import Chunk
from core.retrieval.trace import RetrievalTraceBuilder
from core.utils.exceptions import VDBConnectionError
from loguru import logger
from prometheus_client import REGISTRY
from pymilvus.exceptions import MilvusException
from services.storage import catalog_searcher
from services.storage.catalog_searcher import CatalogSearcher
from services.storage.vector_store_searcher import VectorStoreSearcher


@pytest.mark.parametrize(
    ("method", "kwargs"),
    [
        (
            "search",
            {
                "query": "q",
                "partition": ["a", "b"],
                "top_k": 4,
                "filter": "page > 2",
                "filter_params": {"file_id": ["f"]},
                "similarity_threshold": 0.3,
                "with_surrounding_chunks": False,
            },
        ),
        (
            "get_related_chunks",
            {"partition": "a", "relationship_id": "r", "limit": 4, "allowed_file_ids": ["f"], "filter": None},
        ),
        (
            "get_ancestor_chunks",
            {
                "partition": "a",
                "file_id": "f",
                "limit": 4,
                "max_ancestor_depth": 2,
                "allowed_file_ids": ["f"],
                "filter": None,
            },
        ),
    ],
)
async def test_all_methods_drop_orphans_preserving_order_and_partition(method, kwargs):
    chunks = [
        Chunk(id="1", document_id="f", partition="a", text="live"),
        Chunk(id="2", document_id="f", partition="b", text="deleted in b"),
        Chunk(id="3", document_id="f", partition="a", text="live neighbour"),
        Chunk(id="4", document_id="gone", partition="a", text="deleted"),
    ]
    inner = AsyncMock()
    getattr(inner, method).return_value = chunks
    repo = AsyncMock()
    repo.get_indexed_documents.return_value = {("a", "f"): datetime.now(UTC)}
    searcher = CatalogSearcher(inner, repo)

    result = await getattr(searcher, method)(**kwargs)

    assert [c.id for c in result] == ["1", "3"]
    calls = getattr(inner, method).await_args_list
    assert calls[0] == call(**kwargs)
    if "limit" in kwargs:
        # The store filled the limit with chunks that were then dropped, so it is asked once more with a
        # wider window; it has nothing more to give (it returned fewer than asked), so the read ends.
        assert [c.kwargs["limit"] for c in calls] == [kwargs["limit"], kwargs["limit"] * 2]
    else:
        assert len(calls) == 1
    assert set(repo.get_indexed_documents.call_args.args[0]) == {("a", "f"), ("b", "f"), ("a", "gone")}


async def test_catalog_failure_propagates_and_deletions_are_not_cached():
    inner = AsyncMock()
    inner.search.return_value = [Chunk(id="1", document_id="f", partition="a", text="live")]
    repo = AsyncMock()
    repo.get_indexed_documents.side_effect = [{("a", "f"): datetime.now(UTC)}, {}, RuntimeError("catalog down")]
    searcher = CatalogSearcher(inner, repo)
    assert len(await searcher.search("q", ["a"], 5)) == 1
    assert await searcher.search("q", ["a"], 5) == []
    with pytest.raises(RuntimeError, match="catalog down"):
        await searcher.search("q", ["a"], 5)


async def test_empty_results_skip_catalog():
    inner = AsyncMock()
    inner.search.return_value = []
    repo = AsyncMock()
    assert await CatalogSearcher(inner, repo).search("q", ["a"], 5) == []
    repo.get_indexed_documents.assert_not_awaited()


async def test_search_forwards_request_local_trace_to_inner_searcher():
    inner = AsyncMock()
    inner.search.return_value = []
    trace = RetrievalTraceBuilder("req-1", "q")

    await CatalogSearcher(inner, AsyncMock()).search("q", ["a"], 5, trace=trace)

    assert inner.search.call_args.kwargs["trace"] is trace


async def test_search_marks_catalog_orphans_in_recorded_stages_without_changing_live_hits():
    live_chunk = Chunk(id="live", document_id="live-file", partition="a", text="live")
    from core.observability.monitoring import ORPHAN_CHUNKS_DROPPED, STALE_CHUNKS_DROPPED

    before_orphan = ORPHAN_CHUNKS_DROPPED._value.get()
    before_stale = STALE_CHUNKS_DROPPED._value.get()
    stale_chunk = Chunk(id="stale", document_id="live-file", partition="a", text="old")
    stale_chunk._generation = datetime(2000, 1, 1, tzinfo=UTC)
    orphan_chunk = Chunk(id="orphan", document_id="deleted-file", partition="a", text="orphan")
    inner = AsyncMock()

    async def _search(**kwargs):
        trace = kwargs["trace"]
        trace.record_stage(
            "dense_before_threshold",
            status="complete",
            candidates=trace.project_chunks("dense_before_threshold", [live_chunk, orphan_chunk, stale_chunk]),
        )
        return [live_chunk, orphan_chunk, stale_chunk]

    inner.search.side_effect = _search
    repo = AsyncMock()
    repo.get_indexed_documents.return_value = {("a", "live-file"): datetime.now(UTC)}
    trace = RetrievalTraceBuilder("req-1", "q")
    searcher = CatalogSearcher(inner, repo)

    result = await searcher.search("q", ["a"], 5, trace=trace)

    assert result == [live_chunk]
    assert result[0] is live_chunk
    candidates = {candidate.id: candidate for candidate in trace.stages["dense_before_threshold"].candidates}
    assert candidates["stale"].removal_reason.code == "stale_generation"
    assert ORPHAN_CHUNKS_DROPPED._value.get() == before_orphan + 1
    assert STALE_CHUNKS_DROPPED._value.get() == before_stale + 1
    assert candidates["orphan"].removal_reason.code == "catalog_filter"
    assert candidates["live"].removal_reason is None


async def test_surrounding_orphan_is_removed_after_real_search_expansion():
    vectors = AsyncMock()
    # Neighbours come from the hit's own file: the orphan here is the neighbour
    # of a hit whose file was deleted, which expansion adds after the search.
    vectors.search.return_value = [
        {"id": "1", "file_id": "live", "partition": "a"},
        {"id": "5", "file_id": "deleted", "partition": "a", "next_section_id": 6},
    ]
    vectors.query_chunks_by_filter.return_value = [{"_id": 6, "file_id": "deleted", "partition": "a", "section_id": 6}]
    embedder = AsyncMock()
    embedder.embed_query.return_value = [[0.1]]
    repo = AsyncMock()
    repo.get_indexed_documents.return_value = {("a", "live"): datetime.now(UTC)}
    searcher = CatalogSearcher(VectorStoreSearcher(vectors, embedder, repo, "collection"), repo)
    chunks = await searcher.search("q", ["a"], 5)
    assert [c.id for c in chunks] == ["1"]
    assert set(repo.get_indexed_documents.call_args.args[0]) == {("a", "live"), ("a", "deleted")}


@pytest.fixture
def orphan_logs(monkeypatch):
    records = []
    now = [100.0]
    monkeypatch.setattr(catalog_searcher, "monotonic", lambda: now[0], raising=False)
    monkeypatch.setattr(catalog_searcher, "_next_orphan_warning_at", 0.0, raising=False)
    monkeypatch.setattr(catalog_searcher, "_next_stale_warning_at", 0.0, raising=False)
    monkeypatch.setattr(catalog_searcher, "_next_short_fill_warning_at", 0.0, raising=False)
    sink = logger.add(
        lambda message: records.append(message.record), filter=lambda r: r["name"] == catalog_searcher.__name__
    )
    try:
        yield records, now
    finally:
        logger.remove(sink)


async def test_orphan_warning_deduplicates_keys_and_bounds_payload(orphan_logs):
    records, _ = orphan_logs
    inner = AsyncMock()
    # Two chunks per missing file, with oversized IDs to exercise the log cap.
    inner.search.return_value = [
        Chunk(id=str(i), partition="p" * 1000, document_id=f"{i // 2}:" + "f" * 1000, text="private content")
        for i in range(100)
    ]
    repo = AsyncMock()
    repo.get_indexed_documents.return_value = {}
    assert await CatalogSearcher(inner, repo).search("q", ["p"], 100) == []
    assert len(records) == 1
    record = records[0]
    assert record["level"].name == "WARNING"
    extra = record["extra"]
    assert extra["dropped_chunks"] == 100
    assert extra["dropped_files"] == 50
    keys = extra["orphaned_files_sample"]
    assert len(keys) == 10
    assert len({(k["partition"], k["file_id"]) for k in keys}) == 10
    assert all(len(k["partition"]) <= 128 and len(k["file_id"]) <= 128 for k in keys)
    assert "private content" not in str(record)


async def test_a_stale_version_logs_its_own_bounded_warning_apart_from_the_orphan_one(orphan_logs):
    """The stale counter feeds an alert: without a line saying which files, nobody knows to reconcile (#1656 review)."""
    records, now = orphan_logs
    stale = Chunk(id="stale", partition="p" * 1000, document_id="f" * 1000, text="private content")
    stale._generation = datetime(2000, 1, 1, tzinfo=UTC)
    orphan = Chunk(id="orphan", partition="a", document_id="gone", text="orphan")
    inner = AsyncMock()
    inner.search.return_value = [stale, orphan]
    repo = AsyncMock()
    repo.get_indexed_documents.return_value = {("p" * 1000, "f" * 1000): datetime(2026, 1, 1, tzinfo=UTC)}
    searcher = CatalogSearcher(inner, repo)

    assert await searcher.search("q", ["p"], 5) == []
    by_message = {record["message"].split(";")[0]: record["extra"] for record in records}
    stale_extra = by_message["Dropped chunks of a different version of a file"]
    assert (stale_extra["dropped_chunks"], stale_extra["dropped_files"]) == (1, 1)
    [key] = stale_extra["stale_files_sample"]
    assert len(key["partition"]) <= 128 and len(key["file_id"]) <= 128
    assert "private content" not in str(records)
    assert len(records) == 2, "the orphan warning is not spent by the stale one, nor the other way round"

    assert await searcher.search("q", ["p"], 5) == []
    assert len(records) == 2, "each kind is limited to once per minute"
    now[0] += 61
    assert await searcher.search("q", ["p"], 5) == []
    assert len(records) == 4


async def test_log_throttle_is_shared_without_suppressing_checks_or_metric(orphan_logs):
    records, now = orphan_logs
    inner = AsyncMock()
    inner.search.return_value = [Chunk(id="1", partition="a", document_id="f", text="orphan")]
    repo = AsyncMock()
    repo.get_indexed_documents.return_value = {}
    first, second = CatalogSearcher(inner, repo), CatalogSearcher(inner, repo)
    metric = "openrag_retrieval_orphan_chunks_dropped_total"
    before = REGISTRY.get_sample_value(metric)
    assert await first.search("q", ["a"], 5) == []
    now[0] = 101.0
    assert await second.search("q", ["a"], 5) == []
    assert len(records) == 1
    now[0] = 160.0
    assert await second.search("q", ["a"], 5) == []
    assert len(records) == 2
    assert repo.get_indexed_documents.await_count == 3
    assert REGISTRY.get_sample_value(metric) - before == 3
    repo.get_indexed_documents.return_value = {("a", "f"): datetime.now(UTC)}
    now[0] = 220.0
    assert len(await first.search("q", ["a"], 5)) == 1
    assert len(records) == 2
    assert REGISTRY.get_sample_value(metric) - before == 3


async def test_unknown_search_argument_is_rejected_before_delegating():
    inner = AsyncMock()
    inner.search.return_value = []
    with pytest.raises(TypeError):
        await CatalogSearcher(inner, AsyncMock()).search("q", ["a"], 5, misspelled_filter={})
    inner.search.assert_not_awaited()


async def test_only_task_marked_chunks_must_match_the_catalog_generation():
    from services.storage.vector_store_searcher import _dict_to_chunk

    repo = AsyncMock()
    repo.get_indexed_documents.return_value = {("a", "f"): datetime(2026, 1, 1, tzinfo=UTC)}
    searcher = CatalogSearcher(AsyncMock(), repo)
    row = {"file_id": "f", "partition": "a", "text": "chunk", "indexed_at": "2025-01-01T00:00:00Z"}
    legacy = _dict_to_chunk(row)
    stale = _dict_to_chunk({**row, "$meta": {"_openrag_indexing_task_id": "old"}})
    live = _dict_to_chunk({**row, "indexed_at": "2026-01-01T01:00:00+01:00", "_openrag_indexing_task_id": "new"})
    # A stamp without a time zone can't be compared: the chunk is kept, as without a marker.
    naive = _dict_to_chunk({**row, "indexed_at": "2025-01-01T00:00:00", "_openrag_indexing_task_id": "old"})
    malformed = _dict_to_chunk({**row, "indexed_at": "bad date", "_openrag_indexing_task_id": "old"})
    dynamic = _dict_to_chunk(
        {
            "file_id": "f",
            "partition": "a",
            "$meta": {"_openrag_indexing_task_id": "old", "indexed_at": row["indexed_at"]},
        }
    )
    assert await searcher._filter([stale, dynamic, malformed]) == [malformed]
    assert await searcher._filter([legacy, stale, live, naive]) == [legacy, live, naive]
    assert "_generation" not in live.model_dump()
    assert "_openrag_indexing_task_id" not in live.metadata


@pytest.mark.parametrize(
    "stamp",
    [
        datetime(2026, 12, 1, 10, 52, 56, 123456, tzinfo=UTC),
        # isoformat() leaves the fraction out when it is zero.
        datetime(2026, 12, 1, 10, 52, 56, tzinfo=UTC),
        # The catalog hands back UTC whatever offset the run wrote.
        datetime(2026, 12, 1, 12, 52, 56, 987654, tzinfo=timezone(timedelta(hours=2))),
    ],
)
@pytest.mark.parametrize("in_dynamic_field", [False, True])
async def test_a_stamp_written_to_milvus_reads_back_as_the_catalog_instant(stamp, in_dynamic_field):
    """Visibility rests on the stamp a run writes to Milvus equalling, once read back, the one the catalog holds.

    A drift in format or precision between the two would hide every chunk of a file from search,
    so the round trip is pinned here: the entity as the store builds it, the row as a read returns
    it (declared field or ``$meta``), and the catalog's value as asyncpg returns it (UTC).
    """
    from core.models.catalog import INDEXING_TASK_ID_METADATA_KEY
    from services.storage.milvus_store import MilvusVectorStore
    from services.storage.vector_store_searcher import _dict_to_chunk

    chunk = Chunk(
        document_id="f",
        partition="a",
        text="t",
        embedding=[0.1],
        metadata={INDEXING_TASK_ID_METADATA_KEY: "task"},
    )
    row = MilvusVectorStore._chunk_to_entity(chunk, indexed_at=stamp.isoformat(), order={}, vector_field="vector")
    if in_dynamic_field:
        row = {
            "file_id": row["file_id"],
            "partition": row["partition"],
            "text": row["text"],
            "$meta": {INDEXING_TASK_ID_METADATA_KEY: "task", "indexed_at": row["indexed_at"]},
        }
    catalog_stamp = stamp.astimezone(UTC)

    repo = AsyncMock()
    searcher = CatalogSearcher(AsyncMock(), repo)
    repo.get_indexed_documents.return_value = {("a", "f"): catalog_stamp}
    read_back = _dict_to_chunk(row)
    assert read_back._generation == catalog_stamp
    assert await searcher._filter([read_back]) == [read_back]

    # The same read must fail against a catalog one microsecond away: the comparison is exact.
    repo.get_indexed_documents.return_value = {("a", "f"): catalog_stamp + timedelta(microseconds=1)}
    assert await searcher._filter([read_back]) == []


class _Store:
    """A store holding ``rows`` in a fixed order, honouring the window it is asked for, like a limited query."""

    def __init__(self, rows: list[Chunk]) -> None:
        self.rows = rows
        self.windows: list[int] = []

    async def read(self, **kwargs):
        self.windows.append(kwargs["limit"])
        return self.rows[: kwargs["limit"]]


def _versions(stale: int, current: int) -> tuple[list[Chunk], datetime]:
    """``stale`` chunks of an older version followed by ``current`` ones of the version the catalog holds."""
    catalog_stamp = datetime(2026, 12, 2, tzinfo=UTC)
    old_stamp = datetime(2026, 12, 1, tzinfo=UTC)
    chunks = []
    for index in range(stale + current):
        chunk = Chunk(id=str(index), document_id="f", partition="a", text="t")
        chunk._generation = old_stamp if index < stale else catalog_stamp
        chunks.append(chunk)
    return chunks, catalog_stamp


def _searcher_over(store: _Store, catalog_stamp: datetime) -> CatalogSearcher:
    inner = AsyncMock()
    inner.get_related_chunks.side_effect = store.read
    repo = AsyncMock()
    repo.get_indexed_documents.return_value = {("a", "f"): catalog_stamp}
    return CatalogSearcher(inner, repo)


async def test_a_limit_is_filled_from_current_chunks_when_the_store_returns_older_versions_first():
    chunks, catalog_stamp = _versions(stale=5, current=5)
    store = _Store(chunks)
    searcher = _searcher_over(store, catalog_stamp)
    metric = "openrag_retrieval_stale_chunks_dropped_total"
    before = REGISTRY.get_sample_value(metric)

    result = await searcher.get_related_chunks(partition="a", relationship_id="r", limit=3)

    # Without the widening, a window of 3 held only older versions and the result was empty.
    assert [c.id for c in result] == ["5", "6", "7"]
    assert store.windows == [3, 6, 12]
    # Each of the 5 older chunks is counted once, not once per read it was in (3 + 5 + 5).
    assert REGISTRY.get_sample_value(metric) - before == 5


async def test_nothing_dropped_is_one_read():
    chunks, catalog_stamp = _versions(stale=0, current=6)
    store = _Store(chunks)

    result = await _searcher_over(store, catalog_stamp).get_related_chunks(partition="a", relationship_id="r", limit=4)

    assert [c.id for c in result] == ["0", "1", "2", "3"]
    assert store.windows == [4]


async def test_a_read_that_cannot_fill_its_limit_stops_at_the_cap_and_says_so(orphan_logs):
    records, now = orphan_logs
    chunks, catalog_stamp = _versions(stale=100, current=1)
    store = _Store(chunks)

    searcher = _searcher_over(store, catalog_stamp)

    result = await searcher.get_related_chunks(partition="a", relationship_id="r", limit=2)

    # Eight times the limit at most: 2, 4, 8, 16. The one current chunk sits past that.
    assert store.windows == [2, 4, 8, 16]
    assert result == []

    def short_reads() -> list[dict]:
        return [r["extra"] for r in records if r["message"].startswith("A chunk read returned fewer chunks")]

    [extra] = short_reads()
    assert (extra["limit"], extra["window"], extra["kept_chunks"]) == (2, 16, 0)
    await searcher.get_related_chunks(partition="a", relationship_id="r", limit=2)
    assert len(short_reads()) == 1, "limited to once per minute"
    now[0] += 61
    await searcher.get_related_chunks(partition="a", relationship_id="r", limit=2)
    assert len(short_reads()) == 2


def _failing_from(store: _Store, window: int, error: Exception):
    """``store.read``, raising ``error`` for a window of ``window`` or wider."""

    async def read(**kwargs):
        if kwargs["limit"] >= window:
            raise error
        return await store.read(**kwargs)

    return read


@pytest.mark.parametrize("error", [VDBConnectionError("down"), MilvusException(message="too large"), grpc.RpcError()])
async def test_a_failed_wider_read_returns_what_the_narrower_one_kept(orphan_logs, error):
    records, _ = orphan_logs
    chunks, catalog_stamp = _versions(stale=2, current=8)
    store = _Store(chunks)
    searcher = _searcher_over(store, catalog_stamp)
    searcher._searcher.get_related_chunks.side_effect = _failing_from(store, 8, error)
    metric = "openrag_retrieval_stale_chunks_dropped_total"
    before = REGISTRY.get_sample_value(metric)

    result = await searcher.get_related_chunks(partition="a", relationship_id="r", limit=4)

    assert [c.id for c in result] == ["2", "3"]
    assert any(record["message"].startswith("Widening a chunk read failed") for record in records)
    assert REGISTRY.get_sample_value(metric) - before == 2


async def test_a_failed_read_with_nothing_kept_propagates():
    chunks, catalog_stamp = _versions(stale=4, current=4)
    store = _Store(chunks)
    for first_failing_window in (2, 4):
        searcher = _searcher_over(store, catalog_stamp)
        searcher._searcher.get_related_chunks.side_effect = _failing_from(
            store, first_failing_window, VDBConnectionError("down")
        )
        with pytest.raises(VDBConnectionError):
            await searcher.get_related_chunks(partition="a", relationship_id="r", limit=2)


@pytest.mark.parametrize("where", ["checking the chunks", "listing the files to read"])
async def test_a_catalog_failure_on_a_wider_read_propagates(where):
    chunks, catalog_stamp = _versions(stale=1, current=5)
    store = _Store(chunks)
    searcher = _searcher_over(store, catalog_stamp)
    if where == "checking the chunks":
        searcher._document_repo.get_indexed_documents.side_effect = [
            {("a", "f"): catalog_stamp},
            ConnectionError("catalog down"),
        ]
    else:
        searcher._searcher.get_related_chunks.side_effect = _failing_from(store, 4, ConnectionError("catalog down"))

    with pytest.raises(ConnectionError):
        await searcher.get_related_chunks(partition="a", relationship_id="r", limit=2)


async def test_a_short_answer_from_the_store_ends_the_read_without_widening():
    chunks, catalog_stamp = _versions(stale=1, current=1)
    store = _Store(chunks)

    result = await _searcher_over(store, catalog_stamp).get_related_chunks(partition="a", relationship_id="r", limit=5)

    # The store returned 2 of the 5 asked: it has nothing more, so asking again can't help.
    assert [c.id for c in result] == ["1"]
    assert store.windows == [5]


async def test_the_csv_row_read_fills_its_limit_after_filtering_and_trims_to_it():
    chunks, catalog_stamp = _versions(stale=3, current=4)
    store = _Store(chunks)
    inner = AsyncMock()
    inner.get_csv_row_chunks.side_effect = store.read
    repo = AsyncMock()
    repo.get_indexed_documents.return_value = {("a", "f"): catalog_stamp}

    result = await CatalogSearcher(inner, repo).get_csv_row_chunks(partition="a", file_id="f", row_number=2, limit=2)

    assert [c.id for c in result] == ["3", "4"]
    # 2 held only older chunks; 4 held one current one; 8 held all 7 and ended the read.
    assert store.windows == [2, 4, 8]


class _FilteringStore(_Store):
    """A store that also applies the versions its filter leaves out, as Milvus does."""

    def __init__(self, rows: list[Chunk]) -> None:
        super().__init__(rows)
        self.filters: list[str | None] = []

    async def read(self, **kwargs):
        self.filters.append(kwargs["filter"])
        left_out = set(
            re.findall(
                r'\(file_id != "([^"]*)" or indexed_at is null or indexed_at != "([^"]*)"\)', kwargs["filter"] or ""
            )
        )
        self.windows.append(kwargs["limit"])
        rows = [row for row in self.rows if (row.document_id, row.metadata.get("indexed_at")) not in left_out]
        return rows[: kwargs["limit"]]


_CATALOG_STAMP = datetime(2026, 12, 2, tzinfo=UTC)


def _stamped(count: int, stamp: datetime | None, prefix: str) -> list[Chunk]:
    chunks = []
    for index in range(count):
        metadata = {} if stamp is None else {"indexed_at": stamp.isoformat()}
        chunk = Chunk(id=f"{prefix}{index}", document_id="f", partition="a", text="t", metadata=metadata)
        chunk._generation = stamp
        chunks.append(chunk)
    return chunks


async def _related(searcher: CatalogSearcher, limit: int, filter: str | None = None) -> list[str]:
    chunks = await searcher.get_related_chunks(partition="a", relationship_id="r", limit=limit, filter=filter)
    return [chunk.id for chunk in chunks]


async def test_an_older_version_is_left_out_of_the_next_read_however_many_chunks_it_left():
    old = _stamped(100, _CATALOG_STAMP - timedelta(days=1), "old")
    # A chunk without a stamp can't be told stale: the filter must not hide it either.
    store = _FilteringStore([*old, *_stamped(5, _CATALOG_STAMP, "new"), *_stamped(1, None, "legacy")])
    searcher = _searcher_over(store, _CATALOG_STAMP)
    metric = "openrag_retrieval_stale_chunks_dropped_total"
    before = REGISTRY.get_sample_value(metric)

    result = await _related(searcher, limit=10)

    assert result == ["new0", "new1", "new2", "new3", "new4", "legacy0"]
    assert len(store.windows) == 2
    # The second read no longer holds the older chunks: they are counted from the first.
    assert REGISTRY.get_sample_value(metric) - before == 10


@pytest.mark.parametrize(
    ("method", "arguments"),
    [
        ("get_ancestor_chunks", {"file_id": "f"}),
        ("get_csv_row_chunks", {"file_id": "f", "row_number": 1}),
    ],
)
async def test_the_ancestor_and_csv_row_reads_leave_an_older_version_out_too(method, arguments):
    old = _stamped(100, _CATALOG_STAMP - timedelta(days=1), "old")
    store = _FilteringStore([*old, *_stamped(5, _CATALOG_STAMP, "new")])
    searcher = _searcher_over(store, _CATALOG_STAMP)
    getattr(searcher._searcher, method).side_effect = store.read

    chunks = await getattr(searcher, method)(partition="a", limit=10, filter="page > 1", **arguments)

    # 100 older chunks fill every window (10 to 80): only the store's filter gets past them.
    assert [chunk.id for chunk in chunks] == ["new0", "new1", "new2", "new3", "new4"]
    assert store.filters[0] == "page > 1"
    assert len(store.windows) == 2


async def test_a_version_left_out_and_committed_since_is_let_back_in():
    """A replacement writes its chunks before its catalog row, so its version can be refused, then committed."""
    committed_first, replacement = _CATALOG_STAMP, _CATALOG_STAMP + timedelta(hours=1)
    store = _FilteringStore([*_stamped(4, replacement, "new"), *_stamped(4, committed_first, "old")])
    searcher = _searcher_over(store, committed_first)
    searcher._document_repo.get_indexed_documents.side_effect = [
        {("a", "f"): committed_first},
        {("a", "f"): replacement},
        {("a", "f"): replacement},
    ]

    assert await _related(searcher, limit=4) == ["new0", "new1", "new2", "new3"]


async def test_a_version_left_out_and_committed_since_is_let_back_in_after_an_empty_read():
    """The replaced chunks can be gone by then: the catalog is asked about the file all the same."""
    committed_first, replacement = _CATALOG_STAMP, _CATALOG_STAMP + timedelta(hours=1)
    store = _FilteringStore(_stamped(4, replacement, "new"))
    searcher = _searcher_over(store, committed_first)
    searcher._document_repo.get_indexed_documents.side_effect = [
        {("a", "f"): committed_first},
        {("a", "f"): replacement},
        {("a", "f"): replacement},
    ]

    assert await _related(searcher, limit=4) == ["new0", "new1", "new2", "new3"]


async def test_the_callers_filter_still_applies_and_ids_are_quoted():
    old = _stamped(2, _CATALOG_STAMP - timedelta(days=1), "old")
    for chunk in old:
        chunk.document_id = 'a "quoted" \\ name'
    store = _FilteringStore(old)
    searcher = _searcher_over(store, _CATALOG_STAMP)
    searcher._document_repo.get_indexed_documents.return_value = {("a", old[0].document_id): _CATALOG_STAMP}

    await _related(searcher, limit=2, filter="page > 1 or page < 0")

    stamp = old[0].metadata["indexed_at"]
    assert store.filters[0] == "page > 1 or page < 0"
    assert store.filters[1] == (
        "(page > 1 or page < 0) and "
        f'(file_id != "a \\"quoted\\" \\\\ name" or indexed_at is null or indexed_at != "{stamp}")'
    )


async def test_the_reads_and_the_versions_left_out_are_bounded(monkeypatch):
    monkeypatch.setattr(catalog_searcher, "_FILL_MAX_LEFT_OUT", 3)
    old = [chunk for day in range(1, 200) for chunk in _stamped(1, _CATALOG_STAMP - timedelta(days=day), f"old{day}-")]
    store = _FilteringStore(old)

    assert await _related(_searcher_over(store, _CATALOG_STAMP), limit=2) == []

    assert store.windows == [2, 4, 8, 16]
    assert [(f or "").count("file_id !=") for f in store.filters] == [0, 2, 3, 3]
