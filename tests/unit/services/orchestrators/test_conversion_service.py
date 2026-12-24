"""Unit tests for :class:`ConversionService` (Phase 8E)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from services.orchestrators.conversion_service import ConversionService


class FakeSerializer:
    def __init__(self, *, content="  raw\x00 text  "):
        self._content = content
        self.calls: list[tuple[str, dict]] = []
        self.keys: list[str | None] = []

    async def serialize(self, path: str, metadata: dict, *, object_key: str | None = None) -> str:
        self.calls.append((path, metadata))
        self.keys.append(object_key)
        return self._content


class FakeVectorStore:
    def __init__(self, *, rows=None):
        self._rows = rows if rows is not None else []
        self.queries: list[tuple[str, dict]] = []

    async def query_chunks_by_filter(self, collection, filters, output_fields=None):
        self.queries.append((collection, filters))
        return list(self._rows)


class FakeCatalog:
    """The catalog's ``indexed_at`` by ``(partition, file_id)``, as ``get_indexed_documents`` returns it."""

    def __init__(self, indexed: dict) -> None:
        self._indexed = indexed
        self.asked: list[set] = []

    async def get_indexed_documents(self, keys):
        self.asked.append(set(keys))
        return {key: self._indexed[key] for key in keys if key in self._indexed}


def _service(*, serializer=None, store=None, document_repo=None):
    return ConversionService(
        serializer=serializer or FakeSerializer(),
        vector_store=store or FakeVectorStore(),
        collection="chunks",
        document_repo=document_repo,
    )


@pytest.mark.asyncio
async def test_serialize_file_merges_metadata_and_sanitizes():
    ser = FakeSerializer(content="hello\x00world")
    svc = _service(serializer=ser)

    out = await svc.serialize_file(
        file_path="/tmp/x.pdf",
        filename="x.pdf",
        metadata={"author": "a"},
    )

    # null byte stripped by sanitize_extracted_text
    assert "\x00" not in out
    assert "hello" in out and "world" in out
    path, md = ser.calls[0]
    assert path == "/tmp/x.pdf"
    assert md == {"author": "a", "source": "/tmp/x.pdf", "filename": "x.pdf"}
    assert ser.keys == [None]


@pytest.mark.asyncio
async def test_serialize_file_hands_on_the_key_of_the_object_it_reads():
    ser = FakeSerializer()

    await _service(serializer=ser).serialize_file(
        file_path="/tmp/x.pdf", filename="x.pdf", metadata={}, object_key="tmp/abc.pdf"
    )

    assert ser.keys == ["tmp/abc.pdf"]


@pytest.mark.asyncio
async def test_get_chunk_returns_page_content_and_metadata():
    store = FakeVectorStore(
        rows=[
            {
                "text": "chunk body",
                "vector": [0.1],
                "partition": "p1",
                "file_id": "f1",
                "_openrag_indexing_task_id": "t1",
            }
        ]
    )
    svc = _service(store=store)

    chunk = await svc.get_chunk("42")

    assert chunk == {
        "page_content": "chunk body",
        "metadata": {"partition": "p1", "file_id": "f1"},
    }
    # queried Milvus _id as int
    assert store.queries == [("chunks", {"_id": 42})]


@pytest.mark.asyncio
async def test_get_chunk_invalid_id_returns_none_without_query():
    store = FakeVectorStore(rows=[{"text": "x"}])
    svc = _service(store=store)

    assert await svc.get_chunk("not-an-int") is None
    assert store.queries == []


@pytest.mark.asyncio
async def test_get_chunk_missing_returns_none():
    svc = _service(store=FakeVectorStore(rows=[]))
    assert await svc.get_chunk("7") is None


class _Records:
    def __init__(self, records):
        self.records = records

    async def get_file_metadata(self, file_id, partition):
        return self.records.get((partition, file_id))


@pytest.mark.asyncio
async def test_get_file_metadata_reads_the_catalog_row():
    row = {"source": "/data/originals/x.pdf", "filename": "x.pdf"}
    svc = ConversionService(
        serializer=FakeSerializer(),
        vector_store=FakeVectorStore(),
        collection="chunks",
        document_repo=_Records({("p", "f"): row}),
    )

    assert await svc.get_file_metadata("f", "p") == row
    assert await svc.get_file_metadata("missing", "p") is None


@pytest.mark.asyncio
async def test_get_file_metadata_without_a_catalog_is_none():
    assert await _service().get_file_metadata("f", "p") is None


_COMMITTED = datetime(2026, 12, 2, tzinfo=UTC)


def _chunk_row(stamp: datetime | None) -> dict:
    marked = {"_openrag_indexing_task_id": "t1", "indexed_at": stamp.isoformat()} if stamp else {}
    return {"text": "body", "partition": "p1", "file_id": "f1", **marked}


@pytest.mark.asyncio
async def test_get_chunk_of_an_older_version_is_not_found():
    catalog = FakeCatalog({("p1", "f1"): _COMMITTED})
    older = _chunk_row(datetime(2026, 12, 1, tzinfo=UTC))

    assert await _service(store=FakeVectorStore(rows=[older]), document_repo=catalog).get_chunk("42") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("stamp", [_COMMITTED, None], ids=["committed", "unmarked-legacy"])
async def test_get_chunk_of_the_committed_version_or_a_legacy_chunk_is_returned(stamp):
    catalog = FakeCatalog({("p1", "f1"): _COMMITTED})

    chunk = await _service(store=FakeVectorStore(rows=[_chunk_row(stamp)]), document_repo=catalog).get_chunk("42")

    assert chunk is not None
    assert chunk["page_content"] == "body"


@pytest.mark.asyncio
async def test_get_chunk_asks_the_catalog_nothing_for_an_unmarked_chunk():
    catalog = FakeCatalog({("p1", "f1"): _COMMITTED})

    await _service(store=FakeVectorStore(rows=[_chunk_row(None)]), document_repo=catalog).get_chunk("42")

    assert catalog.asked == []


@pytest.mark.asyncio
async def test_get_chunk_without_a_catalog_returns_the_row_as_before():
    older = _chunk_row(datetime(2026, 12, 1, tzinfo=UTC))

    assert await _service(store=FakeVectorStore(rows=[older])).get_chunk("42") is not None
