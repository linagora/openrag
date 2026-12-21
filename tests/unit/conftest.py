"""Shared unit-test fixtures: dependency-free mock implementations of the
core ports so unit tests can exercise services without real infrastructure.

The mocks subclass the actual port ABCs (``core.embeddings.embedder.Embedder``,
``core.vector_stores.vector_store.VectorStore``) so they stay in sync — adding a
new abstract method makes the mock fail to instantiate until it is implemented.
``CatalogStore`` has too many repository accessors to hand-write, so it is
provided as a ``MagicMock`` spec'd against the real class. ``InMemoryObjectStore``
passes the same conformance suite as the real object stores
(``services/storage/test_in_memory_object_store.py``), so a test can rely on it
behaving like them.
"""

from __future__ import annotations

import hashlib
import os
import tempfile
from collections.abc import AsyncIterable, AsyncIterator, Iterable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import Any
from unittest.mock import MagicMock

import pytest
from core.embeddings.embedder import Embedder
from core.ports.catalog_store import CatalogStore
from core.ports.object_store import (
    ByteRange,
    ListedObject,
    ObjectInfo,
    ObjectStore,
    check_listing_prefix,
    validate_metadata,
)
from core.utils.exceptions import ObjectNotFoundError, ObjectStoreError
from core.utils.object_keys import LEGACY, validate_key, validate_suffix
from core.vector_stores.vector_store import VectorStore


class MockEmbedder(Embedder):
    """Deterministic in-memory embedder. Returns fixed-dimension vectors."""

    def __init__(self, dimension: int = 8) -> None:
        self._dimension = dimension
        self.embed_calls: list[list[str]] = []

    async def embed(self, texts: list[str]) -> list[list[float]]:
        self.embed_calls.append(list(texts))
        return [self._vector(t) for t in texts]

    async def embed_single(self, text: str) -> list[float]:
        return self._vector(text)

    @property
    def dimension(self) -> int:
        return self._dimension

    def _vector(self, text: str) -> list[float]:
        # Stable pseudo-embedding derived from the text length so equal inputs
        # yield equal vectors without any external service.
        seed = float(len(text) % 7)
        return [seed + i for i in range(self._dimension)]


class MockVectorStore(VectorStore):
    """In-memory vector store keyed by collection name."""

    def iter_chunk_metadata(self, collection, *, partition, file_ids=None, batch_size=500):
        raise NotImplementedError("This test double does not model reconciliation metadata")

    def __init__(self) -> None:
        self.collections: dict[str, dict[str, Any]] = {}
        self.search_results: list[dict[str, Any]] = []
        # Dense fields ensured on this store, with their dimension. A field
        # absent here models "nothing indexed with that embedder yet".
        self.vector_fields: dict[str, int] = {}
        # Partial writes per field: {field: {chunk_id: vector or None}}.
        self.written_vectors: dict[str, dict[str, list[float] | None]] = {}

    async def upsert(
        self,
        chunks: list[Any],
        collection: str = "default",
        *,
        indexed_at=None,
        vector_field=None,
        protected_metadata=None,
    ) -> int:
        store = self.collections.setdefault(collection, {})
        for chunk in chunks:
            store[getattr(chunk, "id", id(chunk))] = chunk
        return len(chunks)

    async def search(
        self,
        embedding: list[float],
        query_text: str | None = None,
        top_k: int = 10,
        collection: str = "default",
        filters: dict[str, Any] | None = None,
        similarity_threshold: float | None = None,
        vector_field: str | None = None,
    ) -> list[dict[str, Any]]:
        return self.search_results[:top_k]

    async def delete(self, ids: list[str], collection: str = "default") -> int:
        store = self.collections.get(collection, {})
        removed = 0
        for cid in ids:
            if store.pop(cid, None) is not None:
                removed += 1
        return removed

    async def delete_by_filter(self, filters: dict[str, Any]) -> int:
        removed = 0
        for collection in self.collections.values():
            for cid, chunk in list(collection.items()):
                if all(getattr(chunk, key, None) == value for key, value in filters.items()):
                    collection.pop(cid, None)
                    removed += 1
        return removed

    async def ensure_collection(self, name: str, dimension: int, **kwargs: Any) -> None:
        self.collections.setdefault(name, {})

    async def ensure_vector_field(self, field: str, dimension: int) -> bool:
        created = field not in self.vector_fields
        self.vector_fields[field] = dimension
        return created

    async def drop_vector_field(self, field: str) -> bool:
        return self.vector_fields.pop(field, None) is not None

    async def write_vectors(self, field: str, vectors: dict[str, list[float] | None]) -> int:
        self.written_vectors.setdefault(field, {}).update(vectors)
        return len(vectors)

    async def drop_collection(self, name: str) -> None:
        self.collections.pop(name, None)

    async def collection_exists(self, name: str) -> bool:
        return name in self.collections

    async def vector_dimension(self, vector_field: str | None = None) -> int | None:
        if not vector_field:
            return None
        return self.vector_fields.get(vector_field)

    async def query_ids_by_filter(self, collection: str, filters: dict[str, Any]) -> list[str]:
        return list(self.collections.get(collection, {}).keys())

    async def query_chunks_by_filter(
        self,
        collection: str,
        filters: dict[str, Any],
        output_fields: list[str] | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        return []


class InMemoryObjectStore(ObjectStore):
    """An ObjectStore in a dict. ``local_copy`` writes a temporary file, as S3's does."""

    def __init__(self) -> None:
        # key -> (content, sha256, metadata)
        self.objects: dict[str, tuple[bytes, str, dict[str, str]]] = {}
        # key -> when it was last written; a test may set it to age an object.
        self.modified: dict[str, datetime] = {}

    def _get(self, key: str) -> tuple[bytes, str, dict[str, str]]:
        validate_key(key)
        try:
            return self.objects[key]
        except KeyError:
            raise ObjectNotFoundError(f"No object under {key!r}.") from None

    def _store(self, key: str, data: bytes, digest: str, metadata: dict[str, str]) -> None:
        if key.startswith(f"{LEGACY}/"):
            # As on a filesystem, where a path is a file or a directory.
            for other in self.objects:
                if other.startswith(f"{key}/") or key.startswith(f"{other}/"):
                    raise ObjectStoreError(f"{key!r} and {other!r} can't both hold an object.", key=key)
        self.objects[key] = (data, digest, metadata)
        self.modified[key] = datetime.now(UTC)

    def _info(self, key: str) -> ObjectInfo:
        data, digest, metadata = self.objects[key]
        return ObjectInfo(key=key, size=len(data), sha256=digest, metadata=MappingProxyType(dict(metadata)))

    async def put_stream(
        self, key: str, stream: AsyncIterable[bytes], metadata: Mapping[str, str] | None = None
    ) -> ObjectInfo:
        validate_key(key)
        checked = validate_metadata(metadata)
        hasher, parts = hashlib.sha256(), []
        async for chunk in stream:
            hasher.update(chunk)
            parts.append(chunk)
        self._store(key, b"".join(parts), hasher.hexdigest(), checked)
        return self._info(key)

    @asynccontextmanager
    async def open_stream(self, key: str, byte_range: ByteRange | None = None) -> AsyncIterator[AsyncIterator[bytes]]:
        data = self._get(key)[0]
        if byte_range is not None:
            offset, length = byte_range.resolve(len(data))
            data = data[offset : offset + length]

        async def _chunks() -> AsyncIterator[bytes]:
            for start in range(0, len(data), 64 * 1024):
                yield data[start : start + 64 * 1024]

        yield _chunks()

    @asynccontextmanager
    async def local_copy(self, key: str, suffix: str | None = None) -> AsyncIterator[Path]:
        data = self._get(key)[0]
        suffix = PurePosixPath(key).suffix if suffix is None else validate_suffix(suffix)
        fd, name = tempfile.mkstemp(suffix=suffix)
        try:
            with os.fdopen(fd, "wb") as file:
                file.write(data)
            yield Path(name)
        finally:
            Path(name).unlink(missing_ok=True)

    async def stat(self, key: str) -> ObjectInfo:
        self._get(key)
        return self._info(key)

    async def list_objects(self, prefix: str) -> AsyncIterator[ListedObject]:
        check_listing_prefix(prefix)
        for key, (data, _, _) in list(self.objects.items()):
            if key.startswith(f"{prefix}/"):
                yield ListedObject(key, len(data), self.modified[key])

    async def exists(self, key: str) -> bool:
        validate_key(key)
        return key in self.objects

    async def delete(self, key: str) -> None:
        validate_key(key)
        self.objects.pop(key, None)

    async def delete_many(self, keys: Iterable[str]) -> None:
        keys = [validate_key(key) for key in keys]
        for key in keys:
            self.objects.pop(key, None)

    async def copy(self, src: str, dst: str) -> ObjectInfo:
        validate_key(dst)
        data, digest, metadata = self._get(src)
        self._store(dst, data, digest, dict(metadata))
        return self._info(dst)

    async def presign_get(self, key, ttl_seconds, *, content_type=None, content_disposition=None):
        validate_key(key)
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive.")
        return None


@pytest.fixture()
def mock_embedder() -> MockEmbedder:
    return MockEmbedder()


@pytest.fixture()
def mock_vector_store() -> MockVectorStore:
    return MockVectorStore()


@pytest.fixture()
def mock_catalog_store() -> MagicMock:
    """A ``CatalogStore`` whose repository accessors return autospec'd mocks."""
    return MagicMock(spec=CatalogStore)


@pytest.fixture()
def memory_object_store() -> InMemoryObjectStore:
    return InMemoryObjectStore()


def one_page_pdf(padding: int = 8192) -> bytes:
    """A sound one-page PDF reading "Readable text", whose first object is its content stream.

    The stream is padded to *padding* bytes, so a cut inside it leaves no whole
    object: what is left is a PDF header and nothing either library can rebuild.
    The page, the page tree and the catalog come after it, then the xref table.
    """
    content = b"BT /F1 24 Tf 72 720 Td (Readable text) Tj ET\n%" + b"x" * padding + b"\n"
    objects = [
        b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Type /Page /Parent 4 0 R /MediaBox [0 0 612 792] /Contents 1 0 R"
        b" /Resources << /Font << /F1 2 0 R >> >> >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Catalog /Pages 4 0 R >>",
    ]
    out = bytearray(b"%PDF-1.7\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    out += b"trailer\n<< /Size %d /Root 5 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref)
    return bytes(out)


@dataclass(frozen=True)
class PdfSamples:
    """PDFs that open, or not, in pdfium and MuPDF (see ``core.indexing.pdf_integrity``)."""

    #: Opens in both.
    sound: bytes
    #: Cut to its first 4 KiB, inside its first object: opens in neither.
    truncated: bytes
    #: Cut before its xref table and trailer: pdfium refuses it, MuPDF repairs it
    #: and reads the page.
    tail_cut: bytes
    #: Needs a user password: both refuse it without one.
    encrypted: bytes


@pytest.fixture(scope="session")
def pdf_samples() -> PdfSamples:
    import pymupdf

    sound = one_page_pdf()
    with pymupdf.open(stream=sound, filetype="pdf") as doc:
        encrypted = doc.tobytes(encryption=pymupdf.PDF_ENCRYPT_AES_256, user_pw="secret", owner_pw="owner")
    return PdfSamples(
        sound=sound,
        truncated=sound[:4096],
        tail_cut=sound[: sound.index(b"\nxref\n") + 1],
        encrypted=encrypted,
    )


@pytest.fixture(autouse=True)
def _no_process_concurrency_limiter_left_behind():
    """Clear the process's ``ConcurrencyLimiter`` after each test.

    ``use_concurrency_limiter`` installs it process-wide and keeps the first
    one (the worker's ``main`` installs it too): left behind, every later test
    would take its permits from it instead of the Ray actors.
    """
    yield
    import sys

    runtime = sys.modules.get("services.inference.runtime")
    if runtime is not None:
        runtime._concurrency_limiter = None
