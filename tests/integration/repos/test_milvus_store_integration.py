"""End-to-end integration tests for :class:`MilvusVectorStore`.

These tests round-trip through a real Milvus 3.0 instance: they create a
fresh collection per test, exercise the public surface, and drop the
collection on teardown. They are gated by the ``integration`` pytest marker
and auto-skip when the configured Milvus host is not reachable.

Run locally against the dev compose stack:

    docker compose up -d milvus
    uv run pytest tests/integration/repos/test_milvus_store_integration.py -m integration

Pure-logic tests (filter expressions, ID coercion, ABC discipline) are in
``tests/unit/services/storage/test_milvus_store.py``.
"""

from __future__ import annotations

import os
import socket
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from core.config.infrastructure import VectorDBConfig
from core.models.chunk import Chunk, ChunkType
from core.utils.exceptions import VDBSchemaMigrationRequiredError
from pymilvus import DataType
from services.storage.milvus_store import SCHEMA_VERSION_PROPERTY_KEY, MilvusVectorStore, analyzer_params

pytestmark = pytest.mark.integration


@pytest.mark.asyncio(loop_scope="session")
async def test_catalog_guard_and_reconciliation_with_real_stores(dense_only_store, postgres_store):
    from core.models.catalog import DocumentRecord
    from services.storage.catalog_searcher import CatalogSearcher
    from services.storage.reconciliation import reconcile_partition
    from services.storage.vector_store_searcher import VectorStoreSearcher

    vectors = dense_only_store
    await vectors.initialize(_EMBEDDING_DIM, _FIELD)
    catalog = postgres_store.document_repo
    await postgres_store.partition_repo.create_partition("reconcile_a")
    for file_id in ("live", "missing"):
        await catalog.create_document(DocumentRecord(file_id=file_id, partition="reconcile_a"))
    old = datetime.now(UTC) - timedelta(days=1)
    await catalog.pool.execute("UPDATE files SET indexed_at = $1", old)
    await vectors.upsert(
        [
            _chunk("live document", "reconcile_a", 0.1, document_id="live"),
            _chunk("orphan document", "reconcile_a", 0.2, document_id="orphan"),
            _chunk("other tenant", "reconcile_b", 0.3, document_id="orphan"),
        ],
        indexed_at=old,
        vector_field=_FIELD,
    )
    # Dynamic fields may be absent on legacy rows. They must remain report-only.
    await vectors.insert_entities(
        [
            {
                "file_id": "legacy",
                "partition": "reconcile_a",
                "text": "undated legacy",
                _FIELD: _embedding(0.4),
            }
        ]
    )
    embedder = AsyncMock()
    embedder.embed.return_value = [_embedding(0.1)]
    searcher = CatalogSearcher(VectorStoreSearcher(vectors, embedder, catalog, "default", vector_field=_FIELD), catalog)
    chunks = await searcher.search("document", ["reconcile_a"], 10, with_surrounding_chunks=False)
    assert [c.document_id for c in chunks] == ["live"]

    report = [e async for e in reconcile_partition(catalog, vectors, "default", "reconcile_a", page_size=1)]
    assert report[-1]["orphan_chunks"] == 1
    assert report[-1]["missing_documents"] == 1
    assert report[-1]["unaged_chunks"] == 1
    repaired = [
        e async for e in reconcile_partition(catalog, vectors, "default", "reconcile_a", page_size=1, repair=True)
    ]
    assert repaired[-1]["deleted_chunks"] == 1
    rows = [row async for page in vectors.iter_chunk_metadata("default", partition="reconcile_a") for row in page]
    assert {r["file_id"] for r in rows} == {"live", "legacy"}
    assert await catalog.file_exists_in_partition("missing", "reconcile_a")
    assert await vectors.query_ids_by_filter("default", {"partition": "reconcile_b"})


# ---------------------------------------------------------------------------
# Reachability gate — keeps the suite green when Milvus isn't running
# ---------------------------------------------------------------------------


def _milvus_reachable(host: str, port: int, timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


# Embedding dimension is intentionally tiny — smaller = faster index build,
# and the schema cares about *having* a dimension, not the specific value.
_EMBEDDING_DIM = 4

# The dense field of the embedder these tests index with.
_FIELD = "vector_itest"


def _embedding(seed: float) -> list[float]:
    """Build a small deterministic vector. Same seed = same vector."""
    return [seed, seed + 0.1, seed + 0.2, seed + 0.3]


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def milvus_host_port() -> tuple[str, int]:
    """Resolve the Milvus endpoint, preferring test-specific env overrides.

    Defaults to ``localhost:19530`` because the test runs on the host, not
    inside the docker network where the service is named ``milvus``.

    ``VDB_HOST`` / ``MILVUS_HOST`` are NOT honoured here because pymilvus
    auto-loads the project's ``.env`` at import time (see ``pymilvus.settings``),
    which would inject the docker-network hostname ``milvus`` into a host-side
    test run. The dedicated ``OPENRAG_TEST_VDB_HOST`` env keeps the runtime
    config and the test config independent.
    """
    host = os.getenv("OPENRAG_TEST_VDB_HOST", "localhost")
    port = int(os.getenv("OPENRAG_TEST_VDB_PORT", "19530"))
    return host, port


@pytest.fixture(scope="module")
def _live_milvus(milvus_host_port: tuple[str, int]) -> None:
    host, port = milvus_host_port
    if not _milvus_reachable(host, port):
        pytest.skip(f"Milvus not reachable at {host}:{port} — skipping integration tests")


@pytest.fixture
def collection_name() -> str:
    """A throwaway collection name per test, so parallel runs don't collide."""
    # Milvus collection names are alphanumeric/underscore; uuid hex fits.
    return f"itest_{uuid.uuid4().hex[:12]}"


@pytest.fixture
def hybrid_config(
    milvus_host_port: tuple[str, int],
    collection_name: str,
) -> VectorDBConfig:
    host, port = milvus_host_port
    return VectorDBConfig(
        host=host,
        port=port,
        collection_name=collection_name,
        hybrid_search=True,
        schema_version=1,
    )


@pytest.fixture
def dense_only_config(
    milvus_host_port: tuple[str, int],
    collection_name: str,
) -> VectorDBConfig:
    host, port = milvus_host_port
    return VectorDBConfig(
        host=host,
        port=port,
        collection_name=collection_name,
        hybrid_search=False,
        schema_version=1,
    )


@pytest.fixture
def hybrid_store(
    _live_milvus: None,
    hybrid_config: VectorDBConfig,
) -> Iterator[MilvusVectorStore]:
    """A real hybrid-enabled store wired to a freshly-named collection.

    The collection is created lazily by ``initialize()`` and dropped after
    every test so suite reruns don't accumulate orphaned collections.
    """
    store = MilvusVectorStore(hybrid_config)
    try:
        yield store
    finally:
        # Best-effort teardown — collection may not exist if a test never
        # initialized it (or already dropped it explicitly).
        try:
            if store._client.has_collection(hybrid_config.collection_name):
                store._client.drop_collection(hybrid_config.collection_name)
        except Exception:
            pass


@pytest.fixture
def dense_only_store(
    _live_milvus: None,
    dense_only_config: VectorDBConfig,
    request: pytest.FixtureRequest,
) -> Iterator[MilvusVectorStore]:
    """A real dense-only store (no ``sparse`` field) on a fresh collection.

    Mirrors :func:`hybrid_store` but with ``hybrid_search=False`` so
    ``search()`` exercises the dense dispatch branch end-to-end.
    """
    store = MilvusVectorStore(dense_only_config, queue_staging_enabled=getattr(request, "param", False))
    try:
        yield store
    finally:
        try:
            if store._client.has_collection(dense_only_config.collection_name):
                store._client.drop_collection(dense_only_config.collection_name)
        except Exception:
            pass


def _chunk(text: str, partition: str, seed: float, **extra) -> Chunk:
    """Build a freshly-embedded chunk with sensible defaults."""
    return Chunk(
        text=text,
        document_id=extra.pop("document_id", "doc-1"),
        partition=partition,
        embedding=_embedding(seed),
        chunk_type=ChunkType.TEXT,
        metadata=extra,
    )


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestEndToEnd:
    """Happy-path round trip: create → upsert → search → query → delete → drop."""

    @pytest.mark.asyncio
    async def test_initialize_creates_collection(
        self, hybrid_store: MilvusVectorStore, hybrid_config: VectorDBConfig
    ) -> None:
        assert await hybrid_store.collection_exists(hybrid_config.collection_name) is False
        await hybrid_store.initialize(_EMBEDDING_DIM, _FIELD)
        assert await hybrid_store.collection_exists(hybrid_config.collection_name) is True

    @pytest.mark.asyncio
    async def test_initialize_is_idempotent(self, hybrid_store: MilvusVectorStore) -> None:
        await hybrid_store.initialize(_EMBEDDING_DIM, _FIELD)
        # Second call must not raise and must not re-create.
        await hybrid_store.initialize(_EMBEDDING_DIM, _FIELD)
        assert hybrid_store._loaded is True

    @pytest.mark.asyncio
    async def test_health_check_reads_the_schema_version_stamped_on_the_collection(
        self, hybrid_store: MilvusVectorStore, hybrid_config: VectorDBConfig
    ) -> None:
        """Readiness reads the version where this Milvus and client store it (#1064)."""
        await hybrid_store.initialize(_EMBEDDING_DIM, _FIELD)
        await hybrid_store.check_health()

        name = hybrid_config.collection_name
        hybrid_store._client.alter_collection_properties(name, properties={SCHEMA_VERSION_PROPERTY_KEY: "0"})
        awaiting_migration = MilvusVectorStore(hybrid_config)
        with pytest.raises(VDBSchemaMigrationRequiredError):
            await awaiting_migration.check_health()

        hybrid_store._client.alter_collection_properties(
            name, properties={SCHEMA_VERSION_PROPERTY_KEY: str(hybrid_config.schema_version)}
        )
        await awaiting_migration.check_health()

    @pytest.mark.asyncio
    async def test_full_upsert_preserves_existing_auto_id(self, dense_only_store: MilvusVectorStore) -> None:
        # initialize() loads the collection, as required for full AutoID upserts.
        await dense_only_store.initialize(_EMBEDDING_DIM, _FIELD)
        await dense_only_store.upsert([_chunk("before", "p1", 0.1, external_id=2**60)], vector_field=_FIELD)

        before = await dense_only_store.query_chunks_by_filter(
            dense_only_store._collection_name, {"partition": "p1"}, output_fields=["*"]
        )
        assert len(before) == 1

        entity = {field: before[0][field] for field in ("_id", "text", "partition", "file_id", "external_id", _FIELD)}
        entity["text"] = "after"
        await dense_only_store.upsert_entities([entity])

        after = await dense_only_store.query_chunks_by_filter(
            dense_only_store._collection_name, {"partition": "p1"}, output_fields=["*"]
        )
        assert len(after) == 1
        assert after[0]["_id"] == before[0]["_id"]
        assert after[0]["text"] == "after"
        assert after[0]["external_id"] == before[0]["external_id"]
        assert after[0][_FIELD] == before[0][_FIELD]

    @pytest.mark.asyncio
    async def test_partial_upsert_preserves_large_metadata_integers(self, dense_only_store: MilvusVectorStore) -> None:
        from loguru import logger as _logger

        await dense_only_store.initialize(_EMBEDDING_DIM, _FIELD)
        await dense_only_store.upsert(
            [_chunk("large integer metadata", "p1", 0.1, external_id=2**60, nested={"ids": [2**60 + 1]})],
            vector_field=_FIELD,
        )

        before = await dense_only_store.query_chunks_by_filter(
            dense_only_store._collection_name, {"partition": "p1"}, output_fields=["*"]
        )
        assert len(before) == 1
        warnings: list[dict] = []
        sink = _logger.add(lambda message: warnings.append(message.record), level="WARNING")
        try:
            await dense_only_store.write_vectors(_FIELD, {str(before[0]["_id"]): _embedding(0.2)})
        finally:
            _logger.remove(sink)

        after = await dense_only_store.query_chunks_by_filter(
            dense_only_store._collection_name, {"partition": "p1"}, output_fields=["*"]
        )
        assert len(after) == 1
        assert after[0]["_id"] == before[0]["_id"]
        assert after[0]["external_id"] == 2**60
        assert after[0]["nested"] == {"ids": [2**60 + 1]}
        assert dense_only_store._server_version == "3.0-20261030-af15c80751"
        assert not any("large integers" in record["message"] for record in warnings)

    @pytest.mark.asyncio
    async def test_search_before_collection_creation_returns_no_results(self, hybrid_store: MilvusVectorStore) -> None:
        hits = await hybrid_store.search(
            _embedding(0.1),
            query_text="collection not created yet",
            filters={"partition": "default"},
            vector_field=_FIELD,
        )

        assert hits == []

    @pytest.mark.asyncio
    async def test_a_second_embedder_gets_a_field_of_its_own(self, dense_only_store: MilvusVectorStore) -> None:
        await dense_only_store.initialize(_EMBEDDING_DIM, _FIELD)
        await dense_only_store.upsert([_chunk("first embedder", "p1", 0.1)], vector_field=_FIELD)
        other_dim = _EMBEDDING_DIM + 2

        # Added to the live collection, with its own dimension.
        assert await dense_only_store.ensure_vector_field("vector_other", other_dim) is True
        other = Chunk(text="second embedder", partition="p1", embedding=[0.5] * other_dim, chunk_type=ChunkType.TEXT)
        await dense_only_store.upsert([other], vector_field="vector_other")

        hits = await dense_only_store.search([0.5] * other_dim, top_k=10, vector_field="vector_other")
        # The first embedder's row is null in this field, and skipped.
        assert [hit["text"] for hit in hits] == ["second embedder"]
        assert await dense_only_store.vector_dimension("vector_other") == other_dim

    @pytest.mark.asyncio
    async def test_initialize_indexes_a_field_its_creator_left_without_an_index(
        self, dense_only_store: MilvusVectorStore, dense_only_config: VectorDBConfig
    ) -> None:
        await dense_only_store.initialize(_EMBEDDING_DIM, _FIELD)
        await dense_only_store.upsert([_chunk("indexed", "p1", 0.1)], vector_field=_FIELD)
        # A process added this field and died before indexing it.
        dense_only_store._client.add_collection_field(
            collection_name=dense_only_config.collection_name,
            field_name="vector_orphan",
            data_type=DataType.FLOAT_VECTOR,
            dim=_EMBEDDING_DIM,
            nullable=True,
        )

        restarted = MilvusVectorStore(dense_only_config)
        try:
            await restarted.initialize(_EMBEDDING_DIM, _FIELD)
            await restarted.upsert([_chunk("orphan", "p1", 0.1)], vector_field="vector_orphan")
            hits = await restarted.search(_embedding(0.1), top_k=10, vector_field="vector_orphan")
        finally:
            await restarted.aclose()

        assert [hit["text"] for hit in hits] == ["orphan"]

    @pytest.mark.asyncio
    async def test_upsert_returns_insert_count(self, hybrid_store: MilvusVectorStore) -> None:
        await hybrid_store.initialize(_EMBEDDING_DIM, _FIELD)
        chunks = [
            _chunk("alpha doc one", "p1", 0.1),
            _chunk("beta doc two", "p1", 0.2),
            _chunk("gamma doc three", "p1", 0.3),
        ]
        n = await hybrid_store.upsert(chunks, vector_field=_FIELD)
        assert n == 3

    @pytest.mark.asyncio
    async def test_upsert_without_embedding_raises(self, hybrid_store: MilvusVectorStore) -> None:
        await hybrid_store.initialize(_EMBEDDING_DIM, _FIELD)
        bad = Chunk(text="missing", partition="p1", embedding=None)
        from core.utils.exceptions import VDBInsertError

        with pytest.raises(VDBInsertError, match="no embedding"):
            await hybrid_store.upsert([bad], vector_field=_FIELD)

    @pytest.mark.asyncio
    async def test_dense_search_returns_results(self, dense_only_store: MilvusVectorStore) -> None:
        await dense_only_store.initialize(_EMBEDDING_DIM, _FIELD)
        chunks = [
            _chunk("alpha", "p1", 0.1),
            _chunk("beta", "p1", 0.5),
            _chunk("gamma", "p1", 0.9),
        ]
        await dense_only_store.upsert(chunks, vector_field=_FIELD)
        # Force the collection to flush so reads see the writes — Milvus is
        # eventually consistent in default mode but our config sets Strong
        # consistency so the search below should see everything.
        hits = await dense_only_store.search(_embedding(0.1), top_k=10, vector_field=_FIELD)
        assert len(hits) >= 1
        for hit in hits:
            assert "id" in hit
            assert "score" in hit
            assert _FIELD not in hit, "raw vectors must be stripped from results"

    @pytest.mark.asyncio
    async def test_search_with_partition_filter(self, dense_only_store: MilvusVectorStore) -> None:
        await dense_only_store.initialize(_EMBEDDING_DIM, _FIELD)
        await dense_only_store.upsert(
            [
                _chunk("a", "p1", 0.1),
                _chunk("b", "p1", 0.2),
                _chunk("c", "p2", 0.3),
            ],
            vector_field=_FIELD,
        )
        hits = await dense_only_store.search(
            _embedding(0.1), top_k=10, filters={"partition": "p1"}, vector_field=_FIELD
        )
        assert len(hits) >= 1
        for hit in hits:
            assert hit["partition"] == "p1"


class TestHybridSearch:
    @pytest.mark.asyncio
    async def test_hybrid_search_returns_fused_results(self, hybrid_store: MilvusVectorStore) -> None:
        await hybrid_store.initialize(_EMBEDDING_DIM, _FIELD)
        await hybrid_store.upsert(
            [
                _chunk("milvus vector database", "p1", 0.1),
                _chunk("postgres relational database", "p1", 0.5),
                _chunk("redis key value store", "p1", 0.9),
            ],
            vector_field=_FIELD,
        )
        hits = await hybrid_store.search(_embedding(0.1), query_text="milvus database", top_k=5, vector_field=_FIELD)
        assert len(hits) >= 1
        # RRF fusion still returns the same shape — id, score, entity fields.
        for hit in hits:
            assert "id" in hit
            assert "score" in hit
            assert "text" in hit

    @pytest.mark.asyncio
    async def test_hybrid_search_empty_partition_returns_no_results(self, hybrid_store: MilvusVectorStore) -> None:
        await hybrid_store.initialize(_EMBEDDING_DIM, _FIELD)
        await hybrid_store.upsert([_chunk("existing chunk", "__populated_partition__", 0.1)], vector_field=_FIELD)

        hits = await hybrid_store.search(
            _embedding(0.1),
            query_text="no matching partition",
            top_k=5,
            filters={"partition": "__empty_partition__"},
            vector_field=_FIELD,
        )

        assert hits == []

    @pytest.mark.asyncio
    async def test_hybrid_search_populated_partition_without_candidates_returns_no_results(
        self, hybrid_store: MilvusVectorStore
    ) -> None:
        await hybrid_store.initialize(_EMBEDDING_DIM, _FIELD)
        await hybrid_store.upsert([_chunk("alpha known vocabulary", "p1", 1.0)], vector_field=_FIELD)

        hits = await hybrid_store.search(
            [-1.0, -1.1, -1.2, -1.3],
            query_text="zzzzunseenlexeme",
            top_k=5,
            filters={"partition": "p1"},
            similarity_threshold=0.99,
            vector_field=_FIELD,
        )

        assert hits == []


class TestCaseInsensitiveBM25:
    """The lexical leg must fold case — issue #870.

    Milvus runs the analyzer on the query as well as on the indexed text, so a
    missing ``lowercase`` filter makes a lowercase query score zero against
    capitalised source text instead of raising.
    """

    @pytest.mark.asyncio
    async def test_analyzer_folds_case(self, hybrid_store: MilvusVectorStore) -> None:
        tokens = hybrid_store._client.run_analyzer(
            ["Le Rapport annuel de PARIS"],
            analyzer_params=analyzer_params,
        )[0].tokens

        assert tokens == [t.lower() for t in tokens]
        assert "rapport" in tokens
        assert "paris" in tokens
        # `le` / `de` are only stripped because the fold runs before the
        # `_french_` stop list, which is itself lowercase.
        assert "le" not in tokens

    @pytest.mark.asyncio
    async def test_lowercase_query_matches_capitalised_text(self, hybrid_store: MilvusVectorStore) -> None:
        await hybrid_store.initialize(_EMBEDDING_DIM, _FIELD)
        await hybrid_store.upsert([_chunk("Le Rapport annuel de PARIS", "p1", 1.0)], vector_field=_FIELD)

        # The dense leg is range-filtered out (far vector, threshold 0.99), so
        # anything returned came from BM25 alone.
        hits = await hybrid_store.search(
            [-1.0, -1.1, -1.2, -1.3],
            query_text="rapport paris",
            top_k=5,
            filters={"partition": "p1"},
            similarity_threshold=0.99,
            vector_field=_FIELD,
        )

        assert [hit["text"] for hit in hits] == ["Le Rapport annuel de PARIS"]


class TestDeleteByFilter:
    @pytest.mark.asyncio
    async def test_delete_by_partition(self, hybrid_store: MilvusVectorStore) -> None:
        await hybrid_store.initialize(_EMBEDDING_DIM, _FIELD)
        await hybrid_store.upsert(
            [
                _chunk("a", "p1", 0.1),
                _chunk("b", "p2", 0.2),
            ],
            vector_field=_FIELD,
        )
        deleted = await hybrid_store.delete_by_filter({"partition": "p1"})
        # We don't assert an exact count — Milvus returns delete_count, but
        # the integration's value is that the call succeeds and p1 vanishes.
        assert deleted >= 0
        remaining_p1 = await hybrid_store.query_ids_by_filter(hybrid_store._collection_name, {"partition": "p1"})
        assert remaining_p1 == []

    @pytest.mark.asyncio
    async def test_delete_by_filter_with_wildcard_partition_raises(self, hybrid_store: MilvusVectorStore) -> None:
        await hybrid_store.initialize(_EMBEDDING_DIM, _FIELD)
        with pytest.raises(ValueError, match="drop_collection"):
            await hybrid_store.delete_by_filter({"partition": "all"})


class TestQueryByFilter:
    @pytest.mark.asyncio
    async def test_query_ids_returns_string_ids(self, hybrid_store: MilvusVectorStore) -> None:
        await hybrid_store.initialize(_EMBEDDING_DIM, _FIELD)
        await hybrid_store.upsert([_chunk("only", "p1", 0.1)], vector_field=_FIELD)
        ids = await hybrid_store.query_ids_by_filter(hybrid_store._collection_name, {"partition": "p1"})
        assert ids, "expected at least one row matching partition=p1"
        for chunk_id in ids:
            assert isinstance(chunk_id, str)
            assert chunk_id.isdigit(), f"Milvus _id round-trip lost INT64 form: {chunk_id}"

    @pytest.mark.asyncio
    async def test_query_chunks_returns_full_records(self, hybrid_store: MilvusVectorStore) -> None:
        await hybrid_store.initialize(_EMBEDDING_DIM, _FIELD)
        await hybrid_store.upsert([_chunk("only", "p1", 0.1)], vector_field=_FIELD)
        rows = await hybrid_store.query_chunks_by_filter(
            hybrid_store._collection_name, {"partition": "p1"}, output_fields=["*"]
        )
        assert rows
        assert rows[0]["partition"] == "p1"
        assert rows[0]["text"] == "only"
        # An explicit ``["*"]`` projection includes dense fields (unlike the
        # search path, which strips them).
        # ``_safe_batch_size`` relies on this to shrink the query_iterator page
        # for wildcard reads, so assert the behaviour explicitly rather than
        # only documenting it in prose.
        assert _FIELD in rows[0]


class TestDropAndDelete:
    @pytest.mark.asyncio
    async def test_drop_collection_lets_initialize_recreate(
        self, hybrid_store: MilvusVectorStore, hybrid_config: VectorDBConfig
    ) -> None:
        await hybrid_store.initialize(_EMBEDDING_DIM, _FIELD)
        await hybrid_store.drop_collection(hybrid_config.collection_name)
        assert await hybrid_store.collection_exists(hybrid_config.collection_name) is False
        # After drop, the store is allowed to re-initialize from scratch —
        # otherwise per-tenant lifecycles would need a new instance just to
        # rebuild the collection.
        await hybrid_store.initialize(_EMBEDDING_DIM, _FIELD)
        assert await hybrid_store.collection_exists(hybrid_config.collection_name) is True

    @pytest.mark.asyncio
    async def test_delete_by_id_removes_rows(self, hybrid_store: MilvusVectorStore) -> None:
        await hybrid_store.initialize(_EMBEDDING_DIM, _FIELD)
        await hybrid_store.upsert([_chunk("to-delete", "p1", 0.1)], vector_field=_FIELD)
        ids = await hybrid_store.query_ids_by_filter(hybrid_store._collection_name, {"partition": "p1"})
        assert ids, "expected the upsert to land at least one row"
        deleted = await hybrid_store.delete(ids)
        assert deleted >= 0
        remaining = await hybrid_store.query_ids_by_filter(hybrid_store._collection_name, {"partition": "p1"})
        assert remaining == []


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize(
    "interrupt_at", ["before_commit", "commit_ack", "commit_ack_readback_unavailable", "after_publish", "after_delete"]
)
@pytest.mark.parametrize("dense_only_store", [True], indirect=True)
@pytest.mark.parametrize("claim_limit", [1, 2], ids=["solo", "shared"])
async def test_queue_recovers_committed_revision_with_real_stores(
    dense_only_store,
    postgres_store,
    monkeypatch,
    tmp_path,
    interrupt_at,
    claim_limit,
):
    from unittest.mock import MagicMock

    from core.models.catalog import IndexationJob
    from core.utils.consts import INDEXING_VISIBLE_METADATA_KEY
    from core.utils.exceptions import FileFenceLostError
    from services.workers.indexer_actor import IndexerWorker
    from services.workers.pipeline_builder import REPLACE_OLD_CHUNK_COLLECTION_ROW_KEY, REPLACE_OLD_CHUNK_IDS_ROW_KEY
    from services.workers.stages.store import INDEXING_ATTEMPT_METADATA_KEY, INDEXING_TASK_ID_METADATA_KEY

    from .test_file_quota_reservations import _create_user

    vectors = dense_only_store
    await vectors.initialize(_EMBEDDING_DIM, _FIELD)
    catalog = postgres_store.document_repo
    jobs = postgres_store.job_repo
    partition, file_id = "queue-publication", "file"
    await postgres_store.partition_repo.create_partition(partition)
    user_id = await _create_user(postgres_store, file_quota=2)
    replacement = interrupt_at in {"after_publish", "after_delete"}
    filters = {"partition": partition, "file_id": file_id}
    if replacement:
        await catalog.add_file_to_partition(file_id=file_id, partition=partition, user_id=user_id, file_metadata={})
        await vectors.upsert([_chunk("old revision", partition, 0.1, document_id=file_id)], vector_field=_FIELD)
    old_ids = await vectors.query_ids_by_filter("default", filters)
    job = IndexationJob(
        partition=partition, file_id=file_id, user_id=user_id, lane="cpu", object_key="uploads/file", max_attempts=2
    )
    await jobs.enqueue(job, default_quota=-1, replace=replacement)
    [first] = await jobs.claim_jobs(lanes=["cpu"], limit=claim_limit, owner="first", lease_seconds=90)

    await vectors.upsert(
        [
            _chunk(
                "new revision",
                partition,
                0.2,
                document_id=file_id,
                **{
                    INDEXING_TASK_ID_METADATA_KEY: job.id,
                    INDEXING_ATTEMPT_METADATA_KEY: first.attempt,
                    INDEXING_VISIBLE_METADATA_KEY: False,
                    "external_id": 2**53 + 1,
                },
            )
        ],
        vector_field=_FIELD,
    )

    async def visible_texts():
        return {row["text"] for row in await vectors.query_chunks_by_filter("default", filters)}

    assert await visible_texts() == ({"old revision"} if replacement else set())
    pipeline = MagicMock()
    pipeline.run = AsyncMock(
        return_value={
            "stored_count": 1,
            "stage": "stored",
            REPLACE_OLD_CHUNK_IDS_ROW_KEY: old_ids,
            REPLACE_OLD_CHUNK_COLLECTION_ROW_KEY: "default",
        }
    )
    tsm = MagicMock()
    tsm.set_state.remote = AsyncMock(return_value=None)
    tsm.set_failed_if_not_cancelled.remote = AsyncMock(return_value=True)
    worker = IndexerWorker(
        pipeline=pipeline, task_state_manager=tsm, document_repo=catalog, vector_store=vectors, job_repo=jobs
    )
    source = tmp_path / "source.txt"
    source.write_text("test revision")
    request = {
        "task_id": job.id,
        "path": str(source),
        "partition": partition,
        "metadata": {"file_id": file_id},
        "user": {"id": user_id},
        "replace": replacement,
        "fence_holder_id": job.id,
    }

    async def publish_then_interrupt(**kwargs):
        await original_publish(**kwargs)
        raise ConnectionError("interrupted after vector publication")

    async def delete_then_interrupt(*args, **kwargs):
        await original_delete(*args, **kwargs)
        raise ConnectionError("interrupted before acknowledging vector deletion")

    async def commit_then_interrupt(**kwargs):
        if interrupt_at != "before_commit":
            await original_add(**kwargs)
        raise ConnectionError("catalog connection interrupted")

    original_add = catalog.add_file_to_partition
    original_publish = vectors.publish_staged_attempt
    original_delete = vectors.delete
    with monkeypatch.context() as faults:
        if not replacement:
            faults.setattr(catalog, "add_file_to_partition", commit_then_interrupt)
            if interrupt_at == "commit_ack_readback_unavailable":
                faults.setattr(catalog, "queue_catalog_write_committed", AsyncMock(side_effect=ConnectionError()))
        elif interrupt_at == "after_publish":
            faults.setattr(vectors, "publish_staged_attempt", publish_then_interrupt)
        else:
            faults.setattr(vectors, "delete", delete_then_interrupt)

        with pytest.raises(ConnectionError):
            await worker.process_file(**request, queue_attempt=first.attempt, queue_owner="first")

    if interrupt_at == "before_commit":
        tsm.set_failed_if_not_cancelled.remote.assert_awaited_once()
        assert await vectors.query_ids_by_filter("default", filters) == []
        assert (await jobs.get_job(job.id)).status.value == "FAILED"
        return

    tsm.set_failed_if_not_cancelled.remote.assert_not_called()
    if not replacement:
        assert await visible_texts() == set()
        assert len(await vectors.query_ids_by_filter("default", filters)) == 1
    assert not await jobs.settle_job(job_id=job.id, attempt=first.attempt, owner="first", status="FAILED")
    await postgres_store.pool.execute(
        """
        UPDATE jobs SET cancel_requested = true, lease_expires_at = clock_timestamp() - interval '1 second'
        WHERE id = $1
        """,
        job.id,
    )
    assert (await jobs.sweep_queue_jobs()).requeued == 1

    # A replacement submission is allowed to wait, but cannot take the fence
    # or cancel finalization of the already committed revision.
    newer = job.model_copy(update={"id": "newer-queue-publication"})
    await jobs.enqueue(newer, default_quota=-1, replace=True)
    assert (await jobs.get_job(job.id)).status.value == "QUEUED"
    await postgres_store.pool.execute("UPDATE jobs SET available_at = clock_timestamp() WHERE id = $1", job.id)
    [recovered] = await jobs.claim_jobs(lanes=["cpu"], limit=1, owner="recovery", lease_seconds=90)
    assert recovered.id == job.id
    assert recovered.retries_used == int(first.run_alone)
    assert recovered.run_alone
    assert not await jobs.settle_job(job_id=job.id, attempt=first.attempt, owner="first", status="FAILED")
    source.unlink()
    tsm.set_state.remote.return_value = False
    result = await worker.process_file(**request, queue_attempt=recovered.attempt, queue_owner="recovery")

    assert result["stage"] == "catalog_recovered"
    pipeline.run.assert_awaited_once()
    assert await visible_texts() == {"new revision"}
    [published] = await vectors.query_chunks_by_filter("default", {**filters, "external_id": 2**53 + 1})
    assert published["text"] == "new revision"
    assert len(await vectors.query_ids_by_filter("default", filters)) == 1
    assert await catalog.get_pending_queue_vector_cleanups(job_id=job.id, attempt=first.attempt) == []
    assert (await jobs.get_job(job.id)).status.value == "COMPLETED"
    assert (await jobs.sweep_queue_jobs()).requeued == 0

    [newer_claim] = await jobs.claim_jobs(lanes=["cpu"], limit=1, owner="newer", lease_seconds=90)
    assert newer_claim.id == newer.id
    with pytest.raises(FileFenceLostError):
        await worker.process_file(**request, queue_attempt=recovered.attempt, queue_owner="recovery")
    hits = await vectors.search(_embedding(0.2), filters=filters, top_k=10, vector_field=_FIELD)
    assert [hit["text"] for hit in hits] == ["new revision"]
    tsm.set_failed_if_not_cancelled.remote.assert_not_called()
