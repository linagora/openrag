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
    embedder.embed_query.return_value = [_embedding(0.1)]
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


@pytest.mark.asyncio(loop_scope="session")
async def test_orphan_sweep_with_real_stores(dense_only_store, postgres_store):
    """Times round-trip exactly between Milvus and Postgres, so only stale chunks go."""
    from core.models.catalog import DocumentRecord
    from services.storage.orphan_sweep import sweep_partition

    vectors = dense_only_store
    await vectors.initialize(_EMBEDDING_DIM, _FIELD)
    catalog = postgres_store.document_repo
    partition = "sweep_a"
    await postgres_store.partition_repo.create_partition(partition)
    # Microseconds on purpose: a store that rounded them would make current chunks look older.
    current = datetime.now(UTC).replace(microsecond=123456) - timedelta(days=1)
    stale = current - timedelta(days=1)
    for file_id in ("live", "replaced"):
        await catalog.create_document(DocumentRecord(file_id=file_id, partition=partition))
    await catalog.pool.execute("UPDATE files SET indexed_at = $1 WHERE partition_name = $2", current, partition)
    await postgres_store.pool.execute(
        "INSERT INTO jobs (id, status, partition, file_id, lane) VALUES ('running', 'SERIALIZING', $1, 'busy', 'cpu')",
        partition,
    )
    await vectors.upsert(
        [
            _chunk("live", partition, 0.1, document_id="live"),
            _chunk("replaced, current", partition, 0.2, document_id="replaced"),
        ],
        indexed_at=current,
        vector_field=_FIELD,
    )
    await vectors.upsert(
        [
            _chunk("replaced, stale", partition, 0.3, document_id="replaced"),
            _chunk("orphan", partition, 0.4, document_id="orphan"),
            _chunk("busy", partition, 0.5, document_id="busy"),
        ],
        indexed_at=stale,
        vector_field=_FIELD,
    )

    async def texts() -> list[str]:
        rows = await vectors.query_chunks_by_filter("default", {"partition": partition}, output_fields=["text"])
        return sorted(r["text"] for r in rows)

    report = [e async for e in sweep_partition(catalog, vectors, "default", partition, page_size=2)]
    assert report[-1]["orphan_chunks"] == 1
    assert report[-1]["replaced_chunks"] == 1
    assert report[-1]["busy_chunks_skipped"] == 1
    assert report[-1]["deleted_chunks"] == 0
    assert len(await texts()) == 5

    swept = [e async for e in sweep_partition(catalog, vectors, "default", partition, page_size=2, delete=True)]
    assert swept[-1]["deleted_chunks"] == 2
    assert await texts() == ["busy", "live", "replaced, current"]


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
) -> Iterator[MilvusVectorStore]:
    """A real dense-only store (no ``sparse`` field) on a fresh collection.

    Mirrors :func:`hybrid_store` but with ``hybrid_search=False`` so
    ``search()`` exercises the dense dispatch branch end-to-end.
    """
    store = MilvusVectorStore(dense_only_config)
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


class TestQueueAttemptVectors:
    """IDX_03B_SPEC section 4, against a real Milvus: R12e and I3."""

    @pytest.mark.asyncio
    async def test_r12e_only_the_new_attempts_chunks_remain(self, dense_only_store: MilvusVectorStore) -> None:
        from services.workers.stages.store import remove_attempt_vectors, remove_earlier_attempt_vectors

        store = dense_only_store
        await store.initialize(_EMBEDDING_DIM, _FIELD)

        def attempt_chunk(text: str, seed: float, attempt: int) -> Chunk:
            return _chunk(
                text,
                "p1",
                seed,
                document_id="file-1",
                _openrag_indexing_task_id="job-1",
                _openrag_indexing_attempt=attempt,
            )

        # Attempt 1 died after inserting part of its chunks.
        await store.upsert([attempt_chunk("a1", 0.1, 1), attempt_chunk("b1", 0.2, 1)], vector_field=_FIELD)
        # Another job's chunks of the same file must survive every cleanup.
        await store.upsert(
            [_chunk("other", "p1", 0.3, document_id="file-1", _openrag_indexing_task_id="job-0")],
            vector_field=_FIELD,
        )
        common = {"partition": "p1", "file_id": "file-1", "job_id": "job-1"}

        # Attempt 2 starts by removing what earlier attempts left, then writes.
        await remove_earlier_attempt_vectors(store, **common, attempt=2, indexed_by_job=None)
        await store.upsert([attempt_chunk("a2", 0.4, 2), attempt_chunk("b2", 0.5, 2)], vector_field=_FIELD)
        # Attempt 1, cut off but still alive, cleans up its own late insert:
        # never attempt 2's chunks (I3).
        await store.upsert([attempt_chunk("late1", 0.6, 1)], vector_field=_FIELD)
        await remove_attempt_vectors(store, **common, attempt=1)

        rows = await store.query_chunks_by_filter(
            store._collection_name, {"partition": "p1", "file_id": "file-1"}, output_fields=["text"]
        )
        assert sorted(row["text"] for row in rows) == ["a2", "b2", "other"]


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


@pytest.mark.asyncio
async def test_marked_generation_survives_search_and_query(dense_only_store):
    from core.models.chunk import chunk_generation

    store = dense_only_store
    await store.initialize(_EMBEDDING_DIM, _FIELD)
    stamp = datetime(2026, 1, 1, tzinfo=UTC)
    chunk = _chunk("current", "p1", 0.1, document_id="file-1", _openrag_indexing_task_id="job")
    await store.upsert([chunk], indexed_at=stamp, vector_field=_FIELD)
    [hit] = await store.search(_embedding(0.1), top_k=1, vector_field=_FIELD)
    [row] = await store.query_chunks_by_filter(
        store._collection_name, {"partition": "p1", "file_id": "file-1"}, output_fields=["*"]
    )
    assert chunk_generation(hit) == chunk_generation(row) == stamp


@pytest.mark.asyncio(loop_scope="session")
async def test_related_chunks_are_read_past_an_older_version_that_fills_every_window(dense_only_store, postgres_store):
    """The filter that leaves a version out, on a real Milvus: a chunk without ``indexed_at`` must stay."""
    from core.models.catalog import DocumentRecord
    from services.storage.catalog_searcher import CatalogSearcher
    from services.storage.vector_store_searcher import VectorStoreSearcher

    vectors = dense_only_store
    await vectors.initialize(_EMBEDDING_DIM, _FIELD)
    catalog = postgres_store.document_repo
    partition, file_id = "leftovers", 'report "final".pdf'
    await postgres_store.partition_repo.create_partition(partition)
    await catalog.create_document(DocumentRecord(file_id=file_id, partition=partition, relationship_id="thread"))
    current = datetime.now(UTC).replace(microsecond=123456)
    await catalog.pool.execute("UPDATE files SET indexed_at = $1 WHERE partition_name = $2", current, partition)

    def version(name: str, count: int) -> list[Chunk]:
        return [
            _chunk(f"{name} {i}", partition, 0.1, document_id=file_id, _openrag_indexing_task_id=name)
            for i in range(count)
        ]

    await vectors.upsert(version("old", 100), indexed_at=current - timedelta(days=1), vector_field=_FIELD)
    await vectors.upsert(version("new", 5), indexed_at=current, vector_field=_FIELD)
    await vectors.insert_entities(
        [{"file_id": file_id, "partition": partition, "text": "legacy", _FIELD: _embedding(0.4)}]
    )
    searcher = CatalogSearcher(
        VectorStoreSearcher(vectors, AsyncMock(), catalog, "default", vector_field=_FIELD), catalog
    )

    chunks = await searcher.get_related_chunks(partition=partition, relationship_id="thread", limit=10)

    assert sorted(chunk.text for chunk in chunks) == ["legacy", *(f"new {i}" for i in range(5))]
