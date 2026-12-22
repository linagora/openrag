"""Unit tests for the pure-logic surface of :class:`MilvusVectorStore`.

These tests instantiate the store with both Milvus clients mocked out, so they
exercise filter-expression construction, ID coercion, entity layering, and the
``collection`` argument discipline without touching a live Milvus.

Integration tests that round-trip through a real Milvus 3.0 container live in
:mod:`test_milvus_store_integration` and are gated by the ``integration``
pytest marker.
"""

from __future__ import annotations

import asyncio
import re
import threading
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import grpc
import numpy as np
import pytest
import services.storage.milvus_store as milvus_store_module
from api.error_handlers import register_error_handlers
from core.config.infrastructure import VectorDBConfig
from core.models.chunk import Chunk, ChunkType
from core.models.retrieval_trace import TraceCandidate
from core.retrieval.trace import RetrievalDiagnosticsContext, RetrievalTraceBuilder
from core.utils.exceptions import (
    FileFenceLostError,
    UnexpectedVDBError,
    VDBConnectionError,
    VDBCreateOrLoadCollectionError,
    VDBDeleteError,
    VDBDeleteUnavailableError,
    VDBError,
    VDBInsertError,
    VDBSchemaMigrationRequiredError,
    VDBSearchError,
    VDBUnavailableError,
)
from core.utils.failure_kind import classify_failure
from core.vector_stores import VectorStore, VectorWrite
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pymilvus import DataType, MilvusClient, MilvusException
from pymilvus.client.entity_helper import convert_to_json
from pymilvus.client.prepare import Prepare
from services.storage.milvus_store import (
    MAX_SECTION_ID,
    SCHEMA_VERSION_PROPERTY_KEY,
    MilvusVectorStore,
    _changed_by_float64,
    _estimated_row_bytes,
    _finish_write,
    _milvus_preserves_dynamic_int64,
    analyzer_params,
)


@pytest.mark.parametrize(
    ("file_scope", "scope_kind", "expected_reason"),
    [
        (["workspace-file"], "workspace", "workspace_filter"),
        (["attachment-file"], "attachment", "attachment_filter"),
        ("requested-file", "file", "file_filter"),
    ],
)
def test_diagnostic_file_removal_uses_explicit_scope_kind(
    store,
    file_scope,
    scope_kind,
    expected_reason,
):
    filters = {
        "partition": ["allowed"],
        "file_id": file_scope,
        "_trace_file_scope_kind": scope_kind,
    }

    relaxed, detected_scope, temporal_relaxed, detected_kind = store._relaxed_diagnostic_filters(filters)
    marked = store._mark_dense_filter_removals(
        [TraceCandidate(id="candidate", document_id="outside", rank=1)],
        set(),
        file_scope=detected_scope,
        file_scope_kind=detected_kind,
        temporal_relaxed=temporal_relaxed,
        similarity_threshold=0.5,
    )

    assert marked[0].removal_reason.code == expected_reason
    assert "_trace_file_scope_kind" not in store._build_filter_expr(filters)
    assert "_trace_file_scope_kind" not in store._build_filter_expr(relaxed)


@pytest.mark.parametrize("scope_kind", [None, "unknown"])
def test_diagnostic_filter_relaxation_preserves_unclassified_file_scope(store, scope_kind):
    filters = {"partition": ["allowed"], "file_id": ["authorized-file"]}
    if scope_kind is not None:
        filters["_trace_file_scope_kind"] = scope_kind

    relaxed, detected_scope, _temporal_relaxed, detected_kind = store._relaxed_diagnostic_filters(filters)

    assert relaxed["file_id"] == ["authorized-file"]
    assert detected_scope is None
    assert detected_kind is None


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


async def test_metadata_scan_rejects_wildcard_without_querying(store):
    with pytest.raises(ValueError):
        await anext(store.iter_chunk_metadata("default", partition="all"))
    store._client.query_iterator.assert_not_called()


def test_vector_store_requires_metadata_iterator():
    incomplete = type(
        "IncompleteStore",
        (VectorStore,),
        {
            name: lambda *args, **kwargs: None
            for name in VectorStore.__abstractmethods__
            if name != "iter_chunk_metadata"
        },
    )
    with pytest.raises(TypeError, match="iter_chunk_metadata"):
        incomplete()


@pytest.mark.parametrize("phase", ["creation", "next"])
async def test_metadata_scan_closes_iterator_created_after_cancellation(store, phase):
    started = threading.Event()
    release = threading.Event()
    iterator = MagicMock()

    def create(**kwargs):
        if phase == "creation":
            block()
        return iterator

    def block():
        started.set()
        assert release.wait(5)
        return []

    if phase == "next":
        iterator.next.side_effect = block
    iterator.close.side_effect = lambda: release.is_set() or pytest.fail("Closed during an active thread call")

    store._client.query_iterator.side_effect = create
    pages = store.iter_chunk_metadata("default", partition="a")
    task = asyncio.create_task(anext(pages))
    try:
        assert await asyncio.to_thread(started.wait, 5)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.to_thread(lambda: None)
    iterator.close.assert_called_once()


async def test_wildcard_repair_cannot_delete_healthy_tenants(store):
    from datetime import UTC, datetime

    from services.storage.reconciliation import reconcile_partition

    catalog = AsyncMock()
    catalog.get_indexed_documents.return_value = {
        ("a", "f"): datetime(2000, 1, 1, tzinfo=UTC),
        ("b", "g"): datetime(2000, 1, 1, tzinfo=UTC),
    }
    iterator = MagicMock()
    iterator.next.side_effect = [
        [
            {"_id": 1, "partition": "a", "file_id": "f", "indexed_at": "2000-01-01T00:00:00+00:00"},
            {"_id": 2, "partition": "b", "file_id": "g", "indexed_at": "2000-01-01T00:00:00+00:00"},
        ],
        [],
    ]
    store._client.query_iterator.return_value = iterator
    store.delete = AsyncMock()
    with pytest.raises(ValueError):
        _ = [event async for event in reconcile_partition(catalog, store, "default", "all", repair=True)]
    store.delete.assert_not_awaited()
    store._client.query_iterator.assert_not_called()
    catalog.get_indexed_documents.assert_not_awaited()


@pytest.mark.parametrize("phase", ["creation", "next"])
async def test_metadata_scan_does_not_spin_when_shutdown_cancels_all_tasks(store, monkeypatch, phase):
    started = threading.Event()
    release = threading.Event()
    iterator = MagicMock()
    children = []
    create_task = asyncio.create_task
    shield = asyncio.shield
    cancelled_awaits = 0

    def track(coro):
        child = create_task(coro)
        children.append(child)
        return child

    def bounded_shield(task):
        # Fail deterministically instead of hanging the suite if a cancelled
        # cleanup task is retried forever during event-loop shutdown.
        nonlocal cancelled_awaits
        if task.cancelled():
            cancelled_awaits += 1
            assert cancelled_awaits <= 1, "Retrying an already cancelled cleanup task"
        return shield(task)

    def block():
        started.set()
        assert release.wait(5)
        return []

    def create(**kwargs):
        if phase == "creation":
            block()
        return iterator

    monkeypatch.setattr(asyncio, "create_task", track)
    monkeypatch.setattr(asyncio, "shield", bounded_shield)
    store._client.query_iterator.side_effect = create
    if phase == "next":
        iterator.next.side_effect = block
    pages = store.iter_chunk_metadata("default", partition="a")
    consumer = create_task(anext(pages))
    try:
        assert await asyncio.to_thread(started.wait, 5)
        consumer.cancel()
        await asyncio.sleep(0)
        assert len(children) >= 2
        for child in children:
            child.cancel()
        consumer.cancel()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await consumer


async def test_filter_queries_bound_each_page_with_the_configured_timeout(store):
    iterator = MagicMock()
    iterator.next.side_effect = [[{"_id": 1}], []]
    store._client.query_iterator.return_value = iterator

    assert await store.query_ids_by_filter("test_collection", {"partition": "p"}) == ["1"]

    assert store._client.query_iterator.call_args.kwargs["timeout"] == store._timeout
    # The iterator's constructor describes the collection without a deadline:
    # a bounded describe goes first.
    calls = [name for name, *_ in store._client.mock_calls if name in {"describe_collection", "query_iterator"}]
    assert calls == ["describe_collection", "query_iterator"]
    assert store._client.describe_collection.call_args.kwargs["timeout"] == store._timeout


@pytest.mark.parametrize("scan", ["filter", "metadata"])
async def test_a_milvus_that_does_not_answer_fails_before_the_iterator_is_built(store, scan):
    store._client.describe_collection.side_effect = TimeoutError("deadline exceeded")
    store._client.query_iterator.return_value.next.return_value = []

    with pytest.raises(TimeoutError):
        if scan == "filter":
            await store.query_ids_by_filter("test_collection", {"partition": "p"})
        else:
            async for _ in store.iter_chunk_metadata("test_collection", partition="p"):
                pass

    store._client.query_iterator.assert_not_called()


async def test_a_query_of_every_field_bounds_its_schema_read_for_page_sizing(store):
    """``"*"`` carries the vectors, so the page size reads the live schema first: bounded too."""
    store._client.query_iterator.return_value.next.return_value = []

    await store.query_chunks_by_filter("test_collection", {"file_id": "f"}, output_fields=["*"])

    describes = store._client.describe_collection.call_args_list
    assert len(describes) == 2  # page sizing, then the iterator's
    assert all(c.kwargs.get("timeout") == store._timeout for c in describes)


async def test_metadata_scan_yields_pages_without_draining_and_closes(store):
    iterator = MagicMock()
    iterator.next.side_effect = [[{"_id": 1, "file_id": "f"}], [{"_id": 2, "file_id": "g"}], []]
    store._client.query_iterator.return_value = iterator
    pages = store.iter_chunk_metadata("test_collection", partition='tenant"a', batch_size=2)
    assert await anext(pages) == [{"_id": 1, "file_id": "f"}]
    assert iterator.next.call_count == 1
    await pages.aclose()
    iterator.close.assert_called_once()
    kwargs = store._client.query_iterator.call_args.kwargs
    assert kwargs["filter"] == 'partition == "tenant\\"a"'
    assert kwargs["batch_size"] == 2
    assert kwargs["output_fields"] == ["_id", "partition", "file_id", "indexed_at"]
    assert kwargs["consistency_level"] == "Strong"


async def test_metadata_scan_closes_on_error_and_empty_filter_reads_nothing(store):
    assert [p async for p in store.iter_chunk_metadata("default", partition="a", file_ids=[])] == []
    store._client.query_iterator.assert_not_called()
    iterator = MagicMock()
    iterator.next.side_effect = RuntimeError("scan failed")
    store._client.query_iterator.return_value = iterator
    with pytest.raises(RuntimeError, match="scan failed"):
        _ = [p async for p in store.iter_chunk_metadata("default", partition="a")]
    iterator.close.assert_called_once()


async def test_filter_query_defaults_to_every_field_but_the_vectors(store):
    """Naming a field the schema lacks would make Milvus drop the dynamic ones,
    so the default projection is read from the live schema, once."""
    store._client.describe_collection.return_value = {
        "fields": [
            {"name": "_id", "type": DataType.INT64},
            {"name": "text", "type": DataType.VARCHAR},
            {"name": "partition", "type": DataType.VARCHAR},
            {"name": "file_id", "type": DataType.VARCHAR},
            {"name": "vector_a", "type": DataType.FLOAT_VECTOR},
            {"name": "created_at", "type": DataType.TIMESTAMPTZ},
            {"name": "sparse", "type": DataType.SPARSE_FLOAT_VECTOR},
        ],
        "enable_dynamic_field": True,
    }
    iterator = MagicMock()
    iterator.next.return_value = []
    store._client.query_iterator.return_value = iterator

    await store.query_chunks_by_filter("test_collection", {"file_id": "f"})
    await store.query_chunks_by_filter("test_collection", {"file_id": "g"})

    projections = [c.kwargs["output_fields"] for c in store._client.query_iterator.call_args_list]
    assert projections == [["_id", "text", "partition", "file_id", "created_at", "$meta"]] * 2
    # Read for the projection once; the iterator's own describe is per query.
    # Every describe on the path is bounded.
    describes = store._client.describe_collection.call_args_list
    assert all(c.kwargs.get("timeout") == store._timeout for c in describes)
    assert len([c for c in describes if c.args]) == 1
    # Rows written back need their vectors, so an explicit "*" is kept.
    await store.query_chunks_by_filter("test_collection", {"file_id": "f"}, output_fields=["*"])
    assert store._client.query_iterator.call_args.kwargs["output_fields"] == ["*"]


async def test_close_releases_sync_client_even_if_async_client_fails(store):
    store._async_client.close = AsyncMock(side_effect=RuntimeError("close failed"))
    with pytest.raises(RuntimeError, match="close failed"):
        await store.aclose()
    store._client.close.assert_called_once()


def test_milvus_search_error_keeps_its_http_status_and_details(store: MilvusVectorStore) -> None:
    """Mixed import roots must not turn a storage error into UNEXPECTED_ERROR (#885)."""
    store._async_client.hybrid_search = AsyncMock(side_effect=MilvusException(1, "search unavailable"))
    app = FastAPI()
    register_error_handlers(app)

    @app.get("/search")
    async def search():
        return await store.search([0.1, 0.2], query_text="test", vector_field=FIELD)

    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/search")

    assert response.status_code == 422
    assert response.json()["detail"].startswith("[VDB_SEARCH_ERROR]: Milvus hybrid search failed:")
    assert "search unavailable" in response.json()["detail"]
    assert response.json()["extra"] == {"collection_name": "test_collection"}


@pytest.fixture
def vdb_config() -> VectorDBConfig:
    """A config bound to a non-default collection name so ``_resolve_collection``
    has a real value to validate against (a ``vdb_test`` default would collide
    with the ABC sentinel in some assertions).
    """
    return VectorDBConfig(
        host="milvus-test",
        port=19530,
        collection_name="test_collection",
        hybrid_search=True,
        schema_version=1,
    )


class _RpcError(grpc.RpcError):
    """A raw gRPC error as pymilvus re-raises it, with its code."""

    def __init__(self, code: grpc.StatusCode) -> None:
        super().__init__(code.name)
        self._code = code

    def code(self) -> grpc.StatusCode:
        return self._code


@pytest.fixture
def store(vdb_config: VectorDBConfig, monkeypatch: pytest.MonkeyPatch) -> MilvusVectorStore:
    """A ``MilvusVectorStore`` with both pymilvus clients mocked.

    Use this for pure-logic tests. Methods that drive the client (``upsert``,
    ``search``, ...) will hit the mocks; assert on mock calls if you must.

    Patch the clients in the same module used by production callers.
    """
    import services.storage.milvus_store as _store_mod

    monkeypatch.setattr(_store_mod, "MilvusClient", MagicMock())
    monkeypatch.setattr(_store_mod, "AsyncMilvusClient", MagicMock())
    built = MilvusVectorStore(vdb_config)
    # Construction probes the schema version for the startup warning; that is
    # setup noise, not something a test asserting on client calls should see.
    built._client.reset_mock()
    _ready_for_search(built)
    return built


def test_constructor_closes_sync_client_when_async_client_fails(vdb_config, monkeypatch):
    import services.storage.milvus_store as _store_mod

    sync_client = MagicMock()
    monkeypatch.setattr(_store_mod, "MilvusClient", MagicMock(return_value=sync_client))
    monkeypatch.setattr(
        _store_mod,
        "AsyncMilvusClient",
        MagicMock(side_effect=MilvusException(message="async client failed")),
    )

    with pytest.raises(VDBConnectionError, match="async client failed"):
        MilvusVectorStore(vdb_config)

    sync_client.close.assert_called_once_with()


#: The dense field the tests read and write.
FIELD = "vector_test"


def _ready_for_search(store: MilvusVectorStore) -> None:
    """Skip the once-per-process schema gate and report ``FIELD`` as present.

    Both would otherwise go to the mocked client, whose MagicMock answers read
    as "wrong version" and "no fields". Tests of the gate itself reset these.
    """
    store._search_schema_checked = True
    store._dense_fields_cache = frozenset({FIELD})


# ---------------------------------------------------------------------------
# _format_value
# ---------------------------------------------------------------------------


async def test_health_accepts_a_fresh_collection_and_bounds_the_rpc(store):
    store._async_client.has_collection = AsyncMock(return_value=False)
    await store.check_health()
    store._async_client.has_collection.assert_awaited_once_with("test_collection", timeout=2.0)
    store._async_client.has_collection.side_effect = MilvusException(1, "unavailable")
    with pytest.raises(MilvusException):
        await store.check_health()


async def test_health_refuses_a_collection_awaiting_migration_until_it_is_migrated(store):
    # The fixture's build expects version 1. Searches refuse version 0, so readiness must too (#1064).
    store._async_client.has_collection = AsyncMock(return_value=True)
    store._async_client.describe_collection = AsyncMock(return_value={"properties": {SCHEMA_VERSION_PROPERTY_KEY: "0"}})
    with pytest.raises(VDBSchemaMigrationRequiredError):
        await store.check_health()
    store._async_client.describe_collection.assert_awaited_once_with("test_collection", timeout=2.0)

    # The migration runs while the pod is up: readiness recovers without a restart.
    store._async_client.describe_collection.return_value = {"properties": {SCHEMA_VERSION_PROPERTY_KEY: "1"}}
    await store.check_health()

    # A confirmed version is not read again on every probe.
    await store.check_health()
    assert store._async_client.describe_collection.await_count == 2


async def test_health_refuses_a_collection_ahead_of_the_build(store):
    store._async_client.has_collection = AsyncMock(return_value=True)
    store._async_client.describe_collection = AsyncMock(return_value={"properties": {SCHEMA_VERSION_PROPERTY_KEY: "2"}})
    with pytest.raises(VDBSchemaMigrationRequiredError):
        await store.check_health()


class TestFormatValue:
    def test_int_renders_unquoted(self) -> None:
        assert MilvusVectorStore._format_value(42) == "42"

    def test_float_renders_unquoted(self) -> None:
        assert MilvusVectorStore._format_value(3.14) == "3.14"

    def test_true_renders_lowercase(self) -> None:
        assert MilvusVectorStore._format_value(True) == "true"

    def test_false_renders_lowercase(self) -> None:
        # bool is an int subclass — make sure we hit the bool branch first.
        assert MilvusVectorStore._format_value(False) == "false"

    def test_string_is_double_quoted(self) -> None:
        assert MilvusVectorStore._format_value("alice") == '"alice"'

    def test_string_escapes_double_quotes(self) -> None:
        assert MilvusVectorStore._format_value('a"b') == '"a\\"b"'

    def test_string_escapes_backslashes(self) -> None:
        assert MilvusVectorStore._format_value("a\\b") == '"a\\\\b"'

    def test_string_escape_order(self) -> None:
        # Backslash must be escaped before the quote so we don't double-escape
        # the quote's preceding backslash.
        assert MilvusVectorStore._format_value('a\\"b') == '"a\\\\\\"b"'


# ---------------------------------------------------------------------------
# _build_filter_expr
# ---------------------------------------------------------------------------


class TestBuildFilterExpr:
    def test_none_yields_empty(self, store: MilvusVectorStore) -> None:
        assert store._build_filter_expr(None) == ""

    def test_empty_dict_yields_empty(self, store: MilvusVectorStore) -> None:
        assert store._build_filter_expr({}) == ""

    def test_scalar_partition(self, store: MilvusVectorStore) -> None:
        assert store._build_filter_expr({"partition": "p1"}) == 'partition == "p1"'

    def test_list_partition(self, store: MilvusVectorStore) -> None:
        expr = store._build_filter_expr({"partition": ["p1", "p2"]})
        assert expr == 'partition in ["p1", "p2"]'

    def test_partition_wildcard_is_skipped(self, store: MilvusVectorStore) -> None:
        # 'all' is the documented wildcard — should produce no partition clause.
        assert store._build_filter_expr({"partition": "all"}) == ""

    def test_partition_wildcard_alone_in_list_is_skipped(self, store: MilvusVectorStore) -> None:
        # Wildcard on its own in a list is still a wildcard — no partition clause.
        assert store._build_filter_expr({"partition": ["all"]}) == ""

    def test_partition_wildcard_mixed_with_explicit_raises(self, store: MilvusVectorStore) -> None:
        # Mixing the wildcard with explicit partitions would silently widen the
        # query/delete scope to every partition. Reject rather than absorb.
        with pytest.raises(ValueError, match="cannot mix wildcard"):
            store._build_filter_expr({"partition": ["all", "p1"]})

    def test_empty_partition_list_matches_nothing(self, store: MilvusVectorStore) -> None:
        # SECURITY (fail closed): an empty partition list means the caller
        # resolved to NO accessible partition (e.g. a user with zero
        # memberships hitting `openrag-all`). It must match nothing, never
        # every partition. Failing open here dropped the clause and leaked
        # cross-tenant rows — a query scoped to one partition returning
        # another tenant's chunks. Reverting the fix yields "" (unfiltered →
        # all partitions), so this test guards the regression.
        assert store._build_filter_expr({"partition": []}) == "1 == 0"

    def test_empty_partition_tuple_matches_nothing(self, store: MilvusVectorStore) -> None:
        # Same fail-closed guarantee for a tuple (both list and tuple are
        # accepted partition-scope shapes).
        assert store._build_filter_expr({"partition": ()}) == "1 == 0"

    def test_empty_partition_scope_dominates_other_filters(self, store: MilvusVectorStore) -> None:
        # An empty partition scope must dominate: even with a permissive raw
        # expr present, the result stays match-nothing — a caller cannot widen
        # an empty scope back to every partition through another filter.
        assert store._build_filter_expr({"partition": [], "expr": "text != ''"}) == "1 == 0"

    def test_empty_partition_scope_dominates_file_id_filter(self, store: MilvusVectorStore) -> None:
        # Same dominance against a scalar/IN co-filter — an empty partition
        # scope short-circuits before any other key is rendered.
        assert store._build_filter_expr({"partition": [], "file_id": ["f1"]}) == "1 == 0"

    def test_scalar_field(self, store: MilvusVectorStore) -> None:
        assert store._build_filter_expr({"file_id": "abc"}) == 'file_id == "abc"'

    def test_list_field_becomes_in(self, store: MilvusVectorStore) -> None:
        expr = store._build_filter_expr({"file_id": ["a", "b"]})
        assert expr == 'file_id in ["a", "b"]'

    def test_empty_list_field_matches_nothing(self, store: MilvusVectorStore) -> None:
        # An empty IN list cannot be expressed in Milvus, so short-circuit to
        # an always-false comparison — callers get an empty result set instead
        # of a syntax error. A bare ``false`` literal is rejected by Milvus 3.0
        # ("predicate is not a boolean expression"), so it must be ``1 == 0``.
        assert store._build_filter_expr({"file_id": []}) == "1 == 0"

    def test_raw_expr_appended(self, store: MilvusVectorStore) -> None:
        expr = store._build_filter_expr({"expr": "created_at > ISO '2025-01-01'"})
        assert expr == "created_at > ISO '2025-01-01'"

    def test_raw_expr_combined_with_partition(self, store: MilvusVectorStore) -> None:
        # Multiple predicates are each parenthesised so the raw user expr cannot
        # escape the partition scope via operator precedence.
        expr = store._build_filter_expr({"partition": "p1", "expr": "page > 5"})
        assert expr == '(partition == "p1") and (page > 5)'

    def test_partition_and_field_joined_with_and(self, store: MilvusVectorStore) -> None:
        expr = store._build_filter_expr({"partition": "p1", "file_id": "f1"})
        assert expr == '(partition == "p1") and (file_id == "f1")'

    def test_int_value_passes_through(self, store: MilvusVectorStore) -> None:
        assert store._build_filter_expr({"page": 7}) == "page == 7"

    def test_user_expr_with_or_cannot_escape_partition_scope(self, store: MilvusVectorStore) -> None:
        # A viewer-supplied filter with `or` must stay contained within the
        # partition predicate: `and` binds tighter than `or` in Milvus, so
        # without parentheses this would read another tenant's chunks.
        expr = store._build_filter_expr({"partition": "p1", "expr": 'text != "" or partition == "other"'})
        assert expr == '(partition == "p1") and (text != "" or partition == "other")'


# ---------------------------------------------------------------------------
# _resolve_collection
# ---------------------------------------------------------------------------


class TestResolveCollection:
    def test_bound_name_passes(self, store: MilvusVectorStore) -> None:
        assert store._resolve_collection("test_collection") == "test_collection"

    def test_default_sentinel_passes(self, store: MilvusVectorStore) -> None:
        # The ABC default 'default' resolves to the bound collection — without
        # this, every ABC-typed caller that omits the kwarg would crash.
        assert store._resolve_collection("default") == "test_collection"

    def test_other_name_raises(self, store: MilvusVectorStore) -> None:
        with pytest.raises(ValueError, match=re.escape("test_collection")):
            store._resolve_collection("some_other_collection")

    def test_error_mentions_partition_guidance(self, store: MilvusVectorStore) -> None:
        # The error must tell callers where partitions actually go, otherwise
        # the failure looks like a generic bad-arg and people retry with the
        # partition name as the collection.
        with pytest.raises(ValueError, match="partitions go in filters"):
            store._resolve_collection("bad-name")


# ---------------------------------------------------------------------------
# ID round-trip
# ---------------------------------------------------------------------------


class TestIdRoundTrip:
    def test_numeric_string_coerces(self) -> None:
        assert MilvusVectorStore._str_id_to_milvus("12345") == 12345

    def test_non_numeric_returns_none(self) -> None:
        # UUIDs (e.g. freshly-built Chunks before insert) must not crash a batch
        # delete — the contract is "silently skip", asserted here.
        assert MilvusVectorStore._str_id_to_milvus("not-a-number") is None

    def test_empty_string_returns_none(self) -> None:
        assert MilvusVectorStore._str_id_to_milvus("") is None

    def test_int_to_string_roundtrip(self) -> None:
        assert MilvusVectorStore._milvus_id_to_str(12345) == "12345"

    def test_full_roundtrip(self) -> None:
        original = 9876543210
        as_str = MilvusVectorStore._milvus_id_to_str(original)
        back = MilvusVectorStore._str_id_to_milvus(as_str)
        assert back == original


# ---------------------------------------------------------------------------
# _gen_chunk_order_metadata
# ---------------------------------------------------------------------------


class TestChunkOrderMetadata:
    def test_zero_chunks(self) -> None:
        assert MilvusVectorStore._gen_chunk_order_metadata(0) == []

    def test_single_chunk_has_no_neighbours(self) -> None:
        out = MilvusVectorStore._gen_chunk_order_metadata(1)
        assert len(out) == 1
        assert out[0]["prev_section_id"] is None
        assert out[0]["next_section_id"] is None
        assert isinstance(out[0]["section_id"], int)

    def test_three_chunks_form_linked_list(self) -> None:
        out = MilvusVectorStore._gen_chunk_order_metadata(3)
        # Mid chunk points to both neighbours.
        assert out[1]["prev_section_id"] == out[0]["section_id"]
        assert out[1]["next_section_id"] == out[2]["section_id"]
        # Edges have one None each.
        assert out[0]["prev_section_id"] is None
        assert out[2]["next_section_id"] is None
        # Section IDs are monotonically increasing within a batch.
        assert out[0]["section_id"] < out[1]["section_id"] < out[2]["section_id"]

    def test_two_concurrent_calls_have_disjoint_ranges(self) -> None:
        a = MilvusVectorStore._gen_chunk_order_metadata(200)
        b = MilvusVectorStore._gen_chunk_order_metadata(200)
        ids_a = {row["section_id"] for row in a}
        ids_b = {row["section_id"] for row in b}
        assert ids_a.isdisjoint(ids_b)

    @pytest.mark.parametrize("draw", ["lowest", "highest"])
    def test_section_ids_stay_below_float64_rounding_limit(self, monkeypatch: pytest.MonkeyPatch, draw: str) -> None:
        """Keep section IDs safe on older Milvus builds that round dynamic numbers."""
        import services.storage.milvus_store as store_mod

        monkeypatch.setattr(store_mod.secrets, "randbelow", lambda k: 0 if draw == "lowest" else k - 1)
        rows = MilvusVectorStore._gen_chunk_order_metadata(10_000)
        ids = [row["section_id"] for row in rows]
        assert 0 <= min(ids) and max(ids) <= MAX_SECTION_ID
        assert all(int(float(i)) == i for i in ids)


# ---------------------------------------------------------------------------
# _safe_batch_size — shrink the query_iterator page for vector-inclusive reads
# ---------------------------------------------------------------------------


def _set_schema_dim(store: MilvusVectorStore, dim: int) -> None:
    """Make the store's mocked client report ``dim`` as the vector field size."""
    store._client.describe_collection.return_value = {
        "fields": [
            {"name": "text", "type": DataType.VARCHAR, "params": {}},
            {"name": FIELD, "type": DataType.FLOAT_VECTOR, "params": {"dim": dim}},
            {"name": "sparse", "type": DataType.SPARSE_FLOAT_VECTOR, "params": {}},
        ]
    }


def _break_schema_probe(store: MilvusVectorStore) -> None:
    """Make the schema probe raise, forcing the dimension fallback chain."""
    store._client.describe_collection.side_effect = RuntimeError("no collection")


class TestSafeBatchSize:
    def test_explicit_scalar_projection_keeps_large_default(self, store: MilvusVectorStore) -> None:
        # No vector and no wildcard → tiny rows → keep the large default page,
        # without even probing the dimension.
        assert store._safe_batch_size(["_id"]) == 16_000
        assert store._safe_batch_size(["partition", "file_id"]) == 16_000

    def test_wildcard_is_treated_as_vector_inclusive(self, store: MilvusVectorStore) -> None:
        # Milvus 3.0 returns every dense vector for ``["*"]`` too, so a
        # wildcard page must shrink even without an explicit vector field.
        _set_schema_dim(store, 1024)
        assert store._safe_batch_size(["*"]) == 3_276

    def test_vector_request_shrinks_page(self, store: MilvusVectorStore) -> None:
        _set_schema_dim(store, 1024)
        # 32 MiB budget / (1024*4 + 6144) bytes-per-row = 3276, well under 16k.
        assert store._safe_batch_size([FIELD]) == 3_276

    def test_larger_embedder_shrinks_further(self, store: MilvusVectorStore) -> None:
        _set_schema_dim(store, 4096)
        page = store._safe_batch_size([FIELD])
        assert page == (32 * 1024 * 1024) // (4096 * 4 + 6_144)  # 1489
        assert page < 3_276  # bigger vectors → fewer rows per page

    def test_bounded_query_stops_iterator_at_requested_limit(self, store: MilvusVectorStore) -> None:
        iterator = MagicMock()
        iterator.next.side_effect = [
            [{"_id": 1}, {"_id": 2}],
            [{"_id": 3}],
        ]
        store._client.query_iterator.return_value = iterator

        rows = store._iter_query("partition == 'p1'", ["_id"], limit=2)

        assert rows == [{"_id": 1}, {"_id": 2}]
        assert iterator.next.call_count == 1
        assert store._client.query_iterator.call_args.kwargs["batch_size"] == 2
        iterator.close.assert_called_once()

    def test_schema_dim_preferred_over_initialize_value(self, store: MilvusVectorStore) -> None:
        # The edge case: initialize() recorded 1024, but the existing collection
        # is really 4096 (initialize's value is ignored for an existing
        # collection). Page sizing must trust the schema — the real on-the-wire
        # size — not the possibly-stale initialize() value.
        store._embedding_dimension = 1024
        _set_schema_dim(store, 4096)
        assert store._safe_batch_size(["*"]) == (32 * 1024 * 1024) // (4096 * 4 + 6_144)  # 1489

    def test_a_field_added_by_another_process_is_counted(self, store: MilvusVectorStore) -> None:
        _set_schema_dim(store, 1024)
        store._safe_batch_size(["*"])
        _set_schema_dim(store, 4096)
        assert store._safe_batch_size(["*"]) == (32 * 1024 * 1024) // (4096 * 4 + 6_144)

    def test_falls_back_to_initialize_value_when_schema_unreadable(self, store: MilvusVectorStore) -> None:
        # Schema probe fails → use the initialize() value rather than guessing.
        _break_schema_probe(store)
        store._embedding_dimension = 1024
        assert store._safe_batch_size(["*"]) == 3_276

    def test_falls_back_to_conservative_cap_when_dim_unknown(self, store: MilvusVectorStore) -> None:
        import services.storage.milvus_store as store_mod

        # No initialize() value AND schema unreadable (e.g. collection absent) →
        # conservative large dim, never a small guess that would over-size the
        # page (too many rows) for a high-dim collection.
        _break_schema_probe(store)
        assert store._embedding_dimension is None
        page = store._safe_batch_size([FIELD])
        assert page == (32 * 1024 * 1024) // (store_mod._UNKNOWN_VECTOR_DIM * 4 + 6_144)

    def test_page_never_exceeds_default_cap(self, store: MilvusVectorStore) -> None:
        _set_schema_dim(store, 1)
        assert store._safe_batch_size([FIELD]) <= 16_000

    def test_every_dense_field_counts_toward_the_row(self, store: MilvusVectorStore) -> None:
        # "*" returns every embedder's field.
        store._client.describe_collection.return_value = {
            "fields": [
                {"name": "vector_a", "type": DataType.FLOAT_VECTOR, "params": {"dim": 1024}},
                {"name": "vector_b", "type": DataType.FLOAT_VECTOR, "params": {"dim": 3072}},
            ]
        }
        assert store._safe_batch_size(["*"]) == (32 * 1024 * 1024) // (4096 * 4 + 6_144)


# ---------------------------------------------------------------------------
# _chunk_to_entity
# ---------------------------------------------------------------------------


def _make_chunk(**overrides: Any) -> Chunk:
    defaults: dict[str, Any] = {
        "text": "hello",
        "document_id": "doc-1",
        "partition": "p1",
        "embedding": [0.1, 0.2, 0.3],
        "chunk_type": ChunkType.TEXT,
        "metadata": {"author": "alice"},
    }
    defaults.update(overrides)
    return Chunk(**defaults)


def _wrap_deep_metadata(leaf: Any, depth: int, kind: str, *, siblings: bool = False) -> Any:
    value = leaf
    for index in range(depth):
        use_dict = kind == "dict" or (kind == "mixed" and index % 2 == 0)
        if use_dict:
            value = {"child": value, "label": f"level-{index}"} if siblings else {"child": value}
        else:
            value = [value, f"level-{index}"] if siblings else [value]
    return value


def _deep_leaf(value: Any, depth: int, kind: str, *, siblings: bool = False) -> Any:
    for index in reversed(range(depth)):
        use_dict = kind == "dict" or (kind == "mixed" and index % 2 == 0)
        if use_dict:
            if siblings:
                assert list(value) == ["child", "label"]
                assert value["label"] == f"level-{index}"
            value = value["child"]
        else:
            if siblings:
                assert len(value) == 2
                assert value[1] == f"level-{index}"
            value = value[0]
    return value


class TestChunkToEntity:
    @staticmethod
    def _entity(**overrides: Any) -> dict[str, Any]:
        chunk = _make_chunk(**overrides)
        order = {"prev_section_id": 1, "section_id": 2, "next_section_id": 3}
        return MilvusVectorStore._chunk_to_entity(
            chunk,
            indexed_at="2026-01-01T00:00:00+00:00",
            order=order,
            vector_field=FIELD,
        )

    def test_typed_fields_present(self) -> None:
        entity = self._entity()
        assert entity["text"] == "hello"
        assert entity["partition"] == "p1"
        assert entity["file_id"] == "doc-1"
        assert entity[FIELD] == [0.1, 0.2, 0.3]
        assert "vector" not in entity
        assert entity["chunk_type"] == "text"

    def test_indexed_at_stamped(self) -> None:
        assert self._entity()["indexed_at"] == "2026-01-01T00:00:00+00:00"

    def test_order_metadata_merged(self) -> None:
        entity = self._entity()
        assert entity["prev_section_id"] == 1
        assert entity["section_id"] == 2
        assert entity["next_section_id"] == 3

    def test_metadata_passthrough(self) -> None:
        # Arbitrary metadata keys flow into the entity by design (dynamic schema).
        assert self._entity()["author"] == "alice"

    def test_typed_fields_win_over_metadata(self) -> None:
        # If caller-supplied metadata collides with a typed field, the typed
        # value wins — strict domain model > free-form dict.
        entity = self._entity(metadata={"partition": "WRONG", "file_id": "WRONG"})
        assert entity["partition"] == "p1"
        assert entity["file_id"] == "doc-1"

    def test_none_optional_fields_are_omitted(self) -> None:
        # token_count/header/context/content default to None; they must not
        # be stamped into the dynamic schema as nulls.
        entity = self._entity()
        for absent in ("token_count", "header", "context", "content"):
            assert absent not in entity, f"{absent} should be omitted when None"

    def test_set_optional_fields_present(self) -> None:
        entity = self._entity(token_count=42, header="H1", context="ctx", content="C")
        assert entity["token_count"] == 42
        assert entity["header"] == "H1"
        assert entity["context"] == "ctx"
        assert entity["content"] == "C"

    def test_id_is_not_in_entity(self) -> None:
        # Milvus assigns _id via auto_id=True; including it in the payload
        # would be rejected on insert.
        entity = self._entity()
        assert "_id" not in entity

    @staticmethod
    def _dynamic_bytes(entity: dict[str, Any]) -> int:
        static = {"text", "partition", "file_id", FIELD, *milvus_store_module.INDEXED_TIME_FIELDS}
        return milvus_store_module._json_bytes({k: v for k, v in entity.items() if k not in static})

    @pytest.mark.parametrize("key", ["source", "filename", "original_filename"])
    @pytest.mark.parametrize("location", ["root", "dict", "list"])
    @pytest.mark.asyncio
    async def test_oversized_identifying_metadata_fails_without_changes(
        self, store: MilvusVectorStore, key: str, location: str
    ) -> None:
        metadata: dict[str, Any] = {key: "a" * 70_000 + ".pdf"}
        if location == "dict":
            metadata = {"payload": metadata}
        elif location == "list":
            metadata = {"payload": [metadata]}
        chunk = _make_chunk(content="", context="", metadata=metadata)
        original = deepcopy(chunk.metadata)
        store._async_client.insert = AsyncMock(return_value={"insert_count": 1})

        with pytest.raises(VDBInsertError, match="(?i)dynamic metadata"):
            await store.upsert([chunk], vector_field=FIELD)

        assert chunk.metadata == original
        store._async_client.insert.assert_not_called()

    def test_fitting_preserves_identifiers_while_shortening_nested_body(self) -> None:
        entity = self._entity(
            metadata={
                "source": "/docs/source.pdf",
                "filename": "source.pdf",
                "original_filename": "original.pdf",
                "payload": [{"filename": "nested.pdf", "body": "x" * 70_000}],
            }
        )

        assert entity["source"] == "/docs/source.pdf"
        assert entity["filename"] == "source.pdf"
        assert entity["original_filename"] == "original.pdf"
        assert entity["payload"][0]["filename"] == "nested.pdf"
        assert 0 < len(entity["payload"][0]["body"]) < 70_000
        assert self._dynamic_bytes(entity) <= milvus_store_module.MAX_DYNAMIC_FIELD_BYTES

    @pytest.mark.parametrize("content_length", [40_000, 70_000])
    @pytest.mark.asyncio
    async def test_upsert_uses_independent_store_json_budgets(self, store, content_length: int) -> None:
        stores = [
            MilvusVectorStore(VectorDBConfig(json_max_length=32768, json_safety_margin_bytes=1024)),
            MilvusVectorStore(VectorDBConfig(json_max_length=49152, json_safety_margin_bytes=512)),
        ]
        for current, cap, target in zip(stores, [32768, 49152], [31744, 48640], strict=True):
            current._async_client.insert = AsyncMock(return_value={"insert_count": 1})
            chunk = _make_chunk(content="x" * content_length, metadata={"filename": "source.pdf"})

            assert await current.upsert([chunk], vector_field=FIELD) == 1

            entity = current._async_client.insert.call_args.kwargs["data"][0]
            if content_length > cap:
                assert self._dynamic_bytes(entity) == target
            else:
                assert entity["content"] == "x" * content_length
                assert self._dynamic_bytes(entity) <= cap
            assert entity["filename"] == "source.pdf"
            assert chunk.content == "x" * content_length

    @pytest.mark.asyncio
    async def test_default_store_budget_reserves_headroom(self, store: MilvusVectorStore) -> None:
        store._async_client.insert = AsyncMock(return_value={"insert_count": 1})

        await store.upsert([_make_chunk(content="x" * 70_000)], vector_field=FIELD)

        entity = store._async_client.insert.call_args.kwargs["data"][0]
        assert self._dynamic_bytes(entity) == 64_512

    @pytest.mark.parametrize(
        ("initial_size", "expected_size"),
        [(239, 239), (240, 240), (241, 241), (255, 255), (256, 256), (257, 240), (300, 240)],
    )
    def test_json_budget_only_adds_headroom_when_truncating(self, initial_size: int, expected_size: int) -> None:
        # The content key, quotes and braces use 14 bytes in compact JSON.
        original = "x" * (initial_size - 14)
        entity = {"content": original}

        milvus_store_module._fit_milvus_row_limits(
            entity, static_fields=set(), json_max_length=256, json_safety_margin_bytes=16
        )

        assert len(convert_to_json(entity)) == expected_size
        if initial_size <= 256:
            assert entity["content"] == original

    def test_protected_metadata_must_fit_the_truncation_target(self) -> None:
        # Empty content plus the protected filename occupy 250 bytes: below
        # the 256-byte cap, but above the 240-byte fitting target.
        entity = {"filename": "f" * 222, "content": "x" * 100}
        original = deepcopy(entity)

        with pytest.raises(VDBInsertError, match="(?i)dynamic metadata") as exc_info:
            milvus_store_module._fit_milvus_row_limits(
                entity, static_fields=set(), json_max_length=256, json_safety_margin_bytes=16
            )

        assert entity == original
        assert exc_info.value.extra["limit"] == 256
        assert exc_info.value.extra["target_bytes"] == 240
        assert exc_info.value.extra["minimum_bytes"] == 250

    def test_dynamic_size_matches_pymilvus_numpy_serialization(self) -> None:
        payload = {"values": np.arange(100_000)}
        assert milvus_store_module._json_bytes(payload) == len(convert_to_json(payload))

    @pytest.mark.parametrize("values", [["plain", '"quoted"', "é🙂", "\u0001\n\\", '{"json":"text"}']])
    def test_json_string_byte_sizes_match_pymilvus_container_encoding(self, values: list[str]) -> None:
        baseline = len(convert_to_json({"values": []}))
        predicted = baseline + sum(milvus_store_module._json_string_bytes(value) for value in values) + len(values) - 1

        assert predicted == len(convert_to_json({"values": values}))

    def test_many_nested_strings_use_incremental_sizing_and_one_warning(self, monkeypatch: pytest.MonkeyPatch) -> None:
        entity = {"payload": ["abcdefgh"] * 10_000}
        serializer = MagicMock(wraps=milvus_store_module.convert_to_json)
        logger = MagicMock()
        monkeypatch.setattr(milvus_store_module, "convert_to_json", serializer)
        monkeypatch.setattr(milvus_store_module, "logger", logger)

        milvus_store_module._fit_milvus_row_limits(entity, static_fields=set())

        full_payload_calls = [call for call in serializer.call_args_list if isinstance(call.args[0], dict)]
        assert len(full_payload_calls) <= 2
        logger.bind.assert_called_once()
        logger.bind.return_value.warning.assert_called_once()
        assert len(convert_to_json(entity)) <= milvus_store_module.MAX_DYNAMIC_FIELD_BYTES

    @pytest.mark.parametrize("depth", [0, 254, 300])
    @pytest.mark.parametrize("character", ["é", "🙂", '"', "\u0001"])
    @pytest.mark.parametrize(("cap", "margin", "target"), [(65536, 1024, 64512), (32768, 512, 32256)])
    def test_fitting_preserves_longest_prefix_for_serializer_encoding(
        self, depth: int, character: str, cap: int, margin: int, target: int
    ) -> None:
        nested: Any = 0
        for _ in range(depth):
            nested = {"child": nested}
        body = character * 40_000
        entity = {"payload": nested, "content": body}

        milvus_store_module._fit_milvus_row_limits(
            entity, static_fields=set(), json_max_length=cap, json_safety_margin_bytes=margin
        )

        assert entity["content"]
        assert body.startswith(entity["content"])
        assert len(entity["content"]) < len(body)
        assert len(convert_to_json(entity)) <= target
        assert len(convert_to_json({**entity, "content": entity["content"] + character})) > target

    @pytest.mark.parametrize("depth", [600, 1000, 1200])
    @pytest.mark.parametrize("kind", ["dict", "list", "mixed"])
    @pytest.mark.asyncio
    async def test_upsert_fits_deep_metadata_and_preserves_structure(
        self, store: MilvusVectorStore, depth: int, kind: str
    ) -> None:
        leaf = {"filename": "deep.pdf", "source": {"path": "keep  spacing"}, "body": "unchanged"}
        metadata = {"payload": _wrap_deep_metadata(leaf, depth, kind, siblings=True)}
        chunk = _make_chunk(content="x" * 70_000, metadata=metadata)
        store._async_client.insert = AsyncMock(return_value={"insert_count": 1})

        assert await store.upsert([chunk], vector_field=FIELD) == 1

        entity = store._async_client.insert.call_args.kwargs["data"][0]
        assert 0 < len(entity["content"]) < 70_000
        assert self._dynamic_bytes(entity) <= 64_512
        assert _deep_leaf(entity["payload"], depth, kind, siblings=True) == leaf
        assert leaf == {"filename": "deep.pdf", "source": {"path": "keep  spacing"}, "body": "unchanged"}
        assert chunk.content == "x" * 70_000

    def test_fitting_shortens_a_string_at_the_bottom_of_deep_metadata(self) -> None:
        leaf = {"filename": "deep.pdf", "body": "é" * 40_000}
        entity = {"payload": _wrap_deep_metadata(leaf, 1200, "mixed")}

        milvus_store_module._fit_milvus_row_limits(
            entity, static_fields=set(), json_max_length=70_000, json_safety_margin_bytes=1024
        )

        fitted = _deep_leaf(entity["payload"], 1200, "mixed")
        assert fitted["filename"] == "deep.pdf"
        assert fitted["body"] and leaf["body"].startswith(fitted["body"])
        assert len(fitted["body"]) < len(leaf["body"])
        assert len(convert_to_json(entity)) <= 68_976
        assert leaf["body"] == "é" * 40_000

    @pytest.mark.parametrize(
        "protected", [pytest.param("x" * 70_000, id="string"), pytest.param({"body": "x" * 70_000}, id="subtree")]
    )
    def test_deep_protected_metadata_that_cannot_fit_raises(self, protected: Any) -> None:
        leaf = {"source": protected}
        entity = {"payload": _wrap_deep_metadata(leaf, 1000, "dict"), "content": "x" * 70_000}
        original = deepcopy(protected)

        with pytest.raises(VDBInsertError, match="(?i)dynamic metadata"):
            milvus_store_module._fit_milvus_row_limits(entity, static_fields=set())

        assert leaf["source"] == original
        assert _deep_leaf(entity["payload"], 1000, "dict")["source"] == original
        assert entity["content"] == "x" * 70_000

    def test_equal_length_nested_strings_keep_their_original_priority(self) -> None:
        entity = {"payload": [{"body": "a" * 40_000}, {"body": "b" * 40_000}]}

        milvus_store_module._fit_milvus_row_limits(entity, static_fields=set())

        assert 0 < len(entity["payload"][0]["body"]) < 40_000
        assert entity["payload"][1]["body"] == "b" * 40_000
        assert len(convert_to_json(entity)) <= 64_512

    def test_equal_length_strings_keep_depth_first_priority(self) -> None:
        entity = {"payload": {"deep": {"body": "a" * 40_000}, "shallow": "b" * 40_000}}

        milvus_store_module._fit_milvus_row_limits(entity, static_fields=set())

        assert 0 < len(entity["payload"]["deep"]["body"]) < 40_000
        assert entity["payload"]["shallow"] == "b" * 40_000
        assert len(convert_to_json(entity)) <= 64_512

    def test_numpy_metadata_is_counted_when_content_is_truncated(self) -> None:
        body = "x" * 70_000
        entity = self._entity(content=body, metadata={"payload": np.arange(1_000)})

        assert self._dynamic_bytes(entity) <= milvus_store_module.MAX_DYNAMIC_FIELD_BYTES
        assert entity["content"].startswith("x")
        assert len(entity["content"]) < len(body)

    def test_nested_metadata_string_is_truncated_to_fit(self) -> None:
        body = "x" * 70_000
        chunk = _make_chunk(metadata={"payload": {"body": body}})
        entity = MilvusVectorStore._chunk_to_entity(
            chunk,
            indexed_at="2026-01-01T00:00:00+00:00",
            order={"prev_section_id": 1, "section_id": 2, "next_section_id": 3},
            vector_field=FIELD,
        )

        assert self._dynamic_bytes(entity) <= milvus_store_module.MAX_DYNAMIC_FIELD_BYTES
        assert entity["payload"]["body"].startswith("x")
        assert len(entity["payload"]["body"]) < len(body)
        assert chunk.metadata["payload"]["body"] == body

    def test_nested_list_metadata_string_is_truncated_to_fit(self) -> None:
        body = "x" * 70_000
        entity = self._entity(metadata={"payload": [{"body": body}]})

        assert self._dynamic_bytes(entity) <= milvus_store_module.MAX_DYNAMIC_FIELD_BYTES
        assert entity["payload"][0]["body"].startswith("x")
        assert len(entity["payload"][0]["body"]) < len(body)

    def test_nested_tuple_metadata_string_is_truncated_to_fit(self) -> None:
        body = "x" * 70_000
        chunk = _make_chunk(metadata={"payload": (body,)})
        entity = MilvusVectorStore._chunk_to_entity(
            chunk,
            indexed_at="2026-01-01T00:00:00+00:00",
            order={"prev_section_id": 1, "section_id": 2, "next_section_id": 3},
            vector_field=FIELD,
        )

        assert self._dynamic_bytes(entity) <= milvus_store_module.MAX_DYNAMIC_FIELD_BYTES
        assert entity["payload"][0].startswith("x")
        assert len(entity["payload"][0]) < len(body)
        assert chunk.metadata["payload"] == (body,)

    def test_numpy_string_metadata_is_truncated_to_fit(self) -> None:
        body = "x" * 70_000
        metadata = np.array([body])
        chunk = _make_chunk(metadata={"payload": metadata})
        entity = MilvusVectorStore._chunk_to_entity(
            chunk,
            indexed_at="2026-01-01T00:00:00+00:00",
            order={"prev_section_id": 1, "section_id": 2, "next_section_id": 3},
            vector_field=FIELD,
        )

        assert self._dynamic_bytes(entity) <= milvus_store_module.MAX_DYNAMIC_FIELD_BYTES
        assert entity["payload"][0].startswith("x")
        assert len(entity["payload"][0]) < len(body)
        assert metadata[0] == body

    @pytest.mark.asyncio
    async def test_irreducible_numpy_metadata_fails_before_milvus_insert(self, store: MilvusVectorStore) -> None:
        chunk = _make_chunk(metadata={"payload": np.arange(100_000)})

        with pytest.raises(VDBInsertError, match="(?i)dynamic metadata.*65536-byte limit"):
            await store.upsert([chunk], vector_field=FIELD)

        store._async_client.insert.assert_not_called()

    @pytest.mark.asyncio
    async def test_unsupported_metadata_serialization_raises_insert_error(self, store: MilvusVectorStore) -> None:
        chunk = _make_chunk(metadata={"amount": Decimal("1.25")})

        with pytest.raises(VDBInsertError, match="Failed to serialize dynamic metadata") as exc_info:
            await store.upsert([chunk], vector_field=FIELD)

        assert isinstance(exc_info.value.__cause__, TypeError)
        store._async_client.insert.assert_not_called()

    @pytest.mark.parametrize("container_kind", ["dict", "list", "tuple_list", "numpy_object_array"])
    def test_cyclic_metadata_fails_before_pymilvus_serialization(
        self, monkeypatch: pytest.MonkeyPatch, container_kind: str
    ) -> None:
        if container_kind == "dict":
            value: Any = {}
            value["self"] = value
        elif container_kind == "list":
            value = []
            value.append(value)
        elif container_kind == "tuple_list":
            child: list[Any] = []
            value = (child,)
            child.append(value)
        else:
            value = np.empty(1, dtype=object)
            value[0] = value

        serializer = MagicMock(side_effect=AssertionError("serializer must not receive cyclic metadata"))
        monkeypatch.setattr(milvus_store_module, "convert_to_json", serializer)

        with pytest.raises(VDBInsertError, match="Cyclic dynamic metadata"):
            milvus_store_module._fit_milvus_row_limits(
                {"file_id": "doc-1", "payload": value},
                static_fields={"file_id"},
            )

        serializer.assert_not_called()

    def test_shared_acyclic_metadata_is_accepted(self) -> None:
        shared = {"value": "present"}
        entity = {"left": shared, "right": shared}

        milvus_store_module._fit_milvus_row_limits(entity, static_fields=set())

        assert entity["left"] == {"value": "present"}
        assert entity["right"] == {"value": "present"}

    @pytest.mark.parametrize(
        ("field", "container_kind"),
        [("content", "dict"), ("content", "list"), ("context", "dict"), ("context", "list")],
    )
    def test_nested_strings_under_shrinkable_fields_are_truncated(self, field: str, container_kind: str) -> None:
        body = "x" * 70_000
        value: Any = {"body": body} if container_kind == "dict" else [{"body": body}]
        entity = {"file_id": "doc-1", field: value}

        milvus_store_module._fit_milvus_row_limits(entity, static_fields={"file_id"})

        truncated = entity[field]["body"] if container_kind == "dict" else entity[field][0]["body"]
        assert len(truncated) < len(body)
        assert milvus_store_module._json_bytes({field: entity[field]}) <= milvus_store_module.MAX_DYNAMIC_FIELD_BYTES

    def test_last_string_can_be_truncated_to_fit(self) -> None:
        body = "x" * 70_000
        entity = {"payload": body}

        milvus_store_module._fit_milvus_row_limits(entity, static_fields=set())

        assert len(entity["payload"]) < len(body)
        assert milvus_store_module._json_bytes(entity) <= milvus_store_module.MAX_DYNAMIC_FIELD_BYTES

    def test_oversized_content_is_truncated_to_fit_the_dynamic_field(self) -> None:
        # A 70 000-byte chunk body used to fail the whole file's insert
        # (VDB_INSERT_ERROR); it is now stored, shortened, with the rest intact.
        body = "| cell |" + " " * 69_990
        entity = self._entity(text=body[:1000], content=body, context="ctx", metadata={"title": "t"})
        assert self._dynamic_bytes(entity) <= milvus_store_module.MAX_DYNAMIC_FIELD_BYTES
        assert entity["content"].startswith("| cell |")
        assert entity["context"] == "ctx"
        assert entity["title"] == "t"

    def test_escaping_heavy_content_still_fits(self) -> None:
        # Quotes and newlines take two bytes each once JSON-escaped.
        body = '"\n' * 40_000
        entity = self._entity(content=body, context="ctx")
        assert self._dynamic_bytes(entity) <= milvus_store_module.MAX_DYNAMIC_FIELD_BYTES
        assert entity["context"] == "ctx"

    def test_context_is_shortened_once_content_is_spent(self) -> None:
        entity = self._entity(content="c" * 10, context="x" * 70_000)
        assert self._dynamic_bytes(entity) <= milvus_store_module.MAX_DYNAMIC_FIELD_BYTES
        assert entity["context"].startswith("x")

    def test_oversized_text_is_truncated_on_a_character_boundary(self) -> None:
        text = "é" * 40_000  # 80 000 bytes
        entity = self._entity(text=text)
        assert len(entity["text"].encode("utf-8")) <= milvus_store_module.MAX_LENGTH
        assert set(entity["text"]) == {"é"}

    def test_rows_within_limits_are_untouched(self) -> None:
        entity = self._entity(content="C" * 30_000, context="ctx")
        assert entity["content"] == "C" * 30_000


# ---------------------------------------------------------------------------
# Surface-level ABC-vs-bound-collection enforcement
# ---------------------------------------------------------------------------


class TestRawEntitySizing:
    @staticmethod
    def _dynamic_payload(entity: dict[str, Any]) -> dict[str, Any]:
        static = {"_id", "text", "partition", "file_id", "sparse", *milvus_store_module.INDEXED_TIME_FIELDS}
        return {
            key: value
            for key, value in entity.items()
            if key not in static and not milvus_store_module.is_vector_field_key(key)
        }

    @pytest.mark.parametrize(
        ("method_name", "client_method", "count_key"),
        [
            ("insert_entities", "insert", "insert_count"),
            ("upsert_entities", "upsert", "upsert_count"),
        ],
    )
    async def test_raw_entity_writes_fit_oversized_dynamic_metadata(
        self,
        store: MilvusVectorStore,
        method_name: str,
        client_method: str,
        count_key: str,
    ) -> None:
        store._config = store._config.model_copy(update={"json_max_length": 256, "json_safety_margin_bytes": 16})
        entity = {
            "text": "chunk text",
            "partition": "tenant-a",
            "file_id": "file-1",
            "created_at": datetime(2026, 1, 1, tzinfo=UTC),
            "sparse": dict.fromkeys(range(100), 0.1),
            "vector_bge_m3": [0.1] * 768,
            "vector": [0.2] * 32,
            "filename": "source.pdf",
            "content": "x" * 600,
            "details": {"caption": "y" * 40},
        }
        if method_name == "upsert_entities":
            entity["_id"] = 7
        original = deepcopy(entity)
        client = AsyncMock(return_value={count_key: 1})
        setattr(store._async_client, client_method, client)

        assert await getattr(store, method_name)([entity]) == 1

        client.assert_awaited_once()
        fitted = client.await_args.kwargs["data"][0]
        assert len(convert_to_json(self._dynamic_payload(fitted))) == 240
        if "_id" in original:
            assert fitted["_id"] == 7
        assert fitted["text"] == "chunk text"
        assert fitted["partition"] == "tenant-a"
        assert fitted["file_id"] == "file-1"
        assert fitted["created_at"] == datetime(2026, 1, 1, tzinfo=UTC)
        assert fitted["sparse"] == original["sparse"]
        assert fitted["vector_bge_m3"] == original["vector_bge_m3"]
        assert fitted["vector"] == original["vector"]
        assert fitted["filename"] == "source.pdf"
        assert 0 < len(fitted["content"]) < len(original["content"])
        assert entity == original

    @pytest.mark.parametrize(
        ("method_name", "client_method", "count_key"),
        [
            ("insert_entities", "insert", "insert_count"),
            ("upsert_entities", "upsert", "upsert_count"),
        ],
    )
    async def test_raw_entity_writes_preserve_catalog_metadata_keys(
        self,
        store: MilvusVectorStore,
        method_name: str,
        client_method: str,
        count_key: str,
    ) -> None:
        store._config = store._config.model_copy(update={"json_max_length": 256, "json_safety_margin_bytes": 16})
        entity = {
            "text": "chunk text",
            "partition": "tenant-a",
            "file_id": "file-1",
            "vector_bge_m3": [0.1, 0.2],
            "title": "catalog title " + "t" * 40,
            "content": "x" * 500,
        }
        if method_name == "upsert_entities":
            entity["_id"] = 7
        client = AsyncMock(return_value={count_key: 1})
        setattr(store._async_client, client_method, client)

        assert await getattr(store, method_name)([entity], protected_metadata={"title": entity["title"]}) == 1

        fitted = client.await_args.kwargs["data"][0]
        assert fitted["title"] == entity["title"]
        assert 0 < len(fitted["content"]) < len(entity["content"])
        assert len(convert_to_json(self._dynamic_payload(fitted))) <= 240

    async def test_raw_entity_writes_reject_oversized_catalog_metadata(self, store: MilvusVectorStore) -> None:
        store._config = store._config.model_copy(update={"json_max_length": 256, "json_safety_margin_bytes": 16})
        entity = {
            "text": "chunk text",
            "partition": "tenant-a",
            "file_id": "file-1",
            "vector_bge_m3": [0.1, 0.2],
            "title": "t" * 300,
            "content": "",
            "context": "",
        }
        store._async_client.upsert = AsyncMock(return_value={"upsert_count": 1})

        with pytest.raises(VDBInsertError, match="(?i)dynamic metadata"):
            await store.upsert_entities([entity], protected_metadata={"title": entity["title"]})

        store._async_client.upsert.assert_not_awaited()

    async def test_raw_entity_writes_reject_oversized_protected_text(self, store: MilvusVectorStore) -> None:
        entity = {
            "text": "t" * (milvus_store_module.MAX_LENGTH + 1),
            "partition": "tenant-a",
            "file_id": "file-1",
            "vector_bge_m3": [0.1, 0.2],
        }
        store._async_client.upsert = AsyncMock(return_value={"upsert_count": 1})

        with pytest.raises(VDBInsertError, match="(?i)protected metadata field 'text'"):
            await store.upsert_entities([entity], protected_metadata={"text": entity["text"]})

        store._async_client.upsert.assert_not_awaited()

    def test_fitting_rows_skip_metadata_matching_when_no_truncation_is_needed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        entity = {
            "text": "chunk text",
            "partition": "tenant-a",
            "file_id": "file-1",
            "vector_bge_m3": [0.1, 0.2],
            "title": "catalog title",
        }

        def fail_if_matched(*_args):
            pytest.fail("metadata matching is unnecessary for rows within the JSON limit")

        monkeypatch.setattr(milvus_store_module, "_matching_metadata_keys", fail_if_matched)
        milvus_store_module._fit_milvus_row_limits(
            entity,
            static_fields={"text", "partition", "file_id", "vector_bge_m3"},
            protected_metadata={"title": "catalog title"},
        )

        assert entity["title"] == "catalog title"

    async def test_raw_entity_writes_shrink_chunk_content_when_catalog_value_differs(
        self, store: MilvusVectorStore
    ) -> None:
        entity = {
            "text": "chunk text",
            "partition": "tenant-a",
            "file_id": "file-1",
            "vector_bge_m3": [0.1, 0.2],
            "content": "x" * 6_000,
            "summary": "s" * 60_000,
        }
        store._async_client.upsert = AsyncMock(return_value={"upsert_count": 1})

        assert (
            await store.upsert_entities(
                [entity],
                protected_metadata={"content": "report", "summary": entity["summary"]},
            )
            == 1
        )

        fitted = store._async_client.upsert.await_args.kwargs["data"][0]
        assert fitted["summary"] == entity["summary"]
        assert 0 < len(fitted["content"]) < len(entity["content"])
        assert len(convert_to_json(self._dynamic_payload(fitted))) <= (
            store._config.json_max_length - store._config.json_safety_margin_bytes
        )

    async def test_raw_entity_writes_preserve_catalog_metadata_when_nested_key_order_differs(
        self, store: MilvusVectorStore
    ) -> None:
        store._config = store._config.model_copy(update={"json_max_length": 256, "json_safety_margin_bytes": 16})
        catalog_details = {"first": "x" * 300, "second": 1}
        entity = {
            "text": "chunk text",
            "partition": "tenant-a",
            "file_id": "file-1",
            "vector_bge_m3": [0.1, 0.2],
            "details": {"second": 1, "first": "x" * 300},
        }
        store._async_client.upsert = AsyncMock(return_value={"upsert_count": 1})

        with pytest.raises(VDBInsertError, match="(?i)dynamic metadata"):
            await store.upsert_entities([entity], protected_metadata={"details": catalog_details})

        store._async_client.upsert.assert_not_awaited()

    async def test_upload_rejects_oversized_catalog_metadata_before_milvus_write(
        self, store: MilvusVectorStore
    ) -> None:
        description = "d" * 70_000
        chunk = Chunk(
            document_id="file-1",
            partition="tenant-a",
            text="chunk text",
            embedding=[0.1, 0.2],
            metadata={"description": description},
        )
        store._async_client.insert = AsyncMock(return_value={"insert_count": 1})

        with pytest.raises(VDBInsertError, match="(?i)dynamic metadata"):
            await store.upsert(
                [chunk],
                vector_field="vector_bge_m3",
                protected_metadata={"description": description},
            )

        store._async_client.insert.assert_not_awaited()

    @pytest.mark.parametrize(
        ("method_name", "client_method"),
        [("insert_entities", "insert"), ("upsert_entities", "upsert")],
    )
    async def test_raw_entity_writes_reject_unfit_protected_metadata(
        self,
        store: MilvusVectorStore,
        method_name: str,
        client_method: str,
    ) -> None:
        store._config = store._config.model_copy(update={"json_max_length": 256, "json_safety_margin_bytes": 16})
        entity = {
            "text": "chunk text",
            "partition": "tenant-a",
            "file_id": "file-1",
            "vector_bge_m3": [0.1, 0.2],
            "filename": "f" * 270,
            "content": "",
            "context": "",
        }
        original = deepcopy(entity)
        client = AsyncMock(return_value={"insert_count": 1, "upsert_count": 1})
        setattr(store._async_client, client_method, client)

        with pytest.raises(VDBInsertError, match="(?i)dynamic metadata"):
            await getattr(store, method_name)([entity])

        client.assert_not_awaited()
        assert entity == original

    async def test_copy_fitting_preserves_task_id_used_for_cleanup(self, store: MilvusVectorStore) -> None:
        store._config = store._config.model_copy(update={"json_max_length": 100, "json_safety_margin_bytes": 16})
        task_id = "task-" + "a" * 32
        entity = {
            "text": "chunk text",
            "partition": "tenant-a",
            "file_id": "file-1",
            "vector_bge_m3": [0.1, 0.2],
            "_openrag_indexing_task_id": task_id,
            "caption": "y" * 20,
        }
        store._async_client.insert = AsyncMock(return_value={"insert_count": 1})

        assert await store.insert_entities([entity]) == 1

        inserted = store._async_client.insert.await_args.kwargs["data"][0]
        assert inserted["_openrag_indexing_task_id"] == task_id
        assert 0 < len(inserted["caption"]) < 20
        assert len(convert_to_json(self._dynamic_payload(inserted))) <= 84


def _answer(code: int, *, deleted: int = 0) -> Any:
    """What pymilvus's async delete handler returns: Milvus's raw answer, its status unchecked."""
    from pymilvus.client.abstract import MutationResult
    from pymilvus.grpc_gen import common_pb2, milvus_pb2

    return MutationResult(
        milvus_pb2.MutationResult(status=common_pb2.Status(code=code, reason="refused"), delete_cnt=deleted)
    )


def _delete_connection(store: MilvusVectorStore, *answers: Any) -> Any:
    """The async client's connection, answering each delete with the next of ``answers`` (raised if an error)."""
    connection = MagicMock()
    connection.delete = AsyncMock(side_effect=list(answers) if len(answers) > 1 else (answers[0] if answers else None))
    store._async_client._get_connection = AsyncMock(return_value=connection)
    return connection


class TestCollectionArgDiscipline:
    @pytest.mark.asyncio
    async def test_upsert_rejects_foreign_collection(self, store: MilvusVectorStore) -> None:
        with pytest.raises(ValueError, match="test_collection"):
            await store.upsert([_make_chunk()], collection="some-other-name")

    @pytest.mark.asyncio
    async def test_search_rejects_foreign_collection(self, store: MilvusVectorStore) -> None:
        with pytest.raises(ValueError):
            await store.search([0.1, 0.2], collection="some-other-name")

    @pytest.mark.asyncio
    async def test_delete_rejects_foreign_collection(self, store: MilvusVectorStore) -> None:
        with pytest.raises(ValueError):
            await store.delete(["1"], collection="some-other-name")

    @pytest.mark.asyncio
    async def test_drop_rejects_foreign_collection(self, store: MilvusVectorStore) -> None:
        with pytest.raises(ValueError):
            await store.drop_collection("some-other-name")

    @pytest.mark.asyncio
    async def test_collection_exists_returns_false_for_foreign(self, store: MilvusVectorStore) -> None:
        # Falsifies rather than raising — `collection_exists` is asked
        # questions about names it does not own and answers "no, not here".
        assert await store.collection_exists("some-other-name") is False

    @pytest.mark.asyncio
    async def test_upsert_empty_list_is_noop(self, store: MilvusVectorStore) -> None:
        # No client calls should happen, and the return must be 0.
        result = await store.upsert([])
        assert result == 0
        store._async_client.insert.assert_not_called()  # type: ignore[attr-defined]

    @pytest.mark.asyncio
    async def test_delete_empty_list_is_noop(self, store: MilvusVectorStore) -> None:
        result = await store.delete([])
        assert result == 0
        store._async_client._get_connection.assert_not_called()  # type: ignore[attr-defined]

    @pytest.mark.asyncio
    async def test_delete_by_filter_empty_filter_raises(self, store: MilvusVectorStore) -> None:
        # Guards against an accidental wildcard wiping the whole collection.
        with pytest.raises(ValueError, match="drop_collection"):
            await store.delete_by_filter({})

    @pytest.mark.asyncio
    async def test_delete_by_filter_partition_wildcard_raises(self, store: MilvusVectorStore) -> None:
        # 'all' produces an empty expression — same guard must fire.
        with pytest.raises(ValueError, match="drop_collection"):
            await store.delete_by_filter({"partition": "all"})

    @pytest.mark.asyncio
    @pytest.mark.parametrize("tautology", ["1==1", "1 == 1", "true", "TRUE", " True "])
    async def test_delete_by_filter_tautological_expr_raises(self, store: MilvusVectorStore, tautology: str) -> None:
        # Raw `expr` tautologies bypass the dict-form guards but would still
        # delete every row — the safety contract must reject them too.
        with pytest.raises(ValueError, match="drop_collection"):
            await store.delete_by_filter({"expr": tautology})


# ---------------------------------------------------------------------------
# Writes in batches
# ---------------------------------------------------------------------------


def _wide_chunk(index: int, *, dimension: int = 256) -> Chunk:
    """A spreadsheet-like chunk: long text and content, table metadata, a vector."""
    columns = [f"Column {i} with a readable name" for i in range(12)]
    return Chunk(
        id=f"c{index}",
        document_id="open-data.xlsx",
        partition="p1",
        chunk_type=ChunkType.TABLE,
        text=f"row {index} " + "valeur « é » " * 120,
        content="cell | " * 200,
        embedding=[0.25] * dimension,
        metadata={"table_columns": columns, "csv_columns": columns, "cell_range": f"A{index}:L{index}"},
    )


def _count_rows() -> AsyncMock:
    async def write(*, collection_name: str, data: list[dict[str, Any]], **kwargs: Any) -> dict[str, int]:
        return {"insert_count": len(data), "upsert_count": len(data)}

    return AsyncMock(side_effect=write)


class _Guard:
    """A write guard that records each admission and how its request ended."""

    def __init__(self, *, refuse_after: int | None = None) -> None:
        self.events: list[str] = []
        self._refuse_after = refuse_after
        self._admitted = 0

    @asynccontextmanager
    async def __call__(self, timeout: float) -> AsyncIterator[VectorWrite]:
        if self._admitted == self._refuse_after:
            raise FileFenceLostError("f", "p")
        self._admitted += 1
        self.events.append(f"admit {timeout}")
        write = VectorWrite()
        try:
            yield write
        finally:
            self.events.append("settled" if write.settled else "unanswered")


class TestWriteBatches:
    """Milvus refuses a request over its proxy's ``serverMaxRecvSize``; a file's rows are not bounded."""

    def _limit(self, store: MilvusVectorStore, **limits: int) -> None:
        store._config = store._config.model_copy(update=limits)

    async def test_upsert_splits_a_large_file_into_requests_under_the_budget(self, store: MilvusVectorStore) -> None:
        budget = 40_000
        self._limit(store, insert_batch_max_bytes=budget)
        store._async_client.insert = _count_rows()
        chunks = [_wide_chunk(i) for i in range(30)]

        assert await store.upsert(chunks, vector_field=FIELD) == 30

        batches = [call.kwargs["data"] for call in store._async_client.insert.await_args_list]
        assert len(batches) > 1
        for batch in batches:
            assert sum(_estimated_row_bytes(row) for row in batch) <= budget
        rows = [row for batch in batches for row in batch]
        assert [row["text"] for row in rows] == [chunk.text for chunk in chunks]
        # Neighbour links are drawn over the whole file, across the batches.
        for previous, row in zip(rows, rows[1:], strict=False):
            assert previous["next_section_id"] == row["section_id"]
            assert row["prev_section_id"] == previous["section_id"]

    async def test_a_batch_also_ends_at_the_row_cap(self, store: MilvusVectorStore) -> None:
        self._limit(store, insert_batch_max_rows=3)
        store._async_client.insert = _count_rows()

        assert await store.upsert([_make_chunk(text=f"t{i}") for i in range(7)], vector_field=FIELD) == 7

        sizes = [len(call.kwargs["data"]) for call in store._async_client.insert.await_args_list]
        assert sizes == [3, 3, 1]

    async def test_a_row_over_the_budget_is_sent_on_its_own(self, store: MilvusVectorStore) -> None:
        self._limit(store, insert_batch_max_bytes=10)
        store._async_client.insert = _count_rows()

        assert await store.upsert([_make_chunk(text=f"t{i}") for i in range(3)], vector_field=FIELD) == 3

        sizes = [len(call.kwargs["data"]) for call in store._async_client.insert.await_args_list]
        assert sizes == [1, 1, 1]

    async def test_a_file_under_the_budget_is_one_request(self, store: MilvusVectorStore) -> None:
        store._async_client.insert = AsyncMock(return_value={"insert_count": 30})

        assert await store.upsert([_wide_chunk(i) for i in range(30)], vector_field=FIELD) == 30

        store._async_client.insert.assert_awaited_once()

    @pytest.mark.parametrize(
        ("error", "raised", "message"),
        [
            (
                MilvusException(message="message larger than max"),
                VDBInsertError,
                r"Milvus insert failed \(batch 2 of 3\)",
            ),
            (RuntimeError("connection reset"), UnexpectedVDBError, r"during Milvus insert \(batch 2 of 3\)"),
        ],
    )
    async def test_a_failed_batch_stops_the_write_and_raises(
        self, store: MilvusVectorStore, error: Exception, raised: type[Exception], message: str
    ) -> None:
        self._limit(store, insert_batch_max_rows=2)
        store._async_client.insert = AsyncMock(side_effect=[{"insert_count": 2}, error, {"insert_count": 2}])

        with pytest.raises(raised, match=message):
            await store.upsert([_make_chunk(text=f"t{i}") for i in range(6)], vector_field=FIELD)

        # The third batch is not sent: the caller cleans up a failed file.
        assert store._async_client.insert.await_count == 2

    @pytest.mark.parametrize(
        ("error", "unavailable"),
        [
            # Milvus's memory protection sets the write rate to 0 (#1536).
            (MilvusException(code=8, message="rate limit exceeded[rate=0]"), True),
            # A rate-limit code decides, whatever the message says.
            (MilvusException(code=8, message="Retry timeout: 120s, message=rate limit exceeded[rate=0]"), True),
            # The pre-2.4 field.
            (MilvusException(code=1, message="rate limited", compatible_code=49), True),
            # Milvus's memory or disk protection, or an administrator, denying
            # every write (review of #1574, on Milvus 3.0.5): not the file's fault.
            (
                MilvusException(
                    code=9, message="quota exceeded[reason=memory quota exceeded, please allocate more resources]"
                ),
                True,
            ),
            (MilvusException(code=1, message="force deny writing", compatible_code=48), True),
            # pymilvus 3.0.1 when its retry deadline falls between two tries: a new
            # exception, default code, no cause.
            (MilvusException(message="[insert] Retry timeout: 120.0s"), True),
            (MilvusException(message="[insert] Retry run out of 75 retry times"), True),
            # ... and when the last try failed with an error of its own: that
            # error's code and message follow the deadline message.
            (MilvusException(code=1, message="[insert] Retry timeout: 120.0s, message=server busy"), True),
            (MilvusException(message="message larger than max"), False),
            # A refusal whose text merely contains the words (it can quote the
            # user's input) is not pymilvus's deadline.
            (MilvusException(code=1100, message="invalid field: Retry timeout: 120.0s"), False),
            # Starting with "[" is not enough: the "[<func>] " prefix must lead.
            (MilvusException(code=1100, message="[field] invalid: ] Retry timeout: 120.0s"), False),
            # Throttled until the deadline, then refused for its input: pymilvus
            # puts its deadline message on the refusal and keeps its code.
            (
                MilvusException(code=1100, message="[insert] Retry run out of 75 retry times, message=invalid field"),
                False,
            ),
            (MilvusException(code=1100, message="[insert] Retry timeout: 120.0s, message=invalid field"), False),
        ],
    )
    async def test_a_write_refused_or_out_of_time_is_unavailable(
        self, store: MilvusVectorStore, error: MilvusException, unavailable: bool
    ) -> None:
        store._async_client.insert = AsyncMock(side_effect=error)

        with pytest.raises(VDBInsertError) as exc_info:
            await store.upsert([_make_chunk(text="t")], vector_field=FIELD)

        # A VDBUnavailableError (503) is still a VDBInsertError for its handlers.
        assert isinstance(exc_info.value, VDBUnavailableError) is unavailable
        assert exc_info.value.status_code == (503 if unavailable else 422)

    async def test_a_write_whose_raw_grpc_call_times_out_is_unavailable(self, store: MilvusVectorStore) -> None:
        # pymilvus re-raises a call's own deadline as a raw grpc.RpcError.
        store._async_client.insert = AsyncMock(side_effect=_RpcError(grpc.StatusCode.DEADLINE_EXCEEDED))

        with pytest.raises(VDBUnavailableError):
            await store.upsert([_make_chunk(text="t")], vector_field=FIELD)

        store._async_client.insert = AsyncMock(side_effect=_RpcError(grpc.StatusCode.INVALID_ARGUMENT))
        with pytest.raises(VDBInsertError) as raised:
            await store.upsert([_make_chunk(text="t")], vector_field=FIELD)
        assert not isinstance(raised.value, VDBUnavailableError)

    @pytest.mark.parametrize(
        ("error", "unavailable"),
        [
            (MilvusException(message="[delete] Retry timeout: 120.0s"), True),
            (MilvusException(code=8, message="rate limit exceeded[rate=0]"), True),
            (
                MilvusException(
                    code=9, message="quota exceeded[reason=memory quota exceeded, please allocate more resources]"
                ),
                True,
            ),
            (MilvusException(code=1100, message="invalid filter"), False),
            (_RpcError(grpc.StatusCode.UNAVAILABLE), True),
            (_RpcError(grpc.StatusCode.PERMISSION_DENIED), False),
        ],
    )
    async def test_a_delete_refused_or_out_of_time_is_unavailable(
        self, store: MilvusVectorStore, error: Exception, unavailable: bool
    ) -> None:
        connection = _delete_connection(store, error)

        with pytest.raises(VDBDeleteError) as by_filter:
            await store.delete_by_filter({"partition": "p", "file_id": "f"})
        with pytest.raises(VDBDeleteError) as by_ids:
            await store.delete(["1"])

        for raised in (by_filter.value, by_ids.value):
            assert isinstance(raised, VDBDeleteUnavailableError) is unavailable
            assert classify_failure(raised).error_code == ("dependency_unavailable" if unavailable else "unexpected")
        # Every delete is bounded by the store's timeout, as every write is.
        assert [call.kwargs["timeout"] for call in connection.delete.await_args_list] == [store._timeout] * 2
        store._async_client.delete.assert_not_called()

    async def test_a_delete_sends_its_target_and_returns_the_count(self, store: MilvusVectorStore) -> None:
        connection = _delete_connection(store, _answer(0, deleted=3), _answer(0, deleted=3))

        assert await store.delete(["1", "x", "2"]) == 3
        assert await store.delete_by_filter({"partition": "p", "file_id": "f"}) == 3

        by_ids, by_filter = connection.delete.await_args_list
        assert by_ids.args == ("test_collection", "_id in [1, 2]")
        assert by_filter.args[0] == "test_collection" and "file_id" in by_filter.args[1]

    @pytest.mark.parametrize(
        ("code", "unavailable"), [(9, True), (8, True), (1100, False)], ids=["force-deny", "rate-limit", "input"]
    )
    async def test_a_delete_milvus_answers_with_a_refusal_raises(
        self, store: MilvusVectorStore, code: int, unavailable: bool
    ) -> None:
        """pymilvus's async delete returns a refused status as a success (review of #1574): the store reads it."""
        _delete_connection(store, _answer(code), _answer(code))

        for delete in (store.delete(["1"]), store.delete_by_filter({"partition": "p", "file_id": "f"})):
            with pytest.raises(VDBDeleteError) as raised:
                await delete
            assert isinstance(raised.value, VDBDeleteUnavailableError) is unavailable

    async def test_a_delete_whose_answer_has_no_status_is_not_a_success(self, store: MilvusVectorStore) -> None:
        """If pymilvus stops returning Milvus's raw answer, a delete fails rather than pass for one that went through."""
        _delete_connection(store).delete.return_value = object()

        with pytest.raises(UnexpectedVDBError, match="no status"):
            await store.delete(["1"])

    async def test_a_cancel_stops_a_delete_in_flight(self, store: MilvusVectorStore) -> None:
        """Independent review of #1574: a delete in a thread outlived its caller's timeout and the worker's
        shutdown. On the async connection, the caller's timeout cancels the call itself."""
        started, cancelled = asyncio.Event(), asyncio.Event()

        async def hangs(*args: Any, **kwargs: Any) -> Any:
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise

        _delete_connection(store).delete.side_effect = hangs

        with pytest.raises(TimeoutError):
            await asyncio.wait_for(store.delete(["1"]), timeout=0.05)
        assert started.is_set() and cancelled.is_set()

    async def test_a_cancel_lets_the_batch_in_flight_finish(self, store: MilvusVectorStore) -> None:
        # Milvus can apply a request its caller gave up on, after the caller's
        # cleanup deleted the file's rows: the cancel waits for it.
        self._limit(store, insert_batch_max_rows=2)
        in_flight, release = asyncio.Event(), asyncio.Event()
        finished: list[int] = []

        async def insert(**kwargs: Any) -> dict[str, int]:
            if len(finished) == 1:
                in_flight.set()
                await release.wait()
            finished.append(len(kwargs["data"]))
            return {"insert_count": len(kwargs["data"])}

        store._async_client.insert = insert
        write = asyncio.create_task(store.upsert([_make_chunk(text=f"t{i}") for i in range(6)], vector_field=FIELD))
        try:
            # Fails instead of hanging if batch 2 never starts.
            await asyncio.wait_for(in_flight.wait(), timeout=5)
            for _ in range(2):  # a second cancel does not cut the wait short
                write.cancel()
                await asyncio.sleep(0)
            assert not write.done()
        finally:
            release.set()

        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(write, timeout=5)
        # Batch 2 finished, and batch 3 was not sent.
        assert finished == [2, 2]

    async def test_every_batch_carries_the_configured_deadline(
        self, store: MilvusVectorStore, vdb_config: VectorDBConfig
    ) -> None:
        # PyMilvus applies the client's timeout only when connecting: a write
        # Milvus never answers would otherwise keep a cancel waiting for ever.
        self._limit(store, insert_batch_max_rows=2)
        store._async_client.insert = _count_rows()
        store._async_client.upsert = _count_rows()
        _section_ids(store, [])
        entities = [{"_id": i, "text": f"t{i}", "file_id": "f", "partition": "p", FIELD: [0.1] * 8} for i in range(3)]

        await store.upsert([_make_chunk(text=f"t{i}") for i in range(3)], vector_field=FIELD)
        await store.insert_entities(entities)
        await store.upsert_entities(entities)
        await store.write_vectors("vector_bge_m3", {str(i): [0.1, 0.2] for i in range(3)})

        calls = store._async_client.insert.await_args_list + store._async_client.upsert.await_args_list
        assert len(calls) == 8
        assert {call.kwargs["timeout"] for call in calls} == {vdb_config.timeout}

    async def test_the_guard_is_entered_around_each_request_with_its_deadline(
        self, store: MilvusVectorStore, vdb_config: VectorDBConfig
    ) -> None:
        self._limit(store, insert_batch_max_rows=2)
        guard = _Guard()

        async def insert(*, data: list[dict[str, Any]], **_: Any) -> dict[str, int]:
            guard.events.append(f"insert {len(data)}")
            return {"insert_count": len(data)}

        store._async_client.insert = AsyncMock(side_effect=insert)

        chunks = [_make_chunk(text=f"t{i}") for i in range(3)]
        assert await store.upsert(chunks, vector_field=FIELD, write_guard=guard) == 3

        deadline = vdb_config.timeout
        assert guard.events == [
            f"admit {deadline}",
            "insert 2",
            "settled",
            f"admit {deadline}",
            "insert 1",
            "settled",
        ]

    async def test_a_refused_admission_stops_the_write_and_keeps_its_own_error(self, store: MilvusVectorStore) -> None:
        """An attempt reclaimed between two batches sends nothing more; the refusal isn't Milvus's failure."""
        self._limit(store, insert_batch_max_rows=2)
        store._async_client.insert = _count_rows()
        guard = _Guard(refuse_after=1)

        with pytest.raises(FileFenceLostError):
            await store.upsert([_make_chunk(text=f"t{i}") for i in range(6)], vector_field=FIELD, write_guard=guard)

        store._async_client.insert.assert_awaited_once()

    @pytest.mark.parametrize(
        ("error", "settled"),
        [
            # Refused before Milvus writes anything.
            (MilvusException(code=8, message="rate limit exceeded[rate=0]"), True),
            (MilvusException(code=9, message="quota exceeded[reason=memory quota exceeded]"), True),
            # No answer, or one that doesn't say whether the rows were logged.
            (MilvusException(message="[insert_rows] Retry timeout: 120s"), False),
            (MilvusException(code=1, message="context deadline exceeded"), False),
            (_RpcError(grpc.StatusCode.DEADLINE_EXCEEDED), False),
            (_RpcError(grpc.StatusCode.UNAVAILABLE), False),
            (RuntimeError("connection reset"), False),
        ],
    )
    async def test_a_failed_request_may_still_land_unless_milvus_refused_it(
        self, store: MilvusVectorStore, error: Exception, settled: bool
    ) -> None:
        store._async_client.insert = AsyncMock(side_effect=error)
        guard = _Guard()

        with pytest.raises(VDBError):
            await store.upsert([_make_chunk()], vector_field=FIELD, write_guard=guard)

        assert guard.events[-1] == ("settled" if settled else "unanswered")

    async def test_a_cancelled_write_is_settled_once_its_request_finished(self, store: MilvusVectorStore) -> None:
        started, release = asyncio.Event(), asyncio.Event()

        async def insert(**_: Any) -> dict[str, int]:
            started.set()
            await release.wait()
            return {"insert_count": 1}

        store._async_client.insert = AsyncMock(side_effect=insert)
        guard = _Guard()
        write = asyncio.create_task(store.upsert([_make_chunk()], vector_field=FIELD, write_guard=guard))
        await asyncio.wait_for(started.wait(), 5)
        write.cancel()
        await asyncio.sleep(0)
        assert len(guard.events) == 1  # still in flight
        release.set()

        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(write, 5)
        assert guard.events[-1] == "settled"

    async def test_a_cancelled_request_ends_the_wait(self) -> None:
        # At shutdown the event loop cancels the request itself; the wait must not outlive it.
        request = asyncio.ensure_future(asyncio.sleep(3600))
        caller = asyncio.create_task(_finish_write(request))
        await asyncio.sleep(0)
        caller.cancel()
        await asyncio.sleep(0)
        request.cancel()

        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(caller, timeout=1)

    @pytest.mark.parametrize(
        ("method_name", "client_method"),
        [("insert_entities", "insert"), ("upsert_entities", "upsert")],
    )
    async def test_raw_entity_writes_are_batched(
        self, store: MilvusVectorStore, method_name: str, client_method: str
    ) -> None:
        # A copy or a metadata change sends every row of the file, like its indexing did.
        self._limit(store, insert_batch_max_rows=4)
        client = _count_rows()
        setattr(store._async_client, client_method, client)
        entities = [{"_id": i, "text": f"t{i}", "file_id": "f", "partition": "p", FIELD: [0.1] * 8} for i in range(10)]

        assert await getattr(store, method_name)(entities) == 10

        assert [len(call.kwargs["data"]) for call in client.await_args_list] == [4, 4, 2]

    async def test_vectors_written_to_a_new_field_are_batched(self, store: MilvusVectorStore) -> None:
        self._limit(store, insert_batch_max_rows=2)
        _section_ids(store, [])
        store._async_client.upsert = _count_rows()

        assert await store.write_vectors("vector_bge_m3", {str(i): [0.1, 0.2] for i in range(5)}) == 5

        calls = store._async_client.upsert.await_args_list
        assert [len(call.kwargs["data"]) for call in calls] == [2, 2, 1]
        assert all(call.kwargs["partial_update"] is True for call in calls)

    @pytest.mark.parametrize(
        ("error", "unavailable"),
        [(_RpcError(grpc.StatusCode.UNAVAILABLE), True), (_RpcError(grpc.StatusCode.INVALID_ARGUMENT), False)],
    )
    async def test_a_new_fields_row_read_milvus_cannot_answer_is_classified_like_a_write(
        self, store: MilvusVectorStore, error: Exception, unavailable: bool
    ) -> None:
        """The adapter audit (#1574): the rows a new vector field's write reads first, as its writes are."""
        store._iter_query = MagicMock(side_effect=error)

        with pytest.raises(VDBInsertError) as raised:
            await store.write_vectors("vector_bge_m3", {"1": [0.1, 0.2]})

        assert isinstance(raised.value, VDBUnavailableError) is unavailable
        assert raised.value.__cause__ is error

    async def test_metadata_under_a_vector_name_is_counted_as_json(self, store: MilvusVectorStore) -> None:
        # Rows indexed before 2.3.0 can carry metadata keys named like a vector
        # field; a copy or a metadata change writes them back.
        store._async_client.upsert = _count_rows()
        metadata = {"_id": 1, "text": "t", "vector_rank": 5, "vector_tags": ["finance", "2024"], "vector_note": None}
        row = {**metadata, FIELD: [0.1] * 8}

        assert _estimated_row_bytes(row) == 4 * 8 + len(convert_to_json(metadata))
        assert await store.upsert_entities([row]) == 1

    def test_the_estimate_is_not_below_the_request_milvus_receives(self) -> None:
        schema = MilvusClient.create_schema(enable_dynamic_field=True)
        schema.add_field(field_name="_id", datatype=DataType.INT64, is_primary=True, auto_id=True)
        schema.add_field(field_name="text", datatype=DataType.VARCHAR, max_length=65_535)
        schema.add_field(field_name="partition", datatype=DataType.VARCHAR, max_length=65_535, is_partition_key=True)
        schema.add_field(field_name="file_id", datatype=DataType.VARCHAR, max_length=65_535)
        schema.add_field(field_name=FIELD, datatype=DataType.FLOAT_VECTOR, dim=1024, nullable=True)
        schema.add_field(field_name="created_at", datatype=DataType.TIMESTAMPTZ, nullable=True)
        orders = MilvusVectorStore._gen_chunk_order_metadata(50)
        rows = [
            MilvusVectorStore._chunk_to_entity(
                _wide_chunk(i, dimension=1024), indexed_at="2026-11-24T00:00:00+00:00", order=order, vector_field=FIELD
            )
            for i, order in enumerate(orders)
        ]

        request = Prepare.row_insert_param("c", rows, "", schema.to_dict()["fields"], enable_dynamic=True)

        estimate = sum(_estimated_row_bytes(row) for row in rows)
        assert request.ByteSize() <= estimate < 1.2 * request.ByteSize()


_FIT = "_fit_milvus_row_limits"
_SIZE = "_estimated_row_bytes"


def _raw_rows(n: int) -> list[dict[str, Any]]:
    return [{"_id": i, "text": f"t{i}", "file_id": "f", "partition": "p", FIELD: [0.1] * 8} for i in range(n)]


async def _write(store: MilvusVectorStore, method: str, n: int) -> int:
    if method == "upsert":
        return await store.upsert([_make_chunk(text=f"t{i}") for i in range(n)], vector_field=FIELD)
    if method == "write_vectors":
        _section_ids(store, [])
        return await store.write_vectors("vector_bge_m3", {str(i): [0.1, 0.2] for i in range(n)})
    return await getattr(store, method)(_raw_rows(n))


async def _release_once_entered(entered: threading.Event, sibling_ran: threading.Event) -> None:
    """A sibling coroutine that releases a held step only once it is under way,
    so its release proves the event loop ran while the step was held."""
    while not entered.is_set():
        await asyncio.sleep(0.001)
    sibling_ran.set()


async def _wait_until(condition: Callable[[], bool], message: str, timeout: float = 5.0) -> None:
    """Poll *condition* on the event loop; fail with *message* instead of hanging."""
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, message
        await asyncio.sleep(0.001)


class TestPreparationLeavesTheEventLoopFree:
    """Fitting and sizing a large spreadsheet's rows held the worker's event
    loop for minutes; every worker lease on the actor lapsed meanwhile (#1489)."""

    @pytest.fixture(autouse=True)
    def _clients(self, store: MilvusVectorStore) -> None:
        store._async_client.insert = _count_rows()
        store._async_client.upsert = _count_rows()

    @pytest.mark.parametrize(
        ("method", "step"),
        [
            ("upsert", _FIT),
            ("upsert", _SIZE),
            ("insert_entities", _FIT),
            ("insert_entities", _SIZE),
            ("upsert_entities", _FIT),
            ("upsert_entities", _SIZE),
            ("write_vectors", _SIZE),
        ],
    )
    async def test_a_sibling_coroutine_runs_while_rows_are_prepared(
        self, store: MilvusVectorStore, monkeypatch: pytest.MonkeyPatch, method: str, step: str
    ) -> None:
        loop_thread = threading.get_ident()
        entered, sibling_ran = threading.Event(), threading.Event()
        threads: list[int] = []
        real = getattr(milvus_store_module, step)

        def held_until_the_sibling_runs(*args: Any, **kwargs: Any) -> Any:
            threads.append(threading.get_ident())
            thread_names.append(threading.current_thread().name)
            entered.set()
            # On the loop's thread the sibling can never run: fail instead of hanging.
            assert sibling_ran.wait(timeout=2), f"{step} blocked the event loop"
            return real(*args, **kwargs)

        thread_names: list[str] = []
        monkeypatch.setattr(milvus_store_module, step, held_until_the_sibling_runs)

        sibling = asyncio.create_task(_release_once_entered(entered, sibling_ran))
        assert await _write(store, method, 3) == 3
        await asyncio.wait_for(sibling, timeout=2)

        assert threads
        assert loop_thread not in threads
        # Its own threads, not the event loop's default executor.
        assert all(name.startswith("milvus-prepare") for name in thread_names), thread_names

    async def _hold_every_preparation_thread(
        self, store: MilvusVectorStore, monkeypatch: pytest.MonkeyPatch
    ) -> tuple[list[asyncio.Task[int]], list[str], threading.Event, list[int]]:
        """Start one single-row write per preparation thread and hold each in its fit."""
        entered: list[str] = []
        lock, release = threading.Lock(), threading.Event()
        submitted = [0]
        real_fit = milvus_store_module._fit_milvus_row_limits
        real_prepare = milvus_store_module._prepare_off_loop

        def held(entity: dict[str, Any], **kwargs: Any) -> None:
            with lock:
                entered.append(threading.current_thread().name)
            release.wait(timeout=5)
            real_fit(entity, **kwargs)

        async def counted(prepare: Any) -> Any:
            # Counted in the same step that hands the work to the pool.
            submitted[0] += 1
            return await real_prepare(prepare)

        monkeypatch.setattr(milvus_store_module, _FIT, held)
        monkeypatch.setattr(milvus_store_module, "_prepare_off_loop", counted)
        holders = [
            asyncio.create_task(_write(store, "upsert", 1)) for _ in range(milvus_store_module._PREPARATION_THREADS)
        ]
        for _ in range(500):
            if len(entered) == len(holders):
                break
            await asyncio.sleep(0.01)
        assert len(entered) == len(holders), "the preparation threads were not all taken"
        return holders, entered, release, submitted

    async def test_preparation_runs_on_a_bounded_pool_of_its_own(
        self, store: MilvusVectorStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        holders, entered, release, submitted = await self._hold_every_preparation_thread(store, monkeypatch)
        try:
            waiting = asyncio.create_task(_write(store, "upsert", 1))
            await _wait_until(lambda: submitted[0] > len(holders), "the extra write never reached the pool")
            # Handed to the pool, it waits there for a thread to free up.
            await asyncio.sleep(0.05)
            assert len(entered) == len(holders)
        finally:
            release.set()

        assert await asyncio.wait_for(asyncio.gather(*holders, waiting), timeout=5) == [1] * (len(holders) + 1)
        assert len(entered) == len(holders) + 1
        assert all(name.startswith("milvus-prepare") for name in entered), entered

    async def test_a_cancel_while_waiting_for_a_thread_drops_the_preparation(
        self, store: MilvusVectorStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        holders, entered, release, submitted = await self._hold_every_preparation_thread(store, monkeypatch)
        try:
            waiting = asyncio.create_task(_write(store, "upsert", 1))
            await _wait_until(lambda: submitted[0] > len(holders), "the extra write never reached the pool")
            waiting.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(waiting, timeout=1)
        finally:
            release.set()

        assert await asyncio.wait_for(asyncio.gather(*holders), timeout=5) == [1] * len(holders)
        # Probes queued after it meet on every thread at once: anything queued
        # before them has finished by then, so the dropped preparation never ran.
        barrier = threading.Barrier(milvus_store_module._PREPARATION_THREADS, timeout=5)
        probes = [
            milvus_store_module._prepare_off_loop(lambda _cancelled: barrier.wait())
            for _ in range(milvus_store_module._PREPARATION_THREADS)
        ]
        await asyncio.wait_for(asyncio.gather(*probes), timeout=10)
        assert len(entered) == len(holders)
        assert store._async_client.insert.await_count == len(holders)

    async def test_a_truncation_warning_keeps_the_callers_log_context(self, store: MilvusVectorStore) -> None:
        # asyncio.to_thread copied the caller's context into the thread; the
        # preparation pool must too, or a warning loses the request id it is bound to.
        from loguru import logger as loguru_logger

        records: list[Any] = []
        sink = loguru_logger.add(lambda message: records.append(message.record), level="WARNING")
        try:
            with loguru_logger.contextualize(request_id="req-1489"):
                chunk = _make_chunk(text="x" * (milvus_store_module.MAX_LENGTH + 1))
                assert await store.upsert([chunk], vector_field=FIELD) == 1
        finally:
            loguru_logger.remove(sink)

        truncated = [r for r in records if r["message"] == "Chunk field over the Milvus limit; truncated."]
        assert len(truncated) == 1
        assert truncated[0]["thread"].name.startswith("milvus-prepare")
        assert truncated[0]["extra"].get("request_id") == "req-1489"

    @pytest.mark.parametrize(
        ("method", "step", "calls_on_the_first_row"),
        [
            ("upsert", _FIT, 1),
            ("upsert", _SIZE, 1),
            ("upsert_entities", _FIT, 1),
            # A raw row's keys are scanned for vector fields before any is fitted:
            # the scan stops after the five keys of the first row too.
            ("insert_entities", "is_vector_field_key", 5),
        ],
    )
    async def test_a_cancel_stops_the_preparation_and_writes_nothing(
        self,
        store: MilvusVectorStore,
        monkeypatch: pytest.MonkeyPatch,
        method: str,
        step: str,
        calls_on_the_first_row: int,
    ) -> None:
        holding, release, prepared = threading.Event(), threading.Event(), threading.Event()
        calls = 0
        real = getattr(milvus_store_module, step)
        real_prepare = milvus_store_module._prepare_off_loop

        def held_on_the_first_row(*args: Any, **kwargs: Any) -> Any:
            nonlocal calls
            calls += 1
            if calls == 1:
                holding.set()
                release.wait(timeout=5)
            return real(*args, **kwargs)

        async def prepare_and_report_the_exit(prepare: Any) -> Any:
            def run(cancelled: threading.Event) -> Any:
                try:
                    return prepare(cancelled)
                finally:
                    prepared.set()

            return await real_prepare(run)

        monkeypatch.setattr(milvus_store_module, step, held_on_the_first_row)
        monkeypatch.setattr(milvus_store_module, "_prepare_off_loop", prepare_and_report_the_exit)
        write = asyncio.create_task(_write(store, method, 6))
        try:
            for _ in range(500):
                if holding.is_set():
                    break
                await asyncio.sleep(0.01)
            assert holding.is_set(), "the preparation never reached its first row"
            write.cancel()
            # The cancel lands at once, while the thread still holds row 0.
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(write, timeout=1)
            assert not prepared.is_set()
        finally:
            release.set()

        # A thread cannot be interrupted: it stops at the next row.
        assert prepared.wait(timeout=5), "the preparation thread did not exit"
        assert calls == calls_on_the_first_row
        store._async_client.insert.assert_not_awaited()
        store._async_client.upsert.assert_not_awaited()

    @pytest.mark.parametrize("method", ["upsert", "insert_entities", "upsert_entities"])
    async def test_a_row_that_cannot_be_written_fails_before_the_first_batch(
        self, store: MilvusVectorStore, monkeypatch: pytest.MonkeyPatch, method: str
    ) -> None:
        store._config = store._config.model_copy(update={"insert_batch_max_rows": 2})
        real = milvus_store_module._fit_milvus_row_limits
        calls = 0

        def refuse_the_fifth_row(entity: dict[str, Any], **kwargs: Any) -> None:
            nonlocal calls
            calls += 1
            if calls == 5:
                raise VDBInsertError("row 5 cannot fit", file_id=entity.get("file_id"))
            real(entity, **kwargs)

        monkeypatch.setattr(milvus_store_module, _FIT, refuse_the_fifth_row)

        # The thread's error reaches the caller as it was raised.
        with pytest.raises(VDBInsertError, match="row 5 cannot fit"):
            await _write(store, method, 6)

        store._async_client.insert.assert_not_awaited()
        store._async_client.upsert.assert_not_awaited()


# ---------------------------------------------------------------------------
# Hybrid dispatch
# ---------------------------------------------------------------------------


class TestHybridDispatch:
    @staticmethod
    def _hit(id_: int, score: float, *, file_id: str = "doc") -> dict[str, Any]:
        return {
            "_id": id_,
            "distance": score,
            "entity": {
                "_id": id_,
                "text": f"chunk-{id_}",
                "file_id": file_id,
                "partition": "allowed",
            },
        }

    @pytest.mark.asyncio
    async def test_hybrid_disabled_store_routes_to_dense(
        self,
        vdb_config: VectorDBConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """``search()`` on a store built with ``hybrid_search=False`` must take
        the dense path — the collection has no ``sparse`` field, so the BM25
        leg must never be reached.
        """
        import services.storage.milvus_store as _store_mod

        monkeypatch.setattr(_store_mod, "MilvusClient", MagicMock())
        monkeypatch.setattr(_store_mod, "AsyncMilvusClient", MagicMock())
        cfg = vdb_config.model_copy(update={"hybrid_search": False})
        store = MilvusVectorStore(cfg)
        _ready_for_search(store)
        store._async_client.search = AsyncMock(return_value=[])
        store._async_client.hybrid_search = AsyncMock(return_value=[])

        result = await store.search([0.1, 0.2], collection="default", vector_field=FIELD)

        assert result == []
        store._async_client.search.assert_awaited_once()
        store._async_client.hybrid_search.assert_not_called()

    @pytest.mark.asyncio
    async def test_hybrid_store_requires_query_text(self, store: MilvusVectorStore) -> None:
        """The ``store`` fixture is hybrid-enabled; its BM25 leg has no input
        when ``query_text`` is omitted, so ``search()`` must refuse rather
        than silently drop the lexical signal.
        """
        with pytest.raises(VDBSearchError, match="query_text"):
            await store.search([0.1, 0.2], collection="default", vector_field=FIELD)

    @pytest.mark.asyncio
    async def test_untraced_hybrid_search_runs_no_diagnostic_legs(self, store: MilvusVectorStore) -> None:
        production = [[self._hit(30, 0.9), self._hit(10, 0.8)]]
        store._async_client.hybrid_search = AsyncMock(return_value=production)  # type: ignore[attr-defined]
        store._async_client.search = AsyncMock()  # type: ignore[attr-defined]

        result = await store.search(
            [0.1, 0.2],
            query_text="query",
            filters={"partition": ["allowed"], "file_id": ["scoped"]},
            similarity_threshold=0.7,
            vector_field=FIELD,
        )

        assert [row["id"] for row in result] == ["30", "10"]
        store._async_client.hybrid_search.assert_awaited_once()  # type: ignore[attr-defined]
        store._async_client.search.assert_not_awaited()  # type: ignore[attr-defined]

    @pytest.mark.asyncio
    async def test_traced_hybrid_search_records_diagnostic_legs_without_replacing_production_order(
        self, store: MilvusVectorStore
    ) -> None:
        production = [[self._hit(30, 0.09), self._hit(10, 0.08)]]
        store._async_client.hybrid_search = AsyncMock(return_value=production)  # type: ignore[attr-defined]
        store._async_client.search = AsyncMock(  # type: ignore[attr-defined]
            side_effect=[
                [[self._hit(10, 0.95, file_id="scoped"), self._hit(20, 0.69, file_id="scoped")]],
                [[self._hit(10, 0.95, file_id="scoped")]],
                [[self._hit(20, 4.2), self._hit(30, 3.1)]],
                [[self._hit(40, 0.97, file_id="outside")]],
            ]
        )
        trace = RetrievalTraceBuilder("req-1", "query")

        result = await store.search(
            [0.1, 0.2],
            query_text="query",
            filters={
                "partition": ["allowed"],
                "file_id": ["scoped"],
                "_trace_file_scope_kind": "workspace",
            },
            top_k=3,
            similarity_threshold=0.7,
            trace=trace,
            vector_field=FIELD,
        )

        assert [row["id"] for row in result] == ["30", "10"]
        finished = trace.finish(configuration_fingerprint="fingerprint")
        stages = {stage["name"]: stage for stage in finished["stages"]}
        assert [
            stages[name]["status"]
            for name in (
                "dense_before_threshold",
                "dense_after_threshold",
                "sparse",
                "hybrid_fused",
            )
        ] == ["complete", "complete", "complete", "complete"]
        assert [candidate["id"] for candidate in stages["dense_before_threshold"]["candidates"]] == ["10", "20", "40"]
        assert [candidate["id"] for candidate in stages["dense_after_threshold"]["candidates"]] == ["10"]
        assert [candidate["id"] for candidate in stages["sparse"]["candidates"]] == ["20", "30"]
        assert [candidate["id"] for candidate in stages["hybrid_fused"]["candidates"]] == ["30", "10"]
        assert stages["dense_before_threshold"]["candidates"][1]["removal_reason"]["code"] == "dense_threshold"
        assert stages["dense_before_threshold"]["candidates"][2]["removal_reason"]["code"] == "workspace_filter"
        assert set(finished["timings"]) >= {"dense_search", "sparse_search"}
        assert store._async_client.search.await_count == 4  # type: ignore[attr-defined]
        diagnostic_calls = store._async_client.search.await_args_list  # type: ignore[attr-defined]
        assert "file_id" in diagnostic_calls[0].kwargs["filter"]
        assert "file_id" in diagnostic_calls[1].kwargs["filter"]
        assert "file_id" in diagnostic_calls[2].kwargs["filter"]
        assert "file_id" not in diagnostic_calls[3].kwargs["filter"]
        assert "radius" not in diagnostic_calls[0].kwargs["search_params"]["params"]
        assert "radius" in diagnostic_calls[3].kwargs["search_params"]["params"]
        for call in diagnostic_calls:
            assert 'partition in ["allowed"]' in call.kwargs["filter"]
            assert "forbidden" not in call.kwargs["filter"]
            assert call.kwargs["output_fields"] == ["file_id", "partition"]

    @pytest.mark.asyncio
    async def test_hybrid_threshold_diagnostic_keeps_scoped_candidates_when_outside_hits_rank_higher(
        self, store: MilvusVectorStore
    ) -> None:
        store._async_client.hybrid_search = AsyncMock(  # type: ignore[attr-defined]
            return_value=[[self._hit(1, 0.09, file_id="scoped")]]
        )
        store._async_client.search = AsyncMock(  # type: ignore[attr-defined]
            side_effect=[
                [[self._hit(20, 0.69, file_id="scoped")]],
                [[]],
                [[]],
                [[self._hit(99, 0.99, file_id="outside")]],
            ]
        )
        trace = RetrievalTraceBuilder(
            "req-1",
            "query",
            diagnostics=RetrievalDiagnosticsContext(candidate_limit=1),
        )

        await store.search(
            [0.1, 0.2],
            query_text="query",
            filters={
                "partition": ["allowed"],
                "file_id": ["scoped"],
                "_trace_file_scope_kind": "workspace",
            },
            top_k=1,
            similarity_threshold=0.7,
            trace=trace,
            vector_field=FIELD,
        )

        stage = next(
            stage
            for stage in trace.finish(configuration_fingerprint="fingerprint")["stages"]
            if stage["name"] == "dense_before_threshold"
        )
        assert stage["candidate_count"] == 2
        assert [candidate["id"] for candidate in stage["candidates"]] == ["20"]
        assert stage["candidates"][0]["removal_reason"]["code"] == "dense_threshold"
        diagnostic_calls = store._async_client.search.await_args_list  # type: ignore[attr-defined]
        assert "file_id" in diagnostic_calls[0].kwargs["filter"]
        assert "radius" not in diagnostic_calls[0].kwargs["search_params"]["params"]
        assert "file_id" not in diagnostic_calls[3].kwargs["filter"]
        assert "radius" in diagnostic_calls[3].kwargs["search_params"]["params"]

    @pytest.mark.asyncio
    async def test_hybrid_removal_reasons_use_uncapped_fused_ids(self, store: MilvusVectorStore) -> None:
        store._async_client.hybrid_search = AsyncMock(  # type: ignore[attr-defined]
            return_value=[[self._hit(10, 0.09), self._hit(20, 0.08)]]
        )
        store._async_client.search = AsyncMock(  # type: ignore[attr-defined]
            side_effect=[
                RuntimeError("diagnostic before search failed"),
                [[self._hit(20, 0.95)]],
                [[]],
            ]
        )
        trace = RetrievalTraceBuilder(
            "req-1",
            "query",
            diagnostics=RetrievalDiagnosticsContext(candidate_limit=1),
        )

        await store.search(
            [0.1, 0.2],
            query_text="query",
            filters={"partition": ["allowed"]},
            top_k=2,
            similarity_threshold=0.7,
            trace=trace,
            vector_field=FIELD,
        )

        stages = {stage["name"]: stage for stage in trace.finish(configuration_fingerprint="fp")["stages"]}
        candidate = stages["dense_after_threshold"]["candidates"][0]
        assert candidate["id"] == "20"
        assert candidate["removal_reason"] is None

    @pytest.mark.asyncio
    async def test_dense_removal_reasons_use_uncapped_production_ids(
        self,
        vdb_config: VectorDBConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import services.storage.milvus_store as _store_mod

        monkeypatch.setattr(_store_mod, "MilvusClient", MagicMock())
        monkeypatch.setattr(_store_mod, "AsyncMilvusClient", MagicMock())
        store = MilvusVectorStore(vdb_config.model_copy(update={"hybrid_search": False}))
        _ready_for_search(store)
        store._async_client.search = AsyncMock(  # type: ignore[attr-defined]
            side_effect=[
                [[self._hit(10, 0.9), self._hit(20, 0.8)]],
                [[self._hit(20, 0.8)]],
                [[]],
            ]
        )
        trace = RetrievalTraceBuilder(
            "req-1",
            "query",
            diagnostics=RetrievalDiagnosticsContext(candidate_limit=1),
        )

        await store.search(
            [0.1, 0.2],
            filters={
                "partition": ["allowed"],
                "expr": 'created_at >= ISO "2026-01-01T00:00:00+00:00"',
            },
            top_k=2,
            similarity_threshold=0.7,
            trace=trace,
            vector_field=FIELD,
        )

        stages = {stage["name"]: stage for stage in trace.finish(configuration_fingerprint="fp")["stages"]}
        candidate = stages["dense_before_threshold"]["candidates"][0]
        assert candidate["id"] == "20"
        assert candidate["removal_reason"] is None

    @pytest.mark.asyncio
    async def test_traced_dense_before_threshold_search_has_no_similarity_floor(
        self,
        vdb_config: VectorDBConfig,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import services.storage.milvus_store as _store_mod

        monkeypatch.setattr(_store_mod, "MilvusClient", MagicMock())
        monkeypatch.setattr(_store_mod, "AsyncMilvusClient", MagicMock())
        store = MilvusVectorStore(vdb_config.model_copy(update={"hybrid_search": False}))
        _ready_for_search(store)
        store._async_client.search = AsyncMock(  # type: ignore[attr-defined]
            side_effect=[
                [[self._hit(10, 0.8, file_id="scoped")]],
                [[self._hit(20, 0.69, file_id="scoped")]],
                [[self._hit(99, 0.99, file_id="outside")]],
            ]
        )
        trace = RetrievalTraceBuilder("req-1", "query")

        await store.search(
            [0.1, 0.2],
            filters={
                "partition": ["allowed"],
                "file_id": ["scoped"],
                "_trace_file_scope_kind": "file",
            },
            top_k=1,
            similarity_threshold=0.7,
            trace=trace,
            vector_field=FIELD,
        )

        diagnostic_call = store._async_client.search.await_args_list[1]  # type: ignore[attr-defined]
        assert "file_id" in diagnostic_call.kwargs["filter"]
        assert "radius" not in diagnostic_call.kwargs["search_params"]["params"]
        before_stage = next(
            stage
            for stage in trace.finish(configuration_fingerprint="fp")["stages"]
            if stage["name"] == "dense_before_threshold"
        )
        candidates = {candidate["id"]: candidate for candidate in before_stage["candidates"]}
        assert candidates["20"]["removal_reason"]["code"] == "dense_threshold"
        assert candidates["99"]["removal_reason"]["code"] == "file_filter"

    @pytest.mark.asyncio
    async def test_parallel_dense_diagnostics_report_wall_clock_duration(self, store: MilvusVectorStore) -> None:
        store._diagnostic_search = AsyncMock(  # type: ignore[method-assign]
            side_effect=[
                ([], set(), 0, 0.4, None),
                ([], set(), 0, 0.7, None),
                ([], set(), 0, 0.2, None),
            ]
        )
        trace = RetrievalTraceBuilder("req-1", "query")

        await store._record_hybrid_diagnostics(
            trace=trace,
            embedding=[0.1, 0.2],
            query_text="query",
            top_k=10,
            filters={"partition": ["allowed"]},
            similarity_threshold=0.7,
            fused_rows=[],
            vector_field=FIELD,
        )

        finished = trace.finish(configuration_fingerprint="fingerprint")
        assert finished["timings"]["dense_search"] == pytest.approx(0.7)

    @pytest.mark.asyncio
    async def test_traced_hybrid_diagnostic_legs_run_concurrently(self, store: MilvusVectorStore) -> None:
        store._async_client.hybrid_search = AsyncMock(return_value=[[self._hit(10, 0.08)]])  # type: ignore[attr-defined]
        all_started = asyncio.Event()
        started = 0

        async def diagnostic_search(**_kwargs):
            nonlocal started
            started += 1
            if started == 3:
                all_started.set()
            await asyncio.wait_for(all_started.wait(), timeout=0.1)
            return [[]]

        store._async_client.search = AsyncMock(side_effect=diagnostic_search)  # type: ignore[attr-defined]
        trace = RetrievalTraceBuilder("req-1", "query")

        await store.search(
            [0.1, 0.2],
            query_text="query",
            filters={"partition": ["allowed"]},
            similarity_threshold=0.7,
            trace=trace,
            vector_field=FIELD,
        )

        stages = {stage["name"]: stage for stage in trace.finish(configuration_fingerprint="fingerprint")["stages"]}
        assert [stages[name]["status"] for name in ("dense_before_threshold", "dense_after_threshold", "sparse")] == [
            "complete",
            "complete",
            "complete",
        ]

    @pytest.mark.asyncio
    async def test_mixed_temporal_filter_is_not_relaxed_or_misattributed(self, store: MilvusVectorStore) -> None:
        mixed_filter = 'created_at >= ISO "2026-01-01T00:00:00+00:00" AND page > 5'
        store._async_client.hybrid_search = AsyncMock(return_value=[[self._hit(10, 0.08)]])  # type: ignore[attr-defined]
        store._async_client.search = AsyncMock(  # type: ignore[attr-defined]
            side_effect=[
                [[self._hit(40, 0.95)]],
                [[]],
                [[]],
                [[]],
            ]
        )
        trace = RetrievalTraceBuilder("req-1", "query")

        await store.search(
            [0.1, 0.2],
            query_text="query",
            filters={"partition": ["allowed"], "expr": mixed_filter},
            similarity_threshold=0.7,
            trace=trace,
            vector_field=FIELD,
        )

        before_filter = store._async_client.search.await_args_list[0].kwargs["filter"]  # type: ignore[attr-defined]
        assert mixed_filter in before_filter
        finished = trace.finish(configuration_fingerprint="fingerprint")
        before_stage = next(stage for stage in finished["stages"] if stage["name"] == "dense_before_threshold")
        assert before_stage["candidates"][0]["removal_reason"] is None

    @pytest.mark.asyncio
    async def test_hybrid_aggregate_duration_is_not_reported_as_fusion_timing(self, store: MilvusVectorStore) -> None:
        store._async_client.hybrid_search = AsyncMock(return_value=[[self._hit(10, 0.08)]])  # type: ignore[attr-defined]
        store._async_client.search = AsyncMock(  # type: ignore[attr-defined]
            side_effect=[[[self._hit(10, 0.95)]], [[self._hit(10, 0.95)]], [[]]]
        )
        trace = RetrievalTraceBuilder("req-1", "query")

        await store.search(
            [0.1, 0.2],
            query_text="query",
            filters={"partition": ["allowed"]},
            similarity_threshold=0.7,
            trace=trace,
            vector_field=FIELD,
        )

        finished = trace.finish(configuration_fingerprint="fingerprint")
        fused_stage = next(stage for stage in finished["stages"] if stage["name"] == "hybrid_fused")
        assert "fusion" not in finished["timings"]
        assert fused_stage["status"] == "complete"
        assert fused_stage["duration_seconds"] is None

    @pytest.mark.asyncio
    async def test_diagnostic_failure_records_partial_error_and_returns_production_results(
        self, store: MilvusVectorStore
    ) -> None:
        production = [[self._hit(30, 0.09), self._hit(10, 0.08)]]
        store._async_client.hybrid_search = AsyncMock(return_value=production)  # type: ignore[attr-defined]
        store._async_client.search = AsyncMock(  # type: ignore[attr-defined]
            side_effect=[RuntimeError("secret diagnostic failure"), [[self._hit(10, 0.95)]], [[self._hit(30, 3.1)]]]
        )
        trace = RetrievalTraceBuilder("req-1", "query")

        result = await store.search(
            [0.1, 0.2],
            query_text="query",
            filters={"partition": ["allowed"]},
            similarity_threshold=0.7,
            trace=trace,
            vector_field=FIELD,
        )

        assert [row["id"] for row in result] == ["30", "10"]
        finished = trace.finish(configuration_fingerprint="fingerprint")
        stages = {stage["name"]: stage for stage in finished["stages"]}
        assert stages["dense_before_threshold"]["status"] == "error"
        assert stages["dense_after_threshold"]["status"] == "complete"
        assert stages["sparse"]["status"] == "complete"
        assert finished["errors"] == [
            {"stage": "dense_before_threshold", "message": "redacted", "kind": "RuntimeError"}
        ]
        assert "secret diagnostic failure" not in str(finished)

    @pytest.mark.asyncio
    async def test_empty_filtered_hybrid_search_returns_no_results(
        self, store: MilvusVectorStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        logger = MagicMock()
        monkeypatch.setattr("services.storage.milvus_store.logger", logger)
        store._async_client.hybrid_search = AsyncMock(  # type: ignore[attr-defined]
            side_effect=MilvusException(5, "service internal error: unsupported ID type")
        )
        store._async_client.search = AsyncMock(side_effect=[[[]], [[]]])  # type: ignore[attr-defined]

        result = await store.search(
            [0.1, 0.2],
            query_text="query",
            filters={"partition": "empty"},
            vector_field=FIELD,
        )

        assert result == []
        assert store._async_client.search.await_count == 2  # type: ignore[attr-defined]
        logger.bind.assert_called_once_with(
            collection_name="test_collection",
            filter='partition == "empty"',
            reason="empty_ann_result",
            error_code=5,
        )
        logger.bind.return_value.warning.assert_called_once_with("Milvus search error verified as an empty result")

    @pytest.mark.asyncio
    async def test_missing_collection_search_returns_no_results(
        self, store: MilvusVectorStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        logger = MagicMock()
        monkeypatch.setattr("services.storage.milvus_store.logger", logger)
        store._async_client.hybrid_search = AsyncMock(  # type: ignore[attr-defined]
            side_effect=MilvusException(100, "collection not found[database=default][collection=test_collection]")
        )
        store._client.has_collection.return_value = False  # type: ignore[attr-defined]

        result = await store.search(
            [0.1, 0.2],
            query_text="query",
            filters={"partition": "default"},
            vector_field=FIELD,
        )

        assert result == []
        store._client.has_collection.assert_called_once_with("test_collection")  # type: ignore[attr-defined]
        logger.bind.assert_called_once_with(
            collection_name="test_collection",
            filter='partition == "default"',
            reason="missing_collection",
            error_code=100,
        )
        logger.bind.return_value.warning.assert_called_once_with("Milvus search error verified as an empty result")

    @pytest.mark.asyncio
    async def test_missing_collection_dense_search_returns_no_results(self, store: MilvusVectorStore) -> None:
        store._hybrid = False
        store._async_client.search = AsyncMock(  # type: ignore[attr-defined]
            side_effect=MilvusException(100, "collection not found[database=default][collection=test_collection]")
        )
        store._client.has_collection.return_value = False  # type: ignore[attr-defined]

        result = await store.search(
            [0.1, 0.2],
            filters={"partition": "default"},
            vector_field=FIELD,
        )

        assert result == []

    @pytest.mark.asyncio
    async def test_missing_collection_error_is_preserved_when_collection_exists(self, store: MilvusVectorStore) -> None:
        store._async_client.hybrid_search = AsyncMock(  # type: ignore[attr-defined]
            side_effect=MilvusException(100, "collection not found[database=default][collection=test_collection]")
        )
        store._client.has_collection.return_value = True  # type: ignore[attr-defined]

        with pytest.raises(VDBSearchError, match="collection not found"):
            await store.search(
                [0.1, 0.2],
                query_text="query",
                filters={"partition": "default"},
                vector_field=FIELD,
            )

    @pytest.mark.asyncio
    async def test_empty_result_verification_failure_preserves_search_error(self, store: MilvusVectorStore) -> None:
        store._async_client.hybrid_search = AsyncMock(  # type: ignore[attr-defined]
            side_effect=MilvusException(5, "service internal error: unsupported ID type")
        )
        store._async_client.search = AsyncMock(  # type: ignore[attr-defined]
            side_effect=RuntimeError("verification unavailable")
        )

        with pytest.raises(VDBSearchError, match="unsupported ID type"):
            await store.search(
                [0.1, 0.2],
                query_text="query",
                filters={"partition": "empty"},
                vector_field=FIELD,
            )

    @pytest.mark.asyncio
    async def test_hybrid_search_error_is_preserved_when_an_ann_leg_has_results(self, store: MilvusVectorStore) -> None:
        store._async_client.hybrid_search = AsyncMock(  # type: ignore[attr-defined]
            side_effect=MilvusException(5, "service internal error: unsupported ID type")
        )
        store._async_client.search = AsyncMock(  # type: ignore[attr-defined]
            side_effect=[[[{"_id": 1}]], [[]]]
        )

        with pytest.raises(VDBSearchError, match="unsupported ID type"):
            await store.search(
                [0.1, 0.2],
                query_text="query",
                filters={"partition": "populated"},
                vector_field=FIELD,
            )

    @pytest.mark.asyncio
    async def test_populated_filter_with_no_ann_results_returns_no_results(self, store: MilvusVectorStore) -> None:
        store._async_client.hybrid_search = AsyncMock(  # type: ignore[attr-defined]
            side_effect=MilvusException(5, "service internal error: unsupported ID type")
        )
        store._async_client.search = AsyncMock(side_effect=[[[]], [[]]])  # type: ignore[attr-defined]

        result = await store.search(
            [0.1, 0.2],
            query_text="query with no candidates",
            filters={"partition": "populated"},
            similarity_threshold=0.99,
            vector_field=FIELD,
        )

        assert result == []


# ---------------------------------------------------------------------------
# _parse_search_response
# ---------------------------------------------------------------------------


class TestParseSearchResponse:
    """Milvus 3.0 exposes the ``_id`` auto-id PK on the hit (and in the entity),
    never under the generic ``id`` key — the parser must surface the real id."""

    def test_id_taken_from_hit_underscore_id(self, store: MilvusVectorStore) -> None:
        hit = {
            "_id": 466609479666371445,
            "distance": 0.42,
            "entity": {"_id": 466609479666371445, "text": "hello", "file_id": "doc1", "vector": [0.1, 0.2]},
        }
        (record,) = store._parse_search_response([[hit]])
        assert record["id"] == "466609479666371445"  # not the literal "None"
        assert record["score"] == 0.42
        assert "vector" not in record

    def test_id_falls_back_to_entity_underscore_id(self, store: MilvusVectorStore) -> None:
        hit = {"distance": 0.1, "entity": {"_id": 123, "text": "t"}}
        (record,) = store._parse_search_response([[hit]])
        assert record["id"] == "123"

    def test_missing_pk_yields_none_not_the_string(self, store: MilvusVectorStore) -> None:
        hit = {"distance": 0.1, "entity": {"text": "t"}}
        (record,) = store._parse_search_response([[hit]])
        assert record["id"] is None

    def test_empty_response_is_empty_list(self, store: MilvusVectorStore) -> None:
        assert store._parse_search_response([]) == []

    def test_trace_candidates_omit_non_finite_diagnostic_scores(self, store: MilvusVectorStore) -> None:
        candidates = store._trace_candidates([{"id": "1", "file_id": "doc", "score": float("nan")}], "dense")

        assert candidates[0].scores == {}

    def test_trace_candidates_preserve_partition_identity(self, store: MilvusVectorStore) -> None:
        candidates = store._trace_candidates(
            [{"id": "1", "file_id": "doc", "partition": "legal", "score": 0.5}],
            "dense",
        )

        assert candidates[0].partition == "legal"

    def test_trace_candidates_stop_projecting_at_the_collection_capacity(self, store: MilvusVectorStore) -> None:
        rows = [{"id": str(index), "file_id": "doc", "score": 0.5} for index in range(5)]

        candidates = store._trace_candidates(rows, "dense", limit=2)

        assert [candidate.id for candidate in candidates] == ["0", "1"]


# ---------------------------------------------------------------------------
# BM25 text analyzer
# ---------------------------------------------------------------------------


class TestCreateSchema:
    def test_the_first_writers_field_is_declared_and_there_is_no_shared_vector(self, store: MilvusVectorStore) -> None:
        store._embedding_dimension = 768
        store._initial_vector_field = FIELD

        store._create_schema()
        index_params = store._create_index()

        add_field = store._client.create_schema.return_value.add_field
        dense = {c.kwargs["field_name"]: c.kwargs for c in add_field.call_args_list if c.kwargs.get("dim")}
        assert list(dense) == [FIELD]
        assert dense[FIELD]["dim"] == 768
        assert dense[FIELD]["nullable"] is True
        indexed = [c.kwargs["field_name"] for c in index_params.add_index.call_args_list]
        assert FIELD in indexed
        assert "vector" not in indexed

    def test_a_collection_cannot_be_created_without_a_field(self, store: MilvusVectorStore) -> None:
        store._embedding_dimension = 768

        with pytest.raises(VDBCreateOrLoadCollectionError, match="vector_field"):
            store._create_schema()


class TestAnalyzerParams:
    """A missing filter here silently skews BM25 rather than raising."""

    def test_declares_a_lowercase_filter(self) -> None:
        # A custom analyzer inherits nothing; without this, `Rapport` and
        # `rapport` are distinct BM25 terms.
        assert "lowercase" in analyzer_params["filter"]

    def test_lowercase_precedes_the_stop_filter(self) -> None:
        # The `_english_` / `_french_` lists are lowercase, so they only match
        # folded tokens.
        filters = analyzer_params["filter"]
        stop_index = next(i for i, f in enumerate(filters) if isinstance(f, dict) and f.get("type") == "stop")
        assert filters.index("lowercase") < stop_index

    def test_wired_onto_the_text_field(self, store: MilvusVectorStore) -> None:
        store._embedding_dimension = 8
        store._initial_vector_field = FIELD
        store._create_schema()

        add_field = store._client.create_schema.return_value.add_field
        text_calls = [c for c in add_field.call_args_list if c.kwargs.get("field_name") == "text"]
        assert len(text_calls) == 1
        assert text_calls[0].kwargs["analyzer_params"] is analyzer_params

    def test_text_match_is_not_enabled(self, store: MilvusVectorStore) -> None:
        # Nothing queries TEXT_MATCH, and while `enable_match` is set Milvus
        # refuses to alter the analyzer — which is what forced the v2 rebuild.
        store._embedding_dimension = 8
        store._initial_vector_field = FIELD
        store._create_schema()

        add_field = store._client.create_schema.return_value.add_field
        text_call = next(c for c in add_field.call_args_list if c.kwargs.get("field_name") == "text")
        assert "enable_match" not in text_call.kwargs


# ---------------------------------------------------------------------------
# Schema-version reporting
# ---------------------------------------------------------------------------


class _LogRecorder:
    """Stands in for the module logger so warnings can be asserted."""

    def __init__(self) -> None:
        self.warnings: list[str] = []
        self.infos: list[str] = []

    def warning(self, message: str, **kwargs) -> None:
        self.warnings.append(message)

    def info(self, message: str, **kwargs) -> None:
        self.infos.append(message)


@pytest.fixture
def logs(monkeypatch: pytest.MonkeyPatch) -> _LogRecorder:
    import services.storage.milvus_store as _store_mod

    recorder = _LogRecorder()
    monkeypatch.setattr(_store_mod, "logger", recorder)
    return recorder


def _describes(store: MilvusVectorStore, version: str | None) -> None:
    properties = {} if version is None else {"openrag.schema_version": version}
    store._client.has_collection.return_value = True
    store._client.describe_collection.return_value = {"properties": properties}


class TestWarnIfMigrationPending:
    """A mismatch has to be visible in the logs, not just at the first upload."""

    def test_matching_version_does_not_warn(self, store: MilvusVectorStore, logs: _LogRecorder) -> None:
        _describes(store, "1")

        store.warn_if_migration_pending()

        assert logs.warnings == []

    def test_stale_collection_warns_with_the_runner_command(self, store: MilvusVectorStore, logs: _LogRecorder) -> None:
        _describes(store, None)  # unstamped reads as version 0

        store.warn_if_migration_pending()

        (warning,) = logs.warnings
        assert "schema version 0" in warning
        assert "expects 1" in warning
        assert "migrate.py" in warning

    def test_collection_ahead_of_the_build_warns(self, store: MilvusVectorStore, logs: _LogRecorder) -> None:
        # Rolling an image back is the usual cause; the fix is the opposite one.
        _describes(store, "3")

        store.warn_if_migration_pending()

        (warning,) = logs.warnings
        assert "ahead of the 1" in warning
        assert "that version's migration runner (--downgrade --target 1)" in warning

    def test_a_downgrade_across_version_2_is_announced_before_the_command(
        self, store: MilvusVectorStore, logs: _LogRecorder
    ) -> None:
        # The fixture's build expects version 1; version 2's rollback restores a
        # point-in-time backup, which the command in the warning would run.
        _describes(store, "3")

        store.warn_if_migration_pending()

        (warning,) = logs.warnings
        assert "rows indexed since that upgrade leave the live collection" in warning

    def test_a_downgrade_that_stays_above_version_2_has_no_backup_warning(
        self, store: MilvusVectorStore, logs: _LogRecorder
    ) -> None:
        store._config = store._config.model_copy(update={"schema_version": 2})
        _describes(store, "3")

        store.warn_if_migration_pending()

        (warning,) = logs.warnings
        assert "--downgrade --target 2" in warning
        assert "pre-upgrade backup" not in warning

    def test_absent_collection_is_not_a_mismatch(self, store: MilvusVectorStore, logs: _LogRecorder) -> None:
        store._client.has_collection.return_value = False

        store.warn_if_migration_pending()

        assert logs.warnings == []

    def test_the_probe_cannot_block_construction(self, store: MilvusVectorStore, logs: _LogRecorder) -> None:
        # A slow metadata RPC must not hold up building the store, so the probe
        # carries its own short timeout rather than the client's (120s default).
        import services.storage.milvus_store as _store_mod

        _describes(store, "1")

        store.warn_if_migration_pending()

        assert store._client.has_collection.call_args.kwargs["timeout"] == _store_mod._SCHEMA_PROBE_TIMEOUT
        assert store._client.describe_collection.call_args.kwargs["timeout"] == _store_mod._SCHEMA_PROBE_TIMEOUT

    def test_the_indexing_path_keeps_the_configured_timeout(self, store: MilvusVectorStore) -> None:
        # _check_schema_version is not a probe: it must use the client default.
        _describes(store, "1")

        store._check_schema_version()

        assert store._client.describe_collection.call_args.kwargs["timeout"] is None

    def test_an_unreachable_milvus_is_logged_not_raised(self, store: MilvusVectorStore, logs: _LogRecorder) -> None:
        # A warning must never be the thing that stops the caller.
        store._client.has_collection.side_effect = MilvusException(message="no route to host")

        store.warn_if_migration_pending()

        assert "Could not read the schema version" in logs.warnings[0]


class TestCheckSchemaVersion:
    def test_describe_failure_preserves_lifecycle_error(self, store: MilvusVectorStore) -> None:
        inspection_error = MilvusException(message="schema inspection unavailable")
        store._client.describe_collection.side_effect = inspection_error

        with pytest.raises(VDBCreateOrLoadCollectionError, match="schema inspection unavailable") as error:
            store._check_schema_version()

        assert error.value.__cause__ is inspection_error
        assert error.value.extra["operation"] == "describe_collection"
        assert error.value.extra["collection_name"] == store._collection_name

    def test_logs_the_mismatch_before_raising(self, store: MilvusVectorStore, logs: _LogRecorder) -> None:
        # The exception reaches the API caller; the log line carries the fix.
        _describes(store, None)

        with pytest.raises(VDBSchemaMigrationRequiredError):
            store._check_schema_version()

        assert "migrate.py" in logs.warnings[0]

    def test_matching_version_passes_quietly(self, store: MilvusVectorStore, logs: _LogRecorder) -> None:
        _describes(store, "1")

        store._check_schema_version()

        assert logs.warnings == []


class TestEnsureLoadedConcurrentCreation:
    @pytest.mark.parametrize("collection_exists", [False, True])
    def test_schema_inspection_failure_preserves_lifecycle_error(
        self, store: MilvusVectorStore, collection_exists: bool
    ) -> None:
        store._embedding_dimension = 8
        store._initial_vector_field = FIELD
        store._client.has_collection.return_value = collection_exists
        inspection_error = MilvusException(message="schema inspection unavailable")
        responses = [{"properties": {SCHEMA_VERSION_PROPERTY_KEY: "1"}}] if collection_exists else []
        store._client.describe_collection.side_effect = [*responses, inspection_error]

        with pytest.raises(VDBCreateOrLoadCollectionError, match="schema inspection unavailable") as error:
            store._ensure_loaded()

        assert error.value.__cause__ is inspection_error
        assert error.value.extra["operation"] == "describe_collection"
        assert error.value.extra["collection_name"] == store._collection_name
        store._client.list_indexes.assert_not_called()
        store._client.load_collection.assert_not_called()

    def test_hybrid_collection_without_sparse_field_fails_immediately(
        self,
        store: MilvusVectorStore,
    ) -> None:
        store._client.has_collection.return_value = True
        store._client.describe_collection.return_value = {
            "properties": {SCHEMA_VERSION_PROPERTY_KEY: "1"},
            "fields": [{"name": FIELD, "type": DataType.FLOAT_VECTOR}],
        }

        with pytest.raises(VDBCreateOrLoadCollectionError, match="sparse"):
            store._ensure_loaded()

        store._client.list_indexes.assert_not_called()
        store._client.load_collection.assert_not_called()

    def test_describe_collection_uses_shared_timeout_budget(
        self,
        store: MilvusVectorStore,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        store._client.has_collection.return_value = True
        store._client.describe_collection.return_value = {
            "properties": {SCHEMA_VERSION_PROPERTY_KEY: "1"},
            "fields": [
                {"name": FIELD, "type": DataType.FLOAT_VECTOR},
                {"name": "sparse", "type": DataType.SPARSE_FLOAT_VECTOR},
            ],
        }
        store._client.list_indexes.side_effect = [["vector_idx"], ["sparse_idx"]]

        monotonic_values = iter([0.0, 0.25, 0.5, 0.75])
        monkeypatch.setattr(
            "services.storage.milvus_store.time.monotonic",
            lambda: next(monotonic_values),
        )

        store._ensure_loaded()

        describe_call = store._client.describe_collection.call_args_list[-1]
        describe_timeout = describe_call.kwargs.get("timeout")
        index_timeouts = [call.kwargs["timeout"] for call in store._client.list_indexes.call_args_list]

        assert describe_timeout == pytest.approx(store._timeout - 0.25)
        assert describe_timeout > index_timeouts[0] > index_timeouts[1] > 0

    def test_existing_collection_waits_for_vector_indexes_before_loading(
        self,
        store: MilvusVectorStore,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        store._client.has_collection.return_value = True
        store._client.describe_collection.return_value = {
            "properties": {SCHEMA_VERSION_PROPERTY_KEY: "1"},
            "fields": [
                {"name": FIELD, "type": DataType.FLOAT_VECTOR},
                {"name": "sparse", "type": DataType.SPARSE_FLOAT_VECTOR},
            ],
        }
        store._client.list_indexes.side_effect = [[], ["vector_idx"], ["sparse_idx"]]

        monotonic_values = iter([0.0, 0.1, 0.2, 0.3, 0.4, 0.5])
        monkeypatch.setattr(
            "services.storage.milvus_store.time.monotonic",
            lambda: next(monotonic_values),
        )
        monkeypatch.setattr("services.storage.milvus_store.time.sleep", lambda _: None)

        store._ensure_loaded()

        calls = store._client.list_indexes.call_args_list

        assert [item.kwargs["field_name"] for item in calls] == [
            FIELD,
            FIELD,
            "sparse",
        ]

        timeouts = [item.kwargs["timeout"] for item in calls]
        assert timeouts[0] > timeouts[1] > timeouts[2] > 0

    def test_missing_vector_indexes_time_out_instead_of_loading(
        self,
        store: MilvusVectorStore,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        store._client.has_collection.return_value = True
        store._client.describe_collection.return_value = {
            "properties": {SCHEMA_VERSION_PROPERTY_KEY: "1"},
            "fields": [
                {"name": FIELD, "type": DataType.FLOAT_VECTOR},
                {"name": "sparse", "type": DataType.SPARSE_FLOAT_VECTOR},
            ],
        }
        store._client.list_indexes.return_value = []
        monotonic_values = iter([0.0, store._timeout + 1.0])
        monkeypatch.setattr(
            "services.storage.milvus_store.time.monotonic",
            lambda: next(monotonic_values),
        )

        with pytest.raises(VDBCreateOrLoadCollectionError, match="waiting for vector indexes"):
            store._ensure_loaded()

        store._client.load_collection.assert_not_called()

    def test_a_dense_field_left_without_an_index_is_indexed_instead_of_waited_for(
        self,
        store: MilvusVectorStore,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Its creator died between adding and indexing it. Waiting times out,
        # and no process can then load the collection to write to the field.
        store._timeout = 0.5
        monkeypatch.setattr("services.storage.milvus_store.time.sleep", lambda _: None)
        store._client.has_collection.return_value = True
        store._client.describe_collection.return_value = {
            "properties": {SCHEMA_VERSION_PROPERTY_KEY: "1"},
            **_descriptor(FIELD, "vector_orphan"),
        }

        def list_indexes(_collection, *, field_name, timeout):
            orphan = field_name == "vector_orphan" and not store._client.create_index.called
            return [] if orphan else [f"{field_name}_idx"]

        store._client.list_indexes.side_effect = list_indexes
        store._client.query.return_value = [{"count(*)": 3}]

        store._ensure_loaded()

        index_params = store._client.prepare_index_params.return_value
        assert index_params.add_index.call_args.kwargs["field_name"] == "vector_orphan"
        assert store._client.create_index.call_args.kwargs["sync"] is False
        # Loading alone would leave the field out of an already loaded collection.
        store._client.refresh_load.assert_called_once_with(store._collection_name)

    def test_new_collection_is_versioned_during_creation(
        self,
        store: MilvusVectorStore,
    ) -> None:
        store._embedding_dimension = 8
        store._initial_vector_field = FIELD
        store._client.has_collection.return_value = False
        store._client.describe_collection.return_value = {
            "properties": {SCHEMA_VERSION_PROPERTY_KEY: "1"},
            "fields": [
                {"name": FIELD, "type": DataType.FLOAT_VECTOR},
                {"name": "sparse", "type": DataType.SPARSE_FLOAT_VECTOR},
            ],
        }

        store._ensure_loaded()

        properties = store._client.create_collection.call_args.kwargs["properties"]
        assert properties == {SCHEMA_VERSION_PROPERTY_KEY: "1"}
        store._client.alter_collection_properties.assert_not_called()  # type: ignore[attr-defined]

    def test_losing_the_create_race_validates_the_winners_collection(self, store: MilvusVectorStore) -> None:
        """A worker that loses collection creation should continue indexing."""
        store._embedding_dimension = 8
        store._initial_vector_field = FIELD
        store._client.has_collection.side_effect = [False, True]
        store._client.create_collection.side_effect = MilvusException(message="collection already exists")
        store._client.describe_collection.return_value = {
            "properties": {SCHEMA_VERSION_PROPERTY_KEY: "1"},
            "fields": [
                {"name": FIELD, "type": DataType.FLOAT_VECTOR},
                {"name": "sparse", "type": DataType.SPARSE_FLOAT_VECTOR},
            ],
        }

        store._ensure_loaded()

        store._client.load_collection.assert_called_once_with(store._collection_name)

    def test_duplicate_collection_with_different_parameters_preserves_error(self, store: MilvusVectorStore) -> None:
        store._embedding_dimension = 8
        store._initial_vector_field = FIELD
        store._client.has_collection.return_value = False
        creation_error = MilvusException(message="create duplicate collection with different parameters")
        store._client.create_collection.side_effect = creation_error

        with pytest.raises(VDBCreateOrLoadCollectionError, match="different parameters") as error:
            store._ensure_loaded()

        assert error.value.__cause__ is creation_error
        store._client.load_collection.assert_not_called()

    def test_real_creation_failure_still_raises(self, store: MilvusVectorStore) -> None:
        store._embedding_dimension = 8
        store._initial_vector_field = FIELD
        # A duplicate-create error whose collection is still absent: the
        # recheck must not swallow the failure.
        store._client.has_collection.side_effect = [False, False]
        creation_error = MilvusException(message="collection already exists")
        store._client.create_collection.side_effect = creation_error

        with pytest.raises(VDBCreateOrLoadCollectionError) as error:
            store._ensure_loaded()

        assert error.value.__cause__ is creation_error
        store._client.load_collection.assert_not_called()

    def test_partial_creation_rechecks_existing_collection_schema(
        self,
        store: MilvusVectorStore,
    ) -> None:
        store._embedding_dimension = 8
        store._initial_vector_field = FIELD

        creation_error = MilvusException(message="collection already exists: index creation failed")
        store._client.has_collection.side_effect = [False, True]
        store._client.create_collection.side_effect = creation_error
        store._client.describe_collection.return_value = {
            "properties": {},
            "fields": [
                {"name": FIELD, "type": DataType.FLOAT_VECTOR},
                {"name": "sparse", "type": DataType.SPARSE_FLOAT_VECTOR},
            ],
        }

        with pytest.raises(VDBSchemaMigrationRequiredError):
            store._ensure_loaded()

    def test_existing_old_collection_still_requires_migration(
        self,
        store: MilvusVectorStore,
    ) -> None:
        store._client.has_collection.return_value = True
        store._client.describe_collection.return_value = {"properties": {}}

        with pytest.raises(VDBSchemaMigrationRequiredError):
            store._ensure_loaded()


# ---------------------------------------------------------------------------
# Per-embedder dense fields
# ---------------------------------------------------------------------------


def _descriptor(*dense: str, sparse: bool = True, dim: int = 768) -> dict[str, Any]:
    """A ``describe_collection`` payload with ``text``, the ``dense`` fields and ``sparse``."""
    fields = [{"name": "text", "type": DataType.VARCHAR, "params": {}}]
    fields += [{"name": name, "type": DataType.FLOAT_VECTOR, "params": {"dim": dim}} for name in dense]
    if sparse:
        fields.append({"name": "sparse", "type": DataType.SPARSE_FLOAT_VECTOR, "params": {}})
    return {"fields": fields}


def _calls(store: MilvusVectorStore) -> list[str]:
    return [call[0] for call in store._client.method_calls]


class TestEnsureVectorField:
    async def test_an_existing_field_of_another_dimension_is_refused(self, store: MilvusVectorStore) -> None:
        # Otherwise every insert into it fails later, far from the cause.
        store._client.describe_collection.return_value = _descriptor("vector_bge_m3", dim=768)

        with pytest.raises(ValueError, match="holds 768-dimensional vectors"):
            await store.ensure_vector_field("vector_bge_m3", 1024)

        store._client.add_collection_field.assert_not_called()
        store._client.create_index.assert_not_called()

    async def test_an_indexed_field_is_left_alone_until_another_process_drops_it(
        self, store: MilvusVectorStore
    ) -> None:
        store._client.describe_collection.return_value = _descriptor(FIELD, "vector_bge_m3")
        store._client.list_indexes.return_value = ["vector_bge_m3"]
        assert await store.ensure_vector_field("vector_bge_m3", 768) is False
        assert "add_collection_field" not in _calls(store)
        assert "create_index" not in _calls(store)

        # Milvus would store a write to the dropped field in the dynamic field.
        store._client.describe_collection.return_value = _descriptor(FIELD)
        assert await store.ensure_vector_field("vector_bge_m3", 768) is True

    @pytest.mark.parametrize(
        ("rows", "reload"), [(3, ["refresh_load"]), (0, ["release_collection", "load_collection"])]
    )
    async def test_a_new_field_is_added_nullable_then_indexed_then_loaded(
        self, store: MilvusVectorStore, rows: int, reload: list[str]
    ) -> None:
        # refresh_load keeps other fields serving, but leaves the new field
        # unloaded on an empty collection.
        store._client.describe_collection.return_value = _descriptor(FIELD)
        store._client.query.return_value = [{"count(*)": rows}]

        assert await store.ensure_vector_field("vector_bge_m3", 768) is True

        kwargs = store._client.add_collection_field.call_args.kwargs
        assert (kwargs["field_name"], kwargs["dim"], kwargs["nullable"]) == ("vector_bge_m3", 768, True)
        steps = ("add_collection_field", "create_index", "refresh_load", "release_collection", "load_collection")
        assert [c for c in _calls(store) if c in steps] == ["add_collection_field", "create_index", *reload]

    async def test_an_existing_field_without_an_index_is_indexed(self, store: MilvusVectorStore) -> None:
        # Its creator failed after adding it, or has not indexed it yet.
        store._client.describe_collection.return_value = _descriptor(FIELD, "vector_bge_m3")
        store._client.list_indexes.return_value = []
        store._client.query.return_value = [{"count(*)": 3}]

        assert await store.ensure_vector_field("vector_bge_m3", 768) is False

        store._client.create_index.assert_called_once()
        store._client.refresh_load.assert_called_once()

    async def test_losing_the_create_race_still_makes_the_field_searchable(self, store: MilvusVectorStore) -> None:
        store._client.describe_collection.return_value = _descriptor(FIELD)
        store._client.add_collection_field.side_effect = MilvusException(1, "field already exist")
        store._client.list_indexes.return_value = []

        assert await store.ensure_vector_field("vector_bge_m3", 768) is False
        store._client.create_index.assert_called_once()

    async def test_a_full_collection_names_the_remedy(self, store: MilvusVectorStore) -> None:
        # Ten vector fields, ``sparse`` included.
        store._client.describe_collection.return_value = _descriptor(*(f"vector_{n}" for n in range(9)))

        with pytest.raises(ValueError, match="Delete an unused embedder"):
            await store.ensure_vector_field("vector_one_too_many", 768)
        store._client.add_collection_field.assert_not_called()


class TestDropVectorField:
    async def test_the_field_is_dropped_in_place(self, store: MilvusVectorStore) -> None:
        store._client.has_collection.return_value = True
        store._client.describe_collection.return_value = _descriptor(FIELD, "vector_bge_m3")

        assert await store.drop_vector_field("vector_bge_m3") is True

        store._client.drop_collection_field.assert_called_once_with(store._collection_name, "vector_bge_m3")
        store._client.release_collection.assert_not_called()

    @pytest.mark.parametrize("has_collection", [True, False])
    async def test_a_field_already_gone_is_a_no_op(self, store: MilvusVectorStore, has_collection: bool) -> None:
        store._client.has_collection.return_value = has_collection
        store._client.describe_collection.return_value = _descriptor(FIELD)

        assert await store.drop_vector_field("vector_bge_m3") is False
        store._client.drop_collection_field.assert_not_called()

    @pytest.mark.parametrize("field", ["vector", "sparse", "text"])
    async def test_only_a_per_embedder_field_can_be_dropped(self, store: MilvusVectorStore, field: str) -> None:
        with pytest.raises(ValueError, match="per-embedder"):
            await store.drop_vector_field(field)

    async def test_the_last_vector_field_is_refused(self, store: MilvusVectorStore) -> None:
        store._client.has_collection.return_value = True
        store._client.describe_collection.return_value = _descriptor(FIELD, sparse=False)

        with pytest.raises(ValueError, match="only vector field"):
            await store.drop_vector_field(FIELD)
        store._client.drop_collection_field.assert_not_called()


def _section_ids(store: MilvusVectorStore, rows: list[dict]) -> None:
    iterator = MagicMock()
    iterator.next.side_effect = [rows, []]
    store._client.query_iterator.return_value = iterator


class TestNewFieldIsMadeSearchable:
    """Milvus refuses searches on a field added to a loaded collection until its data is flushed."""

    async def _new_field(self, store: MilvusVectorStore) -> None:
        store._client.describe_collection.return_value = _descriptor(FIELD)
        store._client.query.return_value = [{"count(*)": 3}]
        await store.ensure_vector_field("vector_bge_m3", 768)
        store._client.describe_collection.return_value = _descriptor(FIELD, "vector_bge_m3")
        store._async_client.search = AsyncMock(return_value=[[]])
        _section_ids(store, [])
        store._async_client.upsert = AsyncMock(return_value={"upsert_count": 1})
        store._async_client.insert = AsyncMock(return_value={"insert_count": 1})

    @pytest.mark.parametrize(
        ("error", "unavailable"),
        [
            (MilvusException(code=8, message="rate limit exceeded[rate=0]"), True),
            (MilvusException(code=1100, message="collection not loaded"), False),
            # The flush carries the timeout; pymilvus re-raises its deadline raw.
            (_RpcError(grpc.StatusCode.DEADLINE_EXCEEDED), True),
            (_RpcError(grpc.StatusCode.INVALID_ARGUMENT), False),
        ],
    )
    async def test_a_refused_flush_is_classified_like_a_write(
        self, store: MilvusVectorStore, error: MilvusException, unavailable: bool
    ) -> None:
        await self._new_field(store)
        store._client.flush.side_effect = error

        with pytest.raises(VDBInsertError) as raised:
            await store.make_searchable("vector_bge_m3")

        assert isinstance(raised.value, VDBUnavailableError) is unavailable

    @pytest.mark.parametrize(
        ("error", "unavailable"),
        [(_RpcError(grpc.StatusCode.UNAVAILABLE), True), (_RpcError(grpc.StatusCode.INVALID_ARGUMENT), False)],
    )
    async def test_a_schema_read_after_the_flush_is_classified_like_it(
        self, store: MilvusVectorStore, error: grpc.RpcError, unavailable: bool
    ) -> None:
        """Review of #1574: the field's dimension is read after the flush, and must not leak a raw gRPC error."""
        await self._new_field(store)
        store._client.describe_collection.side_effect = error

        with pytest.raises(VDBInsertError) as raised:
            await store.make_searchable("vector_bge_m3")
        assert isinstance(raised.value, VDBUnavailableError) is unavailable

        # The write that flushed keeps the field to flush again on its next write.
        await store._flush_new_fields(["vector_bge_m3"])
        assert "vector_bge_m3" in store._unflushed_fields

    async def test_the_first_write_flushes_once(self, store: MilvusVectorStore) -> None:
        await self._new_field(store)

        await store.write_vectors("vector_bge_m3", {"11": [0.1]})
        _section_ids(store, [])
        await store.write_vectors("vector_bge_m3", {"12": [0.2]})

        store._client.flush.assert_called_once_with(store._collection_name, timeout=store._timeout)

    @pytest.mark.parametrize(
        "write",
        [
            # The upload path (stages/store.py).
            pytest.param(
                lambda store: store.upsert(
                    [Chunk(id="c1", document_id="f1", text="hi", partition="p", embedding=[0.1, 0.2])],
                    vector_field="vector_bge_m3",
                ),
                id="upsert",
            ),
            # A copy, and a metadata update, into the partition.
            pytest.param(
                lambda store: store.insert_entities([{"text": "hi", "vector_bge_m3": [0.1]}]), id="insert_entities"
            ),
            pytest.param(
                lambda store: store.upsert_entities([{"text": "hi", "vector_bge_m3": [0.1]}]), id="upsert_entities"
            ),
        ],
    )
    async def test_an_upload_into_it_flushes_too(self, store: MilvusVectorStore, write) -> None:
        await self._new_field(store)

        await write(store)

        store._client.flush.assert_called_once_with(store._collection_name, timeout=store._timeout)

    async def test_it_waits_until_the_field_answers(self, store: MilvusVectorStore, monkeypatch) -> None:
        # The flushed data takes a moment to be indexed and loaded.
        monkeypatch.setattr(milvus_store_module, "_SEARCHABLE_POLL", 0)
        await self._new_field(store)
        store._async_client.search = AsyncMock(side_effect=[MilvusException(1, "not loaded"), [[]]])

        await store.make_searchable("vector_bge_m3")

        assert store._async_client.search.await_count == 2
        assert store._async_client.search.call_args.kwargs["anns_field"] == "vector_bge_m3"
        assert store._async_client.search.call_args.kwargs["timeout"] == store._timeout

    async def test_a_probe_out_of_time_is_tried_again(self, store: MilvusVectorStore, monkeypatch) -> None:
        monkeypatch.setattr(milvus_store_module, "_SEARCHABLE_POLL", 0)
        await self._new_field(store)
        store._async_client.search = AsyncMock(side_effect=[_RpcError(grpc.StatusCode.DEADLINE_EXCEEDED), [[]]])

        await store.make_searchable("vector_bge_m3")

        assert store._async_client.search.await_count == 2

    async def test_a_field_that_never_answers_is_an_error(self, store: MilvusVectorStore, monkeypatch) -> None:
        monkeypatch.setattr(milvus_store_module, "_SEARCHABLE_TIMEOUT", 0)
        await self._new_field(store)
        store._async_client.search = AsyncMock(side_effect=MilvusException(1, "not loaded"))

        # Fails instead of hanging if the deadline is no longer checked.
        with pytest.raises(VDBSearchError, match="still refuses searches"):
            await asyncio.wait_for(store.make_searchable("vector_bge_m3"), timeout=5)

    async def test_a_field_already_there_is_not_flushed(self, store: MilvusVectorStore) -> None:
        store._client.describe_collection.return_value = _descriptor(FIELD, "vector_bge_m3")
        store._client.list_indexes.return_value = ["vector_bge_m3"]
        await store.ensure_vector_field("vector_bge_m3", 768)
        _section_ids(store, [])
        store._async_client.upsert = AsyncMock(return_value={"upsert_count": 1})

        await store.write_vectors("vector_bge_m3", {"11": [0.1]})

        store._client.flush.assert_not_called()

    async def test_a_failed_flush_keeps_the_write_and_the_next_one_retries(self, store: MilvusVectorStore) -> None:
        await self._new_field(store)
        store._client.flush.side_effect = [MilvusException(1, "busy"), None]

        assert await store.write_vectors("vector_bge_m3", {"11": [0.1]}) == 1
        _section_ids(store, [])
        await store.write_vectors("vector_bge_m3", {"12": [0.2]})
        _section_ids(store, [])
        await store.write_vectors("vector_bge_m3", {"13": [0.3]})

        assert store._client.flush.call_count == 2


@pytest.mark.parametrize(
    ("value", "changed"),
    [
        # Measured on Milvus 3.0.2; these values are at risk on older or unverified builds.
        (2**53, False),
        (2**53 + 1, True),
        (2**53 + 2, False),
        (2**60, True),
        (10**17, False),
        (123456789012345678, True),
        (9007199254740993000, False),
        (10**18, False),
        (1234567890123456789, True),
        (2**63 - 1, True),
        (-(2**63), True),
        (-(2**53 + 1), True),
        (42, False),
        (True, False),
        (0.5, False),
        ({"ids": [1, 2**53 + 1]}, True),
    ],
)
def test_changed_by_float64_identifies_values_at_risk_on_legacy_milvus(value, changed: bool) -> None:
    assert _changed_by_float64(value) is changed


@pytest.mark.parametrize(
    ("server_version", "preserves"),
    [
        ({"version": "3.0-20261030-af15c80751"}, True),
        ("3.0.5", True),
        ("v3.0.6", True),
        ("3.0.4", False),
        ("3.0-20261029-unverified", False),
        (None, False),
        (object(), False),
    ],
)
def test_milvus_preserves_dynamic_int64_only_for_verified_or_supported_versions(
    server_version, preserves: bool
) -> None:
    assert _milvus_preserves_dynamic_int64(server_version) is preserves


class TestWriteVectors:
    async def test_only_the_named_field_is_written(self, store: MilvusVectorStore) -> None:
        _section_ids(store, [{"_id": 11, "section_id": 5, "next_section_id": 6}, {"_id": 12, "prev_section_id": 5}])
        store._async_client.upsert = AsyncMock(return_value={"upsert_count": 2})

        written = await store.write_vectors("vector_bge_m3", {"11": [0.1, 0.2], "12": None})

        assert written == 2
        store._async_client.upsert.assert_awaited_once_with(
            collection_name=store._collection_name,
            # A partial upsert: every field it does not name keeps its value,
            # and None clears the vector. Milvus's primary key is INT64.
            data=[{"_id": 11, "vector_bge_m3": [0.1, 0.2]}, {"_id": 12, "vector_bge_m3": None}],
            timeout=store._config.timeout,
            partial_update=True,
        )
        store._client.get_server_version.assert_not_called()

    @pytest.mark.parametrize(
        ("error", "unavailable"),
        [
            (MilvusException(message="[query_iterator] Retry timeout: 120.0s"), True),
            (MilvusException(code=1100, message="invalid expression"), False),
        ],
    )
    async def test_a_refused_read_before_the_write_is_classified_like_the_write(
        self, store: MilvusVectorStore, error: MilvusException, unavailable: bool
    ) -> None:
        """The rows read before a partial upsert fail the same way the write
        does when Milvus is throttled (#1536)."""
        store._client.query_iterator.side_effect = error

        with pytest.raises(VDBInsertError) as raised:
            await store.write_vectors("vector_bge_m3", {"11": [0.1, 0.2]})

        assert isinstance(raised.value, VDBUnavailableError) is unavailable

    async def test_section_ids_above_2_53_are_folded_and_stay_linked(self, store: MilvusVectorStore) -> None:
        big = 1_800_000_000_000_000_000
        _section_ids(
            store,
            [
                {"_id": 11, "prev_section_id": None, "section_id": big, "next_section_id": big + 1},
                {"_id": 12, "prev_section_id": big, "section_id": big + 1, "next_section_id": None},
            ],
        )
        store._async_client.upsert = AsyncMock(return_value={"upsert_count": 2})

        await store.write_vectors("vector_bge_m3", {"11": [0.1], "12": [0.2]})

        kwargs = store._client.query_iterator.call_args.kwargs
        assert kwargs["filter"] == "_id in [11, 12]"
        assert kwargs["output_fields"] == ["file_id", "$meta"]
        first, second = store._async_client.upsert.call_args.kwargs["data"]
        assert first == {
            "_id": 11,
            "vector_bge_m3": [0.1],
            "section_id": big & MAX_SECTION_ID,
            "next_section_id": (big + 1) & MAX_SECTION_ID,
        }
        assert first["next_section_id"] == second["section_id"]
        assert second["prev_section_id"] == first["section_id"]
        assert "next_section_id" not in second

    async def test_metadata_integers_a_float64_changes_are_logged(self, store: MilvusVectorStore) -> None:
        from loguru import logger as _logger

        records: list[dict] = []
        sink = _logger.add(lambda message: records.append(message.record), level="WARNING")
        try:
            _section_ids(
                store,
                [
                    {
                        "_id": 2**60 + 1,
                        "file_id": "f1",
                        "section_id": 2**60 + 1,
                        "ext_id": 2**53 + 1,
                        "tags": {"ids": [7, 2**53 + 3]},
                        "shortest": 2**60,
                        "kept": 2**53 + 2,
                        "ratio": 0.5,
                        "flag": True,
                    },
                    {"_id": 12, "file_id": "f2", "page": 4},
                ],
            )
            store._async_client.upsert = AsyncMock(return_value={"upsert_count": 2})

            assert await store.write_vectors("vector_bge_m3", {str(2**60 + 1): [0.1], "12": [0.2]}) == 2
        finally:
            _logger.remove(sink)

        # The typed `_id` and the folded section ID are not rounded, and Milvus
        # writes 2**53 + 2 back unchanged.
        (record,) = records
        assert record["extra"]["rounded"] == {"f1": ["ext_id", "shortest", "tags"]}
        assert record["extra"]["field"] == "vector_bge_m3"
        assert record["extra"]["server_version"] == "unknown"

    async def test_verified_milvus_305_build_does_not_log_large_integer_rounding(
        self, store: MilvusVectorStore
    ) -> None:
        from loguru import logger as _logger

        records: list[dict] = []
        sink = _logger.add(lambda message: records.append(message.record), level="WARNING")
        try:
            store._client.get_server_version.return_value = {"version": "3.0-20261030-af15c80751"}
            _section_ids(store, [{"_id": 11, "file_id": "f1", "ext_id": 2**53 + 1}])
            store._async_client.upsert = AsyncMock(return_value={"upsert_count": 1})

            assert await store.write_vectors("vector_bge_m3", {"11": [0.1]}) == 1
        finally:
            _logger.remove(sink)

        assert not any("large integers" in record["message"] for record in records)
        store._client.get_server_version.assert_called_once_with(timeout=5.0, detail=True)

    async def test_failed_server_version_probe_is_cached_until_retry_window_expires(
        self, store: MilvusVectorStore
    ) -> None:
        store._client.get_server_version.side_effect = [
            RuntimeError("temporary timeout"),
            {"version": "3.0-20261030-af15c80751"},
        ]

        results = await asyncio.gather(
            store._server_preserves_dynamic_int64(),
            store._server_preserves_dynamic_int64(),
            store._server_preserves_dynamic_int64(),
        )

        assert results == [False, False, False]
        assert store._server_version_checked is False
        assert store._client.get_server_version.call_count == 1

        store._server_version_probe_failed_at = (
            milvus_store_module.time.monotonic() - milvus_store_module._SERVER_VERSION_PROBE_FAILURE_TTL_SECONDS - 1
        )
        assert await store._server_preserves_dynamic_int64() is True
        assert store._server_version_checked is True
        assert store._client.get_server_version.call_count == 2

    async def test_write_vectors_retries_after_a_failed_version_probe(
        self, store: MilvusVectorStore, monkeypatch
    ) -> None:
        from loguru import logger as _logger

        monkeypatch.setattr(milvus_store_module, "_SERVER_VERSION_PROBE_FAILURE_TTL_SECONDS", 0.0)
        store._client.get_server_version.side_effect = [
            RuntimeError("temporary timeout"),
            {"version": "3.0-20261030-af15c80751"},
        ]
        store._async_client.upsert = AsyncMock(return_value={"upsert_count": 1})
        records: list[dict] = []
        sink = _logger.add(lambda message: records.append(message.record), level="WARNING")
        try:
            for _ in range(2):
                _section_ids(store, [{"_id": 11, "file_id": "f1", "ext_id": 2**53 + 1}])
                assert await store.write_vectors("vector_bge_m3", {"11": [0.1]}) == 1
        finally:
            _logger.remove(sink)

        rounding_warnings = [record for record in records if "large integers" in record["message"]]
        assert len(rounding_warnings) == 1
        assert rounding_warnings[0]["extra"]["server_version"] == "unknown"
        assert store._client.get_server_version.call_count == 2

    async def test_a_failed_write_logs_no_rounding(self, store: MilvusVectorStore) -> None:
        from loguru import logger as _logger

        records: list[dict] = []
        sink = _logger.add(lambda message: records.append(message.record), level="WARNING")
        try:
            _section_ids(store, [{"_id": 11, "file_id": "f1", "ext_id": 2**53 + 1}])
            store._async_client.upsert = AsyncMock(side_effect=MilvusException(1, "boom"))

            with pytest.raises(VDBInsertError):
                await store.write_vectors("vector_bge_m3", {"11": [0.1]})
        finally:
            _logger.remove(sink)

        assert records == []

    async def test_nothing_to_write_makes_no_call(self, store: MilvusVectorStore) -> None:
        store._async_client.upsert = AsyncMock()

        assert await store.write_vectors("vector_bge_m3", {}) == 0
        store._async_client.upsert.assert_not_called()

    @pytest.mark.parametrize("field", ["vector", "sparse", "text"])
    async def test_only_a_per_embedder_field_can_be_written(self, store: MilvusVectorStore, field: str) -> None:
        store._async_client.upsert = AsyncMock()

        with pytest.raises(ValueError, match="per-embedder"):
            await store.write_vectors(field, {"11": [0.1]})
        store._async_client.upsert.assert_not_called()

    async def test_a_backend_failure_is_an_insert_error(self, store: MilvusVectorStore) -> None:
        _section_ids(store, [])
        store._async_client.upsert = AsyncMock(side_effect=MilvusException(1, "boom"))

        with pytest.raises(VDBInsertError, match="vector_bge_m3"):
            await store.write_vectors("vector_bge_m3", {"11": [0.1]})


class TestVectorFieldRouting:
    async def test_upsert_writes_the_named_field_only(self, store: MilvusVectorStore) -> None:
        store._async_client.insert = AsyncMock(return_value={"insert_count": 1})
        chunk = Chunk(id="c1", document_id="f1", text="hi", partition="p", embedding=[0.1, 0.2])

        await store.upsert([chunk], vector_field="vector_bge_m3")

        written = store._async_client.insert.await_args.kwargs["data"][0]
        assert written["vector_bge_m3"] == [0.1, 0.2]
        assert "vector" not in written

    async def test_reads_and_writes_without_a_field_are_refused(self, store: MilvusVectorStore) -> None:
        store._async_client.insert = AsyncMock()
        store._async_client.search = AsyncMock()
        chunk = Chunk(id="c1", document_id="f1", text="hi", partition="p", embedding=[0.1, 0.2])

        with pytest.raises(ValueError, match="no dense vector field"):
            await store.upsert([chunk])
        with pytest.raises(ValueError, match="no dense vector field"):
            await store.search([0.1, 0.2])
        store._async_client.insert.assert_not_called()
        store._async_client.search.assert_not_called()

    @pytest.mark.parametrize("hybrid", [False, True])
    async def test_search_reads_the_named_field(self, store: MilvusVectorStore, hybrid: bool) -> None:
        store._dense_fields_cache = frozenset({"vector_bge_m3"})
        store._hybrid = hybrid
        store._async_client.search = AsyncMock(return_value=[])
        store._async_client.hybrid_search = AsyncMock(return_value=[])

        await store.search([0.1, 0.2], query_text="q", vector_field="vector_bge_m3")

        if hybrid:
            dense_req, sparse_req = store._async_client.hybrid_search.await_args.kwargs["reqs"]
            assert (dense_req.anns_field, sparse_req.anns_field) == ("vector_bge_m3", "sparse")
        else:
            assert store._async_client.search.await_args.kwargs["anns_field"] == "vector_bge_m3"

    @pytest.mark.parametrize(("schema", "searched"), [((FIELD,), False), ((FIELD, "vector_bge_m3"), True)])
    async def test_a_field_missing_from_the_cache_is_looked_up_again(
        self, store: MilvusVectorStore, schema: tuple[str, ...], searched: bool
    ) -> None:
        # Another process may have added it; if not, nothing was indexed with it yet.
        store._client.has_collection.return_value = True
        store._client.describe_collection.return_value = _descriptor(*schema)
        store._async_client.hybrid_search = AsyncMock(return_value=[])

        assert await store.search([0.1, 0.2], query_text="q", vector_field="vector_bge_m3") == []
        assert store._async_client.hybrid_search.await_count == int(searched)

    async def test_a_failed_schema_read_is_a_search_error_not_an_empty_result(self, store: MilvusVectorStore) -> None:
        store._dense_fields_cache = None
        store._client.has_collection.return_value = True
        store._client.describe_collection.side_effect = MilvusException(1, "timeout")

        with pytest.raises(VDBSearchError, match="describe"):
            await store.search([0.1, 0.2], query_text="q", vector_field=FIELD)

    async def test_a_cold_field_cache_is_read_off_the_event_loop(self, store: MilvusVectorStore) -> None:
        described_on: list[int] = []

        def describe(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
            described_on.append(threading.get_ident())
            return _descriptor(FIELD)

        store._dense_fields_cache = None
        store._client.has_collection.return_value = True
        store._client.describe_collection.side_effect = describe

        assert await store._has_dense_field(FIELD)
        assert described_on and threading.get_ident() not in described_on

    async def test_search_refuses_a_collection_awaiting_migration(self, store: MilvusVectorStore) -> None:
        # Indexing checks the version on initialize, which the API process never calls.
        store._search_schema_checked = False
        store._client.has_collection.return_value = True
        store._client.describe_collection.return_value = {"properties": {SCHEMA_VERSION_PROPERTY_KEY: "0"}}
        store._async_client.hybrid_search = AsyncMock(return_value=[])

        with pytest.raises(VDBSchemaMigrationRequiredError):
            await store.search([0.1, 0.2], query_text="q", vector_field=FIELD)
        store._async_client.hybrid_search.assert_not_called()

    def test_every_dense_field_is_stripped_from_results(self, store: MilvusVectorStore) -> None:
        response = [[{"_id": 1, "entity": {"text": "hi", "vector": [0.1], "vector_bge_m3": [0.2], "keep": "yes"}}]]

        record = store._parse_search_response(response)[0]

        assert record["keep"] == "yes"
        assert "vector" not in record
        assert "vector_bge_m3" not in record

    async def test_the_dimension_is_reported_per_field(self, store: MilvusVectorStore) -> None:
        store._client.describe_collection.return_value = {
            "fields": [
                {"name": FIELD, "type": DataType.FLOAT_VECTOR, "params": {"dim": 1024}},
                {"name": "vector_bge_m3", "type": DataType.FLOAT_VECTOR, "params": {"dim": 768}},
            ]
        }

        assert await store.vector_dimension("vector_bge_m3") == 768
        assert await store.vector_dimension(FIELD) == 1024
        assert await store.vector_dimension("vector_not_there_yet") is None
        assert await store.vector_dimension() is None

    async def test_dimension_lookup_propagates_backend_errors(self, store: MilvusVectorStore) -> None:
        store._client.describe_collection.side_effect = RuntimeError("milvus unreachable")

        with pytest.raises(RuntimeError, match="milvus unreachable"):
            await store.vector_dimension(FIELD)

    async def test_dimension_is_absent_before_collection_creation(self, store: MilvusVectorStore) -> None:
        store._client.has_collection.return_value = False
        store._client.describe_collection.side_effect = RuntimeError("collection does not exist")

        assert await store.vector_dimension(FIELD) is None


class _SizedRpcError(_RpcError):
    def __init__(self, code: grpc.StatusCode, details: str) -> None:
        super().__init__(code)
        self._details = details

    def details(self) -> str:
        return self._details


@pytest.mark.parametrize(
    ("error", "transient"),
    [
        # gRPC's C core (this client), as grpcio 1.67 words it.
        (
            _SizedRpcError(grpc.StatusCode.RESOURCE_EXHAUSTED, "CLIENT: Received message larger than max (5 vs. 4)"),
            False,
        ),
        (_SizedRpcError(grpc.StatusCode.RESOURCE_EXHAUSTED, "SERVER: Sent message larger than max (5 vs. 4)"), False),
        # grpc-go, Milvus's server, which is where an oversized insert is refused.
        (_SizedRpcError(grpc.StatusCode.RESOURCE_EXHAUSTED, "grpc: received message larger than max (5 vs. 4)"), False),
        (
            _SizedRpcError(
                grpc.StatusCode.RESOURCE_EXHAUSTED, "grpc: trying to send message larger than max (5 vs. 4)"
            ),
            False,
        ),
        (_SizedRpcError(grpc.StatusCode.RESOURCE_EXHAUSTED, "server is out of memory"), True),
        (_RpcError(grpc.StatusCode.RESOURCE_EXHAUSTED), True),
    ],
)
def test_a_message_over_grpcs_size_limit_is_not_transient(error, transient):
    """Waiting can't make the same message fit (review of #1574)."""
    assert milvus_store_module._is_transient_rpc(error) is transient


@pytest.mark.parametrize("reader", ["ids", "chunks"])
@pytest.mark.parametrize(
    ("error", "unavailable"),
    [
        (_RpcError(grpc.StatusCode.DEADLINE_EXCEEDED), True),
        (_RpcError(grpc.StatusCode.UNAVAILABLE), True),
        (MilvusException(code=8, message="rate limit exceeded[rate=0]"), True),
        (
            MilvusException(
                code=9, message="quota exceeded[reason=memory quota exceeded, please allocate more resources]"
            ),
            True,
        ),
        (_RpcError(grpc.StatusCode.INVALID_ARGUMENT), False),
        (MilvusException(code=1100, message="invalid parameter[expr=partition == ]"), False),
    ],
)
async def test_a_filter_read_milvus_cannot_answer_now_is_a_dependency(store, reader, error, unavailable):
    """A replace's old-chunk lookup, a copy's read: an outage is waited out, not a failure of the file."""
    store._client.query_iterator.side_effect = error
    read = (
        store.query_ids_by_filter("test_collection", {"partition": "p"})
        if reader == "ids"
        else store.query_chunks_by_filter("test_collection", {"partition": "p"}, output_fields=["_id"])
    )

    with pytest.raises(Exception) as raised:
        await read

    assert isinstance(raised.value, VDBConnectionError) is unavailable
    if not unavailable:
        assert raised.value is error


@pytest.mark.parametrize(
    ("error", "unavailable"),
    [(_RpcError(grpc.StatusCode.UNAVAILABLE), True), (_RpcError(grpc.StatusCode.INVALID_ARGUMENT), False)],
)
async def test_a_filter_read_whose_projection_lookup_milvus_cannot_answer_is_a_dependency(store, error, unavailable):
    """Review of #1574: with no projection given, the schema read for it is inside the translation too."""
    store._scalar_output_fields = None
    store._client.describe_collection.side_effect = error

    with pytest.raises(Exception) as raised:
        await store.query_chunks_by_filter("test_collection", {"partition": "p"})

    assert isinstance(raised.value, VDBConnectionError) is unavailable
    if not unavailable:
        assert raised.value is error


@pytest.mark.asyncio
@pytest.mark.parametrize("retry", [True, False])
async def test_a_store_can_send_its_writes_without_pymilvuss_rate_limit_retry(vdb_config, monkeypatch, retry):
    """Review of #1574 (fail fast): a store built with the retry off sends no retry; the default keeps it."""
    monkeypatch.setattr(milvus_store_module, "MilvusClient", MagicMock())
    monkeypatch.setattr(milvus_store_module, "AsyncMilvusClient", MagicMock())
    store = MilvusVectorStore(vdb_config, retry_on_rate_limit=retry)
    write = AsyncMock(return_value={"insert_count": 1})

    await store._write_in_batches(write, [[{"_id": 1}]], operation="insert", count_key="insert_count")

    sent = write.await_args.kwargs
    assert sent["timeout"] == store._timeout
    assert ("retry_on_rate_limit" in sent) is not retry
    if not retry:
        assert sent["retry_on_rate_limit"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(("retry", "attempts"), [(False, 1), (True, 2)])
async def test_pymilvus_retries_a_rate_limited_write_only_when_asked(retry, attempts) -> None:
    """At the client boundary: the kwarg the store sends is the one pymilvus's own retry reads (pinned for
    upgrades). Off, one attempt and the refusal at once, which the store raises as VDBUnavailableError."""
    from pymilvus.decorators import retry_on_rpc_failure
    from pymilvus.exceptions import ErrorCode

    calls = 0

    class Handler:
        @retry_on_rpc_failure(initial_back_off=0.01, max_back_off=0.01)
        async def insert_rows(self, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise MilvusException(code=ErrorCode.RATE_LIMIT, message="rate limit exceeded[rate=0]")
            return {"insert_count": 1}

    insert_rows = Handler().insert_rows
    kwargs = {"timeout": 5} if retry else {"timeout": 5, "retry_on_rate_limit": False}
    if retry:
        assert await insert_rows(**kwargs) == {"insert_count": 1}
    else:
        with pytest.raises(MilvusException) as raised:
            await insert_rows(**kwargs)
        assert milvus_store_module._is_transient(raised.value)
    assert calls == attempts


def _refusing_delete_stub(code: int):
    """A Delete stub answering with a refused status, as Milvus does when it denies writes."""
    from pymilvus.grpc_gen import common_pb2, milvus_pb2

    response = milvus_pb2.MutationResult(status=common_pb2.Status(code=code, reason="quota exceeded[reason=test]"))

    class Future:
        def result(self):
            return response

    async def delete(*args, **kwargs):
        return response

    stub = MagicMock()
    stub.Delete.future = MagicMock(return_value=Future())
    stub.Delete.side_effect = delete
    return stub


@pytest.mark.asyncio
async def test_a_refused_delete_raises_only_through_pymilvuss_sync_client() -> None:
    """Review of #1574 (pymilvus 3.0.2): its async delete returns a refused delete as a success, its sync one
    raises it. The store sends deletes through the sync client; this pins why, at pymilvus's own handlers,
    since a mocked client can't show it. If a pymilvus upgrade makes the async delete raise too, the second
    half fails and the store can go back to the async client."""
    from pymilvus.client.async_grpc_handler import AsyncGrpcHandler
    from pymilvus.client.grpc_handler import GrpcHandler
    from pymilvus.exceptions import ErrorCode

    sync_handler = GrpcHandler.__new__(GrpcHandler)
    sync_handler._stub = _refusing_delete_stub(ErrorCode.FORCE_DENY)
    sync_handler._address = "localhost:19530"
    with pytest.raises(MilvusException) as raised:
        sync_handler.delete("c", "id in [1]", timeout=5)
    assert raised.value.code == ErrorCode.FORCE_DENY
    assert milvus_store_module._is_transient(raised.value)

    async_handler = AsyncGrpcHandler.__new__(AsyncGrpcHandler)
    async_handler._async_stub = _refusing_delete_stub(ErrorCode.FORCE_DENY)
    async_handler._address = "localhost:19530"
    result = await async_handler.delete("c", "id in [1]", timeout=5)
    assert result.delete_count == 0  # the refusal, read as "nothing matched"
