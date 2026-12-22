from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, nullcontext
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from core.models.catalog import DocumentStatus
from core.models.chunk import Chunk
from core.models.document import Document, DocumentType, ProcessedDocument, TextBlock
from core.models.stage_progress import StageEventStatus, StageProgressWriteResult
from core.ports.task_state import TaskCompletion, TaskRef, TaskStatePort
from core.utils import object_keys
from core.utils.error_summary import failure_reason_from_exception
from core.utils.exceptions import (
    InferenceConnectionError,
    NoIndexableContentError,
    ObjectNotFoundError,
    ObjectStoreError,
    PipelineError,
)
from core.utils.failure_kind import Failure
from core.vector_stores import VectorWrite
from loguru import logger
from ray.exceptions import ActorUnavailableError
from services.storage.fs_object_store import FsObjectStore
from services.workers.indexer_actor import IndexerWorker, _load_document, delete_uploaded_file
from services.workers.jobs_task_state import JobsTaskState
from services.workers.pipeline_builder import (
    REPLACE_OLD_CHUNK_COLLECTION_ROW_KEY,
    REPLACE_OLD_CHUNK_IDS_ROW_KEY,
    build_indexing_pipeline,
)
from services.workers.ray_task_state import RayTaskState
from services.workers.stages.store import INDEXING_ATTEMPT_METADATA_KEY, INDEXING_TASK_ID_METADATA_KEY

# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _keep_unit_file_reads_inside_the_test_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests cover indexing behavior, not executor scheduling.

    Keeping temporary-file reads on the test loop avoids depending on the
    process-wide asyncio executor's filesystem behavior or shutdown.
    """

    async def _run_inline(function, /, *args, **kwargs):
        return function(*args, **kwargs)

    monkeypatch.setattr("services.workers.indexer_actor.asyncio.to_thread", _run_inline)


class FakeParser:
    def __init__(self, processed: ProcessedDocument) -> None:
        self.processed = processed
        self.calls: list[Document] = []

    async def parse(self, document: Document) -> ProcessedDocument:
        self.calls.append(document)
        return self.processed

    def supported_types(self) -> list[str]:
        return [DocumentType.TEXT.value]


class FakeChunker:
    def __init__(self, chunks: list[Chunk]) -> None:
        self.chunks = chunks

    def chunk(self, document: ProcessedDocument, partition: str = "default") -> list[Chunk]:
        return self.chunks


class FakeEmbedder:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    async def embed(self, texts: list[str]) -> list[list[float]]:
        self.calls.append(texts)
        return [[1.0] for _ in texts]

    # Provenance surface (#762 E) — what gets recorded on the catalog row as
    # having produced this file's vectors.
    @property
    def dimension(self) -> int:
        return 1

    @property
    def model_name(self) -> str:
        return "fake-embed-v1"

    @property
    def endpoint(self) -> str:
        return "http://fake:8000/v1"


#: What FakeEmbedder above is expected to leave on the stored snapshot. The
#: reference is the dispatched ``embedder_name`` (absent in these tests, so the
#: ``default`` alias); the model/endpoint/dimension are what it resolved to.
_PROVENANCE = {
    "embedder": "default",
    "embedder_model_name": "fake-embed-v1",
    "embedder_endpoint": "http://fake:8000/v1",
    "embedder_dimension": 1,
    # This harness wires no vector-field resolver.
    "embedder_vector_field": None,
}


class FakeVectorStore:
    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.ensure_calls: list[tuple[str, int]] = []
        self.deleted_filters: list[dict[str, Any]] = []
        self.deleted_ids: list[tuple[list[str], str]] = []

    async def upsert(
        self,
        chunks: list[Chunk],
        collection: str = "default",
        *,
        indexed_at=None,
        vector_field=None,
        protected_metadata=None,
        write_guard=None,
    ) -> int:
        # Around the request, as the real store does.
        async with nullcontext(VectorWrite()) if write_guard is None else write_guard(120.0) as write:
            self.calls.append((chunks, collection, indexed_at))
            write.settled = True
        return len(chunks)

    async def ensure_collection(self, name: str, dimension: int, **kwargs: Any) -> None:
        self.ensure_calls.append((name, dimension))

    async def collection_exists(self, name: str) -> bool:
        return True

    async def delete_by_filter(self, filters: dict[str, Any]) -> int:
        self.deleted_filters.append(dict(filters))
        return 1

    async def delete(self, ids: list[str], collection: str = "default") -> int:
        self.deleted_ids.append((list(ids), collection))
        return len(ids)


def _fake_tsm() -> MagicMock:
    """Task-state-manager mock whose .remote() methods return awaitables."""
    tsm = MagicMock()
    tsm.set_state = MagicMock()
    tsm.set_state.remote = AsyncMock(return_value=None)
    tsm.set_failed_if_not_cancelled = MagicMock()
    tsm.set_failed_if_not_cancelled.remote = AsyncMock(return_value=True)
    tsm.set_degraded_stages = MagicMock()
    tsm.set_degraded_stages.remote = AsyncMock(return_value=True)
    tsm.complete_with_degraded_stages = MagicMock()
    tsm.complete_with_degraded_stages.remote = AsyncMock(return_value="completed")
    return tsm


def _make_pipeline(processed: ProcessedDocument, chunks: list[Chunk]) -> Any:
    return build_indexing_pipeline(
        parser=FakeParser(processed),
        chunker=FakeChunker(chunks),
        embedder=FakeEmbedder(),
        vector_store=FakeVectorStore(),
    )


class FakeDocumentRepo:
    @staticmethod
    def _check_token(kwargs):
        if kwargs.get("queue_attempt") is not None or kwargs.get("queue_owner") is not None:
            assert kwargs["queue_attempt"] > 0 and kwargs["queue_owner"] and kwargs["fence_holder_id"]

    def __init__(self) -> None:
        self.add_calls: list[dict[str, Any]] = []
        self.update_calls: list[dict[str, Any]] = []
        #: ``indexed_at`` by ``(partition, file_id)``, for recovery after a failed write.
        self.recorded: dict[tuple[str, str], Any] = {}

    async def catalog_write_landed(self, partition, file_id, holder_id, indexed_at):
        # The Postgres contract: without a holder or a stamp the read can't prove
        # the write, so it answers None ("cleanup cannot be proven safe").
        if holder_id is None or indexed_at is None:
            return None
        return (partition, file_id) in self.recorded and self.recorded[partition, file_id] == indexed_at

    async def add_file_to_partition(self, **kwargs: Any) -> bool:
        self._check_token(kwargs)
        self.add_calls.append(kwargs)
        return True

    async def update_file_in_partition(self, **kwargs: Any) -> bool:
        self._check_token(kwargs)
        self.update_calls.append(kwargs)
        return True


class FakeTopicTagRepo:
    def __init__(self) -> None:
        self.deleted: list[tuple[str, str]] = []
        self.inserted: list[list[dict[str, str]]] = []
        self.queue_replaced: list[tuple[str, str, list[str], dict[str, Any]]] = []
        self.attempt_holds_job = True

    async def delete_by_document(self, document_id: str, partition: str) -> int:
        self.deleted.append((document_id, partition))
        return 0

    async def bulk_insert(self, tags: list[dict]) -> int:
        self.inserted.append(tags)
        return len(tags)

    async def replace_for_queue_attempt(self, document_id: str, partition: str, tags: list[str], **token: Any) -> bool:
        self.queue_replaced.append((document_id, partition, tags, token))
        return self.attempt_holds_job


# ---------------------------------------------------------------------------
# Tests — _load_document helper
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_load_document_reads_bytes_and_detects_type_from_original_filename(tmp_path: Path) -> None:
    p = tmp_path / "upload-without-extension"
    p.write_bytes(b"%PDF-1.4")
    doc = await _load_document(
        str(p),
        {"file_id": "fid-1", "filename": "safe-name", "original_filename": "report.pdf"},
        "tenant-a",
    )

    assert doc.raw_bytes == b"%PDF-1.4"
    assert doc.content_type == DocumentType.PDF
    assert doc.partition == "tenant-a"
    assert doc.filename == "report.pdf"
    # Document.id must be the file_id (not a random uuid): the chunker derives
    # Chunk.document_id / file_id from ProcessedDocument.document_id == document.id.
    assert doc.id == "fid-1"


@pytest.mark.asyncio
async def test_load_document_carries_the_uploads_own_path(tmp_path: Path) -> None:
    """#911: path-based parsers hand this across the actor boundary, so it must
    be the shared-volume upload rather than a node-local temp copy."""
    p = tmp_path / "1713700000000_a1b2_report.pdf"
    p.write_bytes(b"%PDF-1.4")

    doc = await _load_document(
        str(p),
        {"file_id": "fid-1", "filename": "report.pdf", "original_filename": "report.pdf"},
        "tenant-a",
    )

    assert doc.source_path == str(p)
    # The extension has to survive, or as_temporary_file rejects the path as a
    # suffix mismatch and silently falls back to writing the bytes out again.
    assert Path(doc.source_path).suffix == ".pdf"
    assert doc.object_key is None


@pytest.mark.asyncio
async def test_load_document_carries_the_key_a_parser_pool_reads(tmp_path: Path) -> None:
    p = tmp_path / "copy.pdf"
    p.write_bytes(b"%PDF-1.4")

    doc = await _load_document(str(p), {"file_id": "fid-1"}, "tenant-a", object_key="originals/x.pdf")

    assert doc.pooled_file(doc.source_path).key == "originals/x.pdf"


@pytest.mark.asyncio
async def test_load_document_requires_file_id(tmp_path: Path) -> None:
    p = tmp_path / "note.txt"
    p.write_bytes(b"hi")

    # file_id is force-set upstream by IndexingService._build_metadata; if it is
    # ever missing we fail loudly rather than persist chunks under a bad id.
    with pytest.raises(ValueError, match="file_id"):
        await _load_document(str(p), {}, "p")


@pytest.mark.asyncio
async def test_load_document_does_not_leak_internal_keys_into_metadata(tmp_path: Path) -> None:
    p = tmp_path / "note.txt"
    p.write_bytes(b"hi")

    doc = await _load_document(str(p), {"file_id": "fid", "source": "note.txt"}, "p")

    # indexation_config reaches the pipeline via row["indexation_config"], never
    # the document metadata, so it cannot leak into chunk metadata.
    assert doc.metadata == {"file_id": "fid", "source": "note.txt"}
    assert all(not key.startswith("_openrag") for key in doc.metadata)


@pytest.mark.asyncio
async def test_load_document_falls_back_to_stored_path_name(tmp_path: Path) -> None:
    p = tmp_path / "audio.flac"
    p.write_bytes(b"flac")

    doc = await _load_document(str(p), {"file_id": "fid"}, "p")

    assert doc.filename == "audio.flac"
    assert doc.content_type == DocumentType.AUDIO


# ---------------------------------------------------------------------------
# Tests — IndexerWorker.process_file
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_process_file_success_completes_atomically_and_returns_count(tmp_path: Path) -> None:
    path = tmp_path / "doc.txt"
    path.write_bytes(b"content")
    processed = ProcessedDocument(document_id="d1", text_blocks=[TextBlock(text="content")])
    chunks = [Chunk(id="c1", text="content", partition="p")]
    pipeline = _make_pipeline(processed, chunks)
    tsm = _fake_tsm()

    worker = IndexerWorker(pipeline=pipeline, task_state=RayTaskState(tsm))
    result = await worker.process_file(
        task_id="t1",
        path=str(path),
        metadata={"file_id": "f1"},
        partition="p",
    )

    assert result["stored_count"] == 1
    assert result["stage"] == "stored"
    state_calls = [call.args for call in tsm.set_state.remote.call_args_list]
    assert ("t1", "SERIALIZING") in state_calls
    assert ("t1", "COMPLETED") not in state_calls
    tsm.complete_with_degraded_stages.remote.assert_awaited_once_with("t1", [])
    tsm.set_failed_if_not_cancelled.remote.assert_not_called()
    tsm.set_degraded_stages.remote.assert_not_called()


@pytest.mark.asyncio
async def test_process_file_stops_when_task_was_cancelled_before_start(tmp_path: Path) -> None:
    path = tmp_path / "doc.txt"
    path.write_bytes(b"content")
    pipeline = AsyncMock()
    tsm = _fake_tsm()
    tsm.set_state.remote.return_value = False

    worker = IndexerWorker(pipeline=pipeline, task_state=RayTaskState(tsm))

    with pytest.raises(RuntimeError, match="cancelled before indexing started"):
        await worker.process_file(
            task_id="t1",
            path=str(path),
            metadata={"file_id": "f1"},
            partition="p",
        )

    pipeline.run.assert_not_called()
    tsm.set_failed_if_not_cancelled.remote.assert_not_called()


@pytest.mark.asyncio
async def test_process_file_retries_state_write_during_actor_reconstruction(tmp_path: Path) -> None:
    path = tmp_path / "doc.txt"
    path.write_bytes(b"content")
    processed = ProcessedDocument(document_id="d1", text_blocks=[TextBlock(text="content")])
    pipeline = _make_pipeline(processed, [Chunk(id="c1", text="content", partition="p")])
    tsm = _fake_tsm()
    tsm.set_state.remote.side_effect = [
        ActorUnavailableError("actor is restarting", actor_id=None),
        None,
        None,
    ]

    worker = IndexerWorker(pipeline=pipeline, task_state=RayTaskState(tsm))
    result = await worker.process_file(
        task_id="t1",
        path=str(path),
        metadata={"file_id": "f1"},
        partition="p",
    )

    assert result["stored_count"] == 1
    assert tsm.set_state.remote.await_count == 2
    tsm.complete_with_degraded_stages.remote.assert_awaited_once_with("t1", [])


@pytest.mark.asyncio
async def test_process_file_passes_task_id_to_pipeline_row(tmp_path: Path) -> None:
    path = tmp_path / "doc.txt"
    path.write_bytes(b"content")
    captured: dict[str, Any] = {}

    class RecordingPipeline:
        async def run(self, row: dict[str, Any]) -> dict[str, Any]:
            captured.update(row)
            row["stored_count"] = 1
            row["stage"] = "stored"
            return row

    tsm = _fake_tsm()
    worker = IndexerWorker(pipeline=RecordingPipeline(), task_state=RayTaskState(tsm))

    await worker.process_file(
        task_id="t1",
        path=str(path),
        metadata={"file_id": "f1"},
        partition="p",
    )

    assert captured["task_id"] == "t1"


class _ReadingPipeline:
    """Records what the pipeline sees of the upload while it runs; raises if told to."""

    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.source_path: str | None = None
        self.content: bytes | None = None
        self.raw_bytes: bytes | None = None

    async def run(self, row: dict[str, Any]) -> dict[str, Any]:
        document = row["document"]
        self.source_path = document.source_path
        self.content = Path(document.source_path).read_bytes()
        self.raw_bytes = document.raw_bytes
        self.pooled = document.pooled_file(document.source_path)
        if self.error is not None:
            raise self.error
        row["stored_count"] = 1
        row["stage"] = "stored"
        return row


async def _stored_upload(store, data: bytes = b"%PDF-1.4 body") -> str:
    key = object_keys.original_key("p", "f1", object_keys.new_upload_id(), ".pdf")
    await store.put_bytes(key, data)
    return store.source_for(key)


@pytest.mark.asyncio
async def test_process_file_reads_the_upload_through_its_store_for_the_whole_run(memory_object_store) -> None:
    source = await _stored_upload(memory_object_store)
    pipeline = _ReadingPipeline()
    worker = IndexerWorker(pipeline=pipeline, task_state=RayTaskState(_fake_tsm()), upload_store=memory_object_store)

    await worker.process_file(task_id="t1", path=source, metadata={"file_id": "f1", "filename": "a.pdf"}, partition="p")

    # A local copy, read while the pipeline ran, gone once it is done.
    assert pipeline.content == pipeline.raw_bytes == b"%PDF-1.4 body"
    assert pipeline.source_path != source and pipeline.source_path.endswith(".pdf")
    assert not Path(pipeline.source_path).exists()
    # A parser pool on another node is handed the key, and reads the object there.
    assert pipeline.pooled.key == memory_object_store.key_for_source(source)


@pytest.mark.asyncio
async def test_a_failed_run_releases_the_uploads_local_copy(memory_object_store) -> None:
    source = await _stored_upload(memory_object_store)
    pipeline = _ReadingPipeline(error=RuntimeError("parser exploded"))
    worker = IndexerWorker(pipeline=pipeline, task_state=RayTaskState(_fake_tsm()), upload_store=memory_object_store)

    with pytest.raises(RuntimeError, match="parser exploded"):
        await worker.process_file(
            task_id="t1", path=source, metadata={"file_id": "f1", "filename": "a.pdf"}, partition="p"
        )

    assert pipeline.content == b"%PDF-1.4 body"
    assert not Path(pipeline.source_path).exists()


@pytest.mark.asyncio
async def test_a_missing_upload_fails_the_task_before_the_pipeline_runs(memory_object_store) -> None:
    key = object_keys.original_key("p", "f1", object_keys.new_upload_id(), ".pdf")
    pipeline = _ReadingPipeline()
    tsm = _fake_tsm()
    worker = IndexerWorker(pipeline=pipeline, task_state=RayTaskState(tsm), upload_store=memory_object_store)

    with pytest.raises(ObjectNotFoundError):
        await worker.process_file(
            task_id="t1",
            path=memory_object_store.source_for(key),
            metadata={"file_id": "f1", "filename": "a.pdf"},
            partition="p",
        )

    assert pipeline.source_path is None
    tsm.set_failed_if_not_cancelled.remote.assert_called_once()


@pytest.mark.asyncio
async def test_on_the_filesystem_the_pipeline_reads_the_stored_file_itself(tmp_path: Path) -> None:
    store = FsObjectStore(tmp_path / "data")
    source = await _stored_upload(store)
    pipeline = _ReadingPipeline()
    worker = IndexerWorker(pipeline=pipeline, task_state=RayTaskState(_fake_tsm()), upload_store=store)

    await worker.process_file(task_id="t1", path=source, metadata={"file_id": "f1", "filename": "a.pdf"}, partition="p")

    # No copy: the path handed to parsers on other nodes is the shared file.
    assert pipeline.source_path == source
    assert Path(source).read_bytes() == b"%PDF-1.4 body"


@pytest.mark.asyncio
async def test_the_upload_is_read_by_its_key_wherever_its_source_points(tmp_path: Path) -> None:
    # A worker whose DATA_DIR resolves elsewhere than the API's: the source
    # names no file it keeps, the key does.
    store = FsObjectStore(tmp_path / "data")
    key = object_keys.original_key("p", "f1", object_keys.new_upload_id(), ".pdf")
    await store.put_bytes(key, b"%PDF-1.4 body")
    pipeline = _ReadingPipeline()
    worker = IndexerWorker(pipeline=pipeline, task_state=RayTaskState(_fake_tsm()), upload_store=store)

    await worker.process_file(
        task_id="t1",
        path=f"/api/mount/{key}",
        object_key=key,
        metadata={"file_id": "f1", "filename": "a.pdf"},
        partition="p",
    )

    assert pipeline.source_path == store.source_for(key)
    assert pipeline.content == b"%PDF-1.4 body"


@pytest.mark.asyncio
async def test_a_source_the_store_does_not_keep_is_read_where_it_is(tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere" / "a.pdf"
    elsewhere.parent.mkdir()
    elsewhere.write_bytes(b"%PDF old")
    pipeline = _ReadingPipeline()
    worker = IndexerWorker(
        pipeline=pipeline, task_state=RayTaskState(_fake_tsm()), upload_store=FsObjectStore(tmp_path / "data")
    )

    await worker.process_file(
        task_id="t1", path=str(elsewhere), metadata={"file_id": "f1", "filename": "a.pdf"}, partition="p"
    )

    assert pipeline.source_path == str(elsewhere)
    assert elsewhere.read_bytes() == b"%PDF old"


@pytest.mark.asyncio
async def test_delete_uploaded_file_deletes_through_the_store(memory_object_store) -> None:
    key = await _stored_upload(memory_object_store)
    log = MagicMock()

    await delete_uploaded_file(memory_object_store, key, log)

    assert memory_object_store.objects == {}
    log.warning.assert_not_called()


@pytest.mark.asyncio
async def test_delete_uploaded_file_logs_a_failed_delete(memory_object_store) -> None:
    key = await _stored_upload(memory_object_store)
    memory_object_store.delete = AsyncMock(side_effect=ObjectStoreError("Could not delete."))
    log = MagicMock()

    await delete_uploaded_file(memory_object_store, key, log)

    log.warning.assert_called_once()


@pytest.mark.asyncio
async def test_process_file_pipeline_failure_sets_failed_and_reraises(tmp_path: Path) -> None:
    path = tmp_path / "bad.txt"
    path.write_bytes(b"x")

    class BrokenParser:
        async def parse(self, document: Document) -> ProcessedDocument:
            raise RuntimeError("parser exploded")

        def supported_types(self) -> list[str]:
            return [DocumentType.TEXT.value]

    pipeline = build_indexing_pipeline(
        parser=BrokenParser(),
        chunker=FakeChunker([]),
        embedder=FakeEmbedder(),
        vector_store=FakeVectorStore(),
    )
    tsm = _fake_tsm()
    worker = IndexerWorker(pipeline=pipeline, task_state=RayTaskState(tsm))

    with pytest.raises(RuntimeError, match="parser exploded"):
        await worker.process_file(
            task_id="t2",
            path=str(path),
            metadata={"file_id": "f1"},
            partition="p",
        )

    tsm.set_state.remote.assert_called_once_with("t2", "SERIALIZING")
    tsm.set_failed_if_not_cancelled.remote.assert_called_once()
    call_args = tsm.set_failed_if_not_cancelled.remote.call_args
    assert call_args.args[0] == "t2"
    assert "parser exploded" in call_args.args[1]


@pytest.mark.asyncio
async def test_process_file_signals_the_failure_report_after_cleanup_and_before_submitting_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The vector cleanup writes, so the lease must still be able to stop it; only the report outlives it."""
    path = tmp_path / "bad.txt"
    path.write_bytes(b"x")
    steps: list[str] = []
    monkeypatch.setattr(
        "services.workers.indexer_actor._cleanup_indexed_vectors",
        AsyncMock(side_effect=lambda **_k: steps.append("cleanup")),
    )
    tsm = _fake_tsm()
    tsm.set_failed_if_not_cancelled.remote = AsyncMock(side_effect=lambda *_a: steps.append("report") or True)
    worker = IndexerWorker(pipeline=_StoreFailedPipeline(), task_state=RayTaskState(tsm))

    with pytest.raises(RuntimeError, match="boom"):
        await worker.process_file(
            task_id="t2",
            path=str(path),
            metadata={"file_id": "f1"},
            partition="p",
            on_failure_report=lambda: steps.append("signal"),
        )

    assert steps == ["cleanup", "signal", "report"]


@pytest.mark.asyncio
async def test_process_file_captures_reason_when_task_state_actor_supports_it(tmp_path: Path) -> None:
    path = tmp_path / "bad.txt"
    path.write_bytes(b"x")

    class BrokenParser:
        async def parse(self, document: Document) -> ProcessedDocument:
            raise RuntimeError("parser exploded\n<html>\n</html>")

        def supported_types(self) -> list[str]:
            return [DocumentType.TEXT.value]

    pipeline = build_indexing_pipeline(
        parser=BrokenParser(),
        chunker=FakeChunker([]),
        embedder=FakeEmbedder(),
        vector_store=FakeVectorStore(),
    )
    tsm = _fake_tsm()
    tsm._ray_actor_method_names = {
        "set_failed_if_not_cancelled",
        "set_failed_with_reason_if_not_cancelled",
    }
    tsm.set_failed_with_reason_if_not_cancelled = MagicMock()
    tsm.set_failed_with_reason_if_not_cancelled.remote = AsyncMock(return_value=True)
    worker = IndexerWorker(pipeline=pipeline, task_state=RayTaskState(tsm))

    with pytest.raises(RuntimeError, match="parser exploded"):
        await worker.process_file(
            task_id="t2",
            path=str(path),
            metadata={"file_id": "f1"},
            partition="p",
        )

    failure = tsm.set_failed_with_reason_if_not_cancelled.remote.await_args.args
    assert failure[0] == "t2"
    assert "parser exploded" in failure[1]
    assert failure[2] == "RuntimeError: parser exploded"
    tsm.set_failed_if_not_cancelled.remote.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("filename", "raw_bytes"),
    [("empty.txt", b""), ("scan.pdf", b"%PDF-1.4")],
)
async def test_process_file_fails_when_no_chunks_are_produced(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    filename: str,
    raw_bytes: bytes,
) -> None:
    path = tmp_path / filename
    path.write_bytes(raw_bytes)
    processed = ProcessedDocument(document_id="d1", text_blocks=[])
    repo = FakeDocumentRepo()
    tsm = _fake_tsm()
    callback = AsyncMock()
    monkeypatch.setattr("services.workers.indexer_actor.send_indexing_callback", callback)
    worker = IndexerWorker(
        pipeline=_make_pipeline(processed, []),
        task_state=RayTaskState(tsm),
        document_repo=repo,
    )
    metadata = {"file_id": "f-empty"}

    with pytest.raises(NoIndexableContentError, match="No indexable content was extracted") as exc_info:
        await worker.process_file(
            task_id="t-empty",
            path=str(path),
            metadata=metadata,
            partition="p",
            callback_url="https://cozy.example.com/callback",
        )

    assert exc_info.value.code == "NO_INDEXABLE_CONTENT"
    assert exc_info.value.status_code == 422
    assert isinstance(exc_info.value, PipelineError)

    assert repo.add_calls == []
    assert repo.update_calls == []
    completed_calls = [call for call in tsm.set_state.remote.call_args_list if call.args == ("t-empty", "COMPLETED")]
    assert completed_calls == []
    failure = tsm.set_failed_if_not_cancelled.remote.await_args.args
    assert failure[0] == "t-empty"
    assert "No indexable content was extracted" in failure[1]
    callback.assert_awaited_once_with(
        "https://cozy.example.com/callback",
        "p",
        "f-empty",
        "error",
        metadata,
        callback_token=None,
        failure=Failure("fatal", "no_indexable_content", retryable=False),
    )


@pytest.mark.asyncio
async def test_process_file_zero_chunk_replacement_keeps_existing_catalog_and_vectors(tmp_path: Path) -> None:
    path = tmp_path / "empty.txt"
    path.write_bytes(b"")

    class EmptyReplacementPipeline:
        async def run(self, row: dict[str, Any]) -> dict[str, Any]:
            row["stored_count"] = 0
            row["stage"] = "stored"
            row[REPLACE_OLD_CHUNK_COLLECTION_ROW_KEY] = "default"
            row[REPLACE_OLD_CHUNK_IDS_ROW_KEY] = ["old-1"]
            return row

    repo = FakeDocumentRepo()
    vector_store = FakeVectorStore()
    worker = IndexerWorker(
        pipeline=EmptyReplacementPipeline(),
        task_state=RayTaskState(_fake_tsm()),
        document_repo=repo,
        vector_store=vector_store,
    )

    with pytest.raises(NoIndexableContentError, match="No indexable content was extracted"):
        await worker.process_file(
            task_id="t-replace-empty",
            path=str(path),
            metadata={"file_id": "f1"},
            partition="p",
            replace=True,
        )

    assert repo.update_calls == []
    assert vector_store.deleted_ids == []
    assert vector_store.deleted_filters == []


class _StoresNothingPipeline:
    async def run(self, row: dict[str, Any]) -> dict[str, Any]:
        row["stored_count"] = 0
        row["stage"] = "stored"
        return row


class _ExplodingPipeline:
    async def run(self, row: dict[str, Any]) -> dict[str, Any]:
        raise RuntimeError("boom")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("pipeline", "expected_exc", "expected_level"),
    [
        # A 4xx OpenRAGError is a user/content outcome, not an operator alert.
        (_StoresNothingPipeline(), NoIndexableContentError, "WARNING"),
        (_ExplodingPipeline(), RuntimeError, "ERROR"),
    ],
    ids=["no-indexable-content-warns", "unexpected-error-errors"],
)
async def test_process_file_failure_logs_reason_with_task_context(
    tmp_path: Path, pipeline: Any, expected_exc: type[Exception], expected_level: str
) -> None:
    """#1296: a failed indexing task must leave one log line carrying its reason."""
    path = tmp_path / "doc.txt"
    path.write_bytes(b"content")
    worker = IndexerWorker(pipeline=pipeline, task_state=RayTaskState(_fake_tsm()))

    records: list[Any] = []
    sink = logger.add(lambda message: records.append(message.record), level="WARNING")
    try:
        with pytest.raises(expected_exc) as exc_info:
            await worker.process_file(
                task_id="t-log",
                path=str(path),
                metadata={"file_id": "f-log"},
                partition="p-log",
            )
    finally:
        logger.remove(sink)

    reason = failure_reason_from_exception(exc_info.value)
    failure_logs = [r for r in records if r["extra"].get("task_id") == "t-log"]
    assert len(failure_logs) == 1, [r["message"] for r in records]
    record = failure_logs[0]
    assert record["level"].name == expected_level
    assert record["extra"]["file_id"] == "f-log"
    assert record["extra"]["partition"] == "p-log"
    assert record["extra"]["error_reason"] == reason


class _StoreFailedPipeline:
    """Fails with vectors possibly written, so the failure branch runs the cleanup."""

    async def run(self, row: dict[str, Any]) -> dict[str, Any]:
        row["stage"] = "store_failed"
        raise RuntimeError("boom")


FAILED_LINE = "File indexing failed."
INTERRUPTED_LINE = "Indexing error interrupted by a cancellation."


async def _logs_of_failing_file(
    worker: IndexerWorker, tmp_path: Path, *, raises: type[BaseException] = RuntimeError, match: str | None = "boom"
) -> list[tuple[str, str]]:
    """Run a failing file; return its (message, logged exception) warnings and errors."""
    path = tmp_path / "doc.txt"
    path.write_bytes(b"content")
    records: list[Any] = []
    sink = logger.add(lambda message: records.append(message.record), level="WARNING")
    try:
        with pytest.raises(raises, match=match):
            await worker.process_file(
                task_id="t",
                path=str(path),
                metadata={"file_id": "f"},
                partition="p",
                callback_url="https://cozy.example.com/callback",
            )
    finally:
        logger.remove(sink)
    return [(r["message"], str(r["exception"].value)) for r in records if r["extra"].get("task_id") == "t"]


@pytest.mark.asyncio
async def test_process_file_logs_no_failure_for_a_task_already_cancelled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """cancel_task marks CANCELLED before ray.cancel: an error in between is not a failure."""
    callback = AsyncMock()
    monkeypatch.setattr("services.workers.indexer_actor.send_indexing_callback", callback)
    tsm = _fake_tsm()
    tsm.set_failed_if_not_cancelled.remote = AsyncMock(return_value=False)

    logs = await _logs_of_failing_file(
        IndexerWorker(pipeline=_ExplodingPipeline(), task_state=RayTaskState(tsm)), tmp_path
    )

    assert logs == []
    callback.assert_not_awaited()


@pytest.mark.asyncio
async def test_process_file_logs_once_when_the_failure_transition_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unreachable task state counts as failed: logged and notified, with the original error."""
    callback = AsyncMock()
    monkeypatch.setattr("services.workers.indexer_actor.send_indexing_callback", callback)
    tsm = _fake_tsm()
    tsm.set_failed_if_not_cancelled.remote = AsyncMock(side_effect=RuntimeError("tsm down"))

    logs = await _logs_of_failing_file(
        IndexerWorker(pipeline=_ExplodingPipeline(), task_state=RayTaskState(tsm)), tmp_path
    )

    assert logs == [(FAILED_LINE, "boom")]
    callback.assert_awaited_once()


@pytest.mark.asyncio
async def test_process_file_logs_the_original_failure_when_cleanup_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The transition never runs here, so nothing later could report the failure."""
    callback = AsyncMock()
    monkeypatch.setattr("services.workers.indexer_actor.send_indexing_callback", callback)
    monkeypatch.setattr(
        "services.workers.indexer_actor._cleanup_indexed_vectors",
        AsyncMock(side_effect=RuntimeError("cleanup down")),
    )
    tsm = _fake_tsm()

    logs = await _logs_of_failing_file(
        IndexerWorker(pipeline=_StoreFailedPipeline(), task_state=RayTaskState(tsm)), tmp_path, match="cleanup down"
    )

    assert logs == [(FAILED_LINE, "boom")]
    tsm.set_failed_if_not_cancelled.remote.assert_not_called()
    callback.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupted_step", ["cleanup", "transition"])
async def test_process_file_keeps_the_reason_when_a_cancellation_interrupts_the_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interrupted_step: str
) -> None:
    """Not a failure line (the task may end cancelled), yet a lost lease must not erase the reason."""
    callback = AsyncMock()
    monkeypatch.setattr("services.workers.indexer_actor.send_indexing_callback", callback)
    tsm = _fake_tsm()
    if interrupted_step == "cleanup":
        monkeypatch.setattr(
            "services.workers.indexer_actor._cleanup_indexed_vectors",
            AsyncMock(side_effect=asyncio.CancelledError()),
        )
    else:
        monkeypatch.setattr("services.workers.ray_utils.ray.cancel", lambda *_a, **_k: None)
        tsm.set_failed_if_not_cancelled.remote = AsyncMock(side_effect=asyncio.CancelledError())

    logs = await _logs_of_failing_file(
        IndexerWorker(pipeline=_StoreFailedPipeline(), task_state=RayTaskState(tsm)),
        tmp_path,
        raises=asyncio.CancelledError,
        match=None,
    )

    assert logs == [(INTERRUPTED_LINE, "boom")]
    callback.assert_not_awaited()


@pytest.mark.asyncio
async def test_process_file_logs_before_the_callback_a_cancellation_can_interrupt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "services.workers.indexer_actor.send_indexing_callback",
        AsyncMock(side_effect=asyncio.CancelledError()),
    )

    logs = await _logs_of_failing_file(
        IndexerWorker(pipeline=_ExplodingPipeline(), task_state=RayTaskState(_fake_tsm())),
        tmp_path,
        raises=asyncio.CancelledError,
        match=None,
    )

    assert logs == [(FAILED_LINE, "boom")]


@pytest.mark.asyncio
async def test_process_file_missing_path_raises_and_sets_failed() -> None:
    processed = ProcessedDocument(document_id="d1", text_blocks=[TextBlock(text="x")])
    pipeline = _make_pipeline(processed, [Chunk(id="c1", text="x")])
    tsm = _fake_tsm()
    worker = IndexerWorker(pipeline=pipeline, task_state=RayTaskState(tsm))

    with pytest.raises(FileNotFoundError):
        await worker.process_file(
            task_id="t3",
            path="/nonexistent/file.txt",
            metadata={"file_id": "f1"},
            partition="p",
        )

    tsm.set_failed_if_not_cancelled.remote.assert_called_once()


@pytest.mark.asyncio
async def test_process_file_passes_partition_and_filename_to_row(tmp_path: Path) -> None:
    path = tmp_path / "note.txt"
    path.write_bytes(b"hello")

    seen_partitions: list[str] = []
    seen_documents: list[Document] = []

    class TrackingChunker:
        def chunk(self, document: ProcessedDocument, partition: str = "default") -> list[Chunk]:
            seen_partitions.append(partition)
            return [Chunk(id="c1", text="hello", partition=partition)]

    class TrackingParser:
        async def parse(self, document: Document) -> ProcessedDocument:
            seen_documents.append(document)
            return ProcessedDocument(document_id="d1", text_blocks=[TextBlock(text="hello")])

        def supported_types(self) -> list[str]:
            return [DocumentType.TEXT.value]

    pipeline = build_indexing_pipeline(
        parser=TrackingParser(),
        chunker=TrackingChunker(),
        embedder=FakeEmbedder(),
        vector_store=FakeVectorStore(),
    )
    tsm = _fake_tsm()
    worker = IndexerWorker(pipeline=pipeline, task_state=RayTaskState(tsm))
    await worker.process_file(
        task_id="t4",
        path=str(path),
        metadata={"file_id": "fid", "original_filename": "original-note.txt"},
        partition="tenant-b",
    )

    assert seen_partitions == ["tenant-b"]
    assert seen_documents[0].filename == "original-note.txt"


@pytest.mark.asyncio
@pytest.mark.parametrize("workspace_ids, independently_indexed", [(None, True), ([], True), (["ws1"], True)])
async def test_process_file_creates_catalog_record_after_successful_pipeline(
    tmp_path: Path, workspace_ids, independently_indexed
) -> None:
    path = tmp_path / "doc.txt"
    path.write_bytes(b"content")
    processed = ProcessedDocument(document_id="d1", text_blocks=[TextBlock(text="content")])
    chunks = [Chunk(id="c1", text="content", partition="p")]
    repo = FakeDocumentRepo()
    worker = IndexerWorker(
        pipeline=_make_pipeline(processed, chunks),
        task_state=RayTaskState(_fake_tsm()),
        document_repo=repo,
    )

    await worker.process_file(
        task_id="t-new",
        workspace_ids=workspace_ids,
        path=str(path),
        metadata={"file_id": "f1", "relationship_id": "rel", "parent_id": "parent"},
        partition="p",
        user={"id": 42},
    )

    assert len(repo.add_calls) == 1
    add_call = repo.add_calls[0]
    assert isinstance(add_call.pop("indexed_at"), datetime)
    # No preset snapshot was dispatched here, but which embedder produced the
    # vectors is recorded regardless (#762 E). Popped so the comparison below
    # stays a test about the catalog row's own fields.
    assert add_call.pop("indexation_config") == _PROVENANCE
    assert add_call == {
        "file_id": "f1",
        "partition": "p",
        "file_metadata": {
            "file_id": "f1",
            "relationship_id": "rel",
            "parent_id": "parent",
            "degraded_stages": [],
        },
        "chunk_count": 1,
        "user_id": 42,
        "relationship_id": "rel",
        "parent_id": "parent",
        "require_existing_partition": False,
        "independently_indexed": independently_indexed,
        "content_sha256": None,
        # A capped upload runs under its file-slot reservation's id, so the
        # insert consumes that slot (#664).
        "quota_reservation_id": "t-new",
    }
    assert repo.update_calls == []


@pytest.mark.asyncio
async def test_process_file_shares_one_indexed_at_between_store_and_catalog(tmp_path: Path) -> None:
    path = tmp_path / "doc.txt"
    path.write_bytes(b"content")
    processed = ProcessedDocument(document_id="d1", text_blocks=[TextBlock(text="content")])
    chunks = [Chunk(id="c1", text="content", partition="p")]
    store = FakeVectorStore()
    repo = FakeDocumentRepo()
    pipeline = build_indexing_pipeline(
        parser=FakeParser(processed),
        chunker=FakeChunker(chunks),
        embedder=FakeEmbedder(),
        vector_store=store,
    )
    worker = IndexerWorker(pipeline=pipeline, task_state=RayTaskState(_fake_tsm()), document_repo=repo)

    await worker.process_file(task_id="t1", path=str(path), metadata={"file_id": "f1"}, partition="p", user={"id": 1})

    store_indexed_at = store.calls[0][2]
    catalog_indexed_at = repo.add_calls[0]["indexed_at"]
    assert isinstance(store_indexed_at, datetime)
    # The store and the catalog must receive the very same timestamp object/value.
    assert store_indexed_at == catalog_indexed_at


@pytest.mark.asyncio
async def test_process_file_stores_indexation_config_snapshot_on_new_file(tmp_path: Path) -> None:
    path = tmp_path / "doc.txt"
    path.write_bytes(b"content")
    processed = ProcessedDocument(document_id="d1", text_blocks=[TextBlock(text="content")])
    chunks = [Chunk(id="c1", text="content", partition="p")]
    repo = FakeDocumentRepo()
    worker = IndexerWorker(
        pipeline=_make_pipeline(processed, chunks),
        task_state=RayTaskState(_fake_tsm()),
        document_repo=repo,
    )
    indexation_config = {"parsing_strategy": "pymupdf", "enable_image_captioning": False}

    await worker.process_file(
        task_id="t-new",
        path=str(path),
        metadata={"file_id": "f1"},
        partition="p",
        user={"id": 42},
        indexation_config=indexation_config,
        require_existing_partition=True,
    )

    stored = repo.add_calls[0]["indexation_config"]
    assert stored.items() >= indexation_config.items()
    # Merged, not mutated: the dispatched config is read again after the
    # catalog write and must stay what was dispatched.
    assert "embedder" not in indexation_config
    assert stored["embedder"] == "default"
    assert repo.add_calls[0]["require_existing_partition"] is True


@pytest.mark.asyncio
async def test_process_file_does_not_use_indexation_config_as_partition_policy(tmp_path: Path) -> None:
    path = tmp_path / "doc.txt"
    path.write_bytes(b"content")
    processed = ProcessedDocument(document_id="d1", text_blocks=[TextBlock(text="content")])
    chunks = [Chunk(id="c1", text="content", partition="p")]
    repo = FakeDocumentRepo()
    worker = IndexerWorker(
        pipeline=_make_pipeline(processed, chunks),
        task_state=RayTaskState(_fake_tsm()),
        document_repo=repo,
    )
    indexation_config = {"parsing_strategy": "pymupdf"}

    await worker.process_file(
        task_id="t-new",
        path=str(path),
        metadata={"file_id": "f1"},
        partition="p",
        user={"id": 42},
        indexation_config=indexation_config,
    )

    stored = repo.add_calls[0]["indexation_config"]
    assert stored.items() >= indexation_config.items()
    assert "embedder" not in indexation_config
    assert repo.add_calls[0]["require_existing_partition"] is False


@pytest.mark.asyncio
async def test_process_file_updates_catalog_record_on_replace(tmp_path: Path) -> None:
    path = tmp_path / "doc.txt"
    path.write_bytes(b"content")
    processed = ProcessedDocument(document_id="d1", text_blocks=[TextBlock(text="content")])
    chunks = [Chunk(id="c1", text="content", partition="p")]
    repo = FakeDocumentRepo()
    worker = IndexerWorker(
        pipeline=_make_pipeline(processed, chunks),
        task_state=RayTaskState(_fake_tsm()),
        document_repo=repo,
    )

    await worker.process_file(
        task_id="t-replace",
        path=str(path),
        metadata={"file_id": "f1"},
        partition="p",
        replace=True,
    )

    assert len(repo.update_calls) == 1
    update_call = repo.update_calls[0]
    assert isinstance(update_call.pop("indexed_at"), datetime)
    # A re-index re-records provenance: new vectors, new embedder, new record.
    assert update_call.pop("indexation_config") == _PROVENANCE
    assert update_call == {
        "file_id": "f1",
        "partition": "p",
        "file_metadata": {"file_id": "f1", "degraded_stages": []},
        "chunk_count": 1,
        "relationship_id": None,
        "parent_id": None,
        "content_sha256": None,
    }
    assert repo.add_calls == []


@pytest.mark.asyncio
async def test_process_file_persists_only_degraded_stage_names(tmp_path: Path) -> None:
    path = tmp_path / "doc.txt"
    path.write_bytes(b"content")

    class DegradedPipeline:
        async def run(self, row: dict[str, Any]) -> dict[str, Any]:
            row["stored_count"] = 1
            row["stage"] = "stored"
            row["degraded_stages"] = {
                "topic_tag": "provider included bearer-secret in its error",
                "caption": "vlm unavailable",
            }
            return row

    repo = FakeDocumentRepo()
    tsm = _fake_tsm()
    worker = IndexerWorker(
        pipeline=DegradedPipeline(),
        task_state=RayTaskState(tsm),
        document_repo=repo,
    )

    result = await worker.process_file(
        task_id="t-degraded",
        path=str(path),
        metadata={"file_id": "f1"},
        partition="p",
        user={"id": 42},
    )

    assert repo.add_calls[0]["file_metadata"]["degraded_stages"] == ["caption", "topic_tag"]
    tsm.complete_with_degraded_stages.remote.assert_awaited_once_with(
        "t-degraded",
        ["caption", "topic_tag"],
    )
    tsm.set_degraded_stages.remote.assert_not_awaited()
    assert ("t-degraded", "COMPLETED") not in [call.args for call in tsm.set_state.remote.call_args_list]
    assert result["degraded_stages"] == ["caption", "topic_tag"]
    assert "bearer-secret" not in str(repo.add_calls[0])


@pytest.mark.asyncio
async def test_clean_reindex_clears_catalog_degradation(tmp_path: Path) -> None:
    path = tmp_path / "doc.txt"
    path.write_bytes(b"content")

    class CleanPipeline:
        async def run(self, row: dict[str, Any]) -> dict[str, Any]:
            row["stored_count"] = 1
            row["stage"] = "stored"
            return row

    repo = FakeDocumentRepo()
    worker = IndexerWorker(
        pipeline=CleanPipeline(),
        task_state=RayTaskState(_fake_tsm()),
        document_repo=repo,
    )

    await worker.process_file(
        task_id="t-clean-reindex",
        path=str(path),
        metadata={"file_id": "f1", "degraded_stages": ["caption"]},
        partition="p",
        replace=True,
    )

    assert repo.update_calls[0]["file_metadata"]["degraded_stages"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["success", "committed", "unknown", "rollback"])
async def test_process_file_deletes_replaced_chunks_after_catalog_update(tmp_path: Path, outcome) -> None:
    path = tmp_path / "doc.txt"
    path.write_bytes(b"content")

    class ReplacePipeline:
        async def run(self, row: dict[str, Any]) -> dict[str, Any]:
            row["stored_count"] = 1
            row["stage"] = "stored"
            row[REPLACE_OLD_CHUNK_COLLECTION_ROW_KEY] = "default"
            row["indexed_at"] = datetime.now().astimezone()
            row[REPLACE_OLD_CHUNK_IDS_ROW_KEY] = ["old-1", "old-2"]
            return row

    repo = FakeDocumentRepo()
    vector_store = FakeVectorStore()
    worker = IndexerWorker(
        pipeline=ReplacePipeline(),
        task_state=RayTaskState(_fake_tsm()),
        document_repo=repo,
        vector_store=vector_store,
    )

    if outcome != "success":
        repo.update_file_in_partition = AsyncMock(side_effect=ConnectionResetError("lost"))
        repo.catalog_write_landed = AsyncMock(
            return_value={"committed": True, "unknown": None, "rollback": False}[outcome]
        )
    run = worker.process_file(
        task_id="t-replace",
        path=str(path),
        metadata={"file_id": "f1"},
        partition="p",
        replace=True,
        fence_holder_id="t-replace",
    )

    if outcome in ("success", "committed"):
        await run
    else:
        with pytest.raises(ConnectionResetError, match="lost"):
            await run
    if outcome == "success":
        assert len(repo.update_calls) == 1
    else:
        repo.catalog_write_landed.assert_awaited_once_with(
            "p", "f1", "t-replace", repo.update_file_in_partition.await_args.kwargs["indexed_at"]
        )
    expected = [(["old-1", "old-2"], "default")] if outcome in ("success", "committed") else []
    assert vector_store.deleted_ids == expected
    assert bool(vector_store.deleted_filters) is (outcome == "rollback")


@pytest.mark.asyncio
async def test_process_file_keeps_old_replace_chunks_when_catalog_update_fails(tmp_path: Path) -> None:
    path = tmp_path / "doc.txt"
    path.write_bytes(b"content")

    class ReplacePipeline:
        async def run(self, row: dict[str, Any]) -> dict[str, Any]:
            row["stored_count"] = 1
            row["stage"] = "stored"
            row[REPLACE_OLD_CHUNK_COLLECTION_ROW_KEY] = "default"
            row[REPLACE_OLD_CHUNK_IDS_ROW_KEY] = ["old-1"]
            return row

    class MissingCatalogRepo:
        async def update_file_in_partition(self, **kwargs: Any) -> bool:
            return False

    vector_store = FakeVectorStore()
    worker = IndexerWorker(
        pipeline=ReplacePipeline(),
        task_state=RayTaskState(_fake_tsm()),
        document_repo=MissingCatalogRepo(),
        vector_store=vector_store,
    )

    with pytest.raises(RuntimeError, match="Catalog row was not written"):
        await worker.process_file(
            task_id="t-replace",
            path=str(path),
            metadata={"file_id": "f1"},
            partition="p",
            replace=True,
        )

    assert vector_store.deleted_ids == []
    assert vector_store.deleted_filters == [
        {"partition": "p", "file_id": "f1", "_openrag_indexing_task_id": "t-replace"}
    ]


@pytest.mark.asyncio
async def test_process_file_stores_indexation_config_snapshot_on_replace(tmp_path: Path) -> None:
    path = tmp_path / "doc.txt"
    path.write_bytes(b"content")
    processed = ProcessedDocument(document_id="d1", text_blocks=[TextBlock(text="content")])
    chunks = [Chunk(id="c1", text="content", partition="p")]
    repo = FakeDocumentRepo()
    worker = IndexerWorker(
        pipeline=_make_pipeline(processed, chunks),
        task_state=RayTaskState(_fake_tsm()),
        document_repo=repo,
    )
    indexation_config = {"parsing_strategy": "marker", "enable_contextualization": True}

    await worker.process_file(
        task_id="t-replace",
        path=str(path),
        metadata={"file_id": "f1"},
        partition="p",
        replace=True,
        indexation_config=indexation_config,
    )

    assert repo.update_calls[0]["indexation_config"] == {**indexation_config, **_PROVENANCE}


@pytest.mark.asyncio
async def test_process_file_success_sends_callback_with_status_and_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "doc.txt"
    path.write_bytes(b"content")
    processed = ProcessedDocument(document_id="d1", text_blocks=[TextBlock(text="content")])
    chunks = [Chunk(id="c1", text="content", partition="p")]
    worker = IndexerWorker(pipeline=_make_pipeline(processed, chunks), task_state=RayTaskState(_fake_tsm()))

    callback_mock = AsyncMock()
    monkeypatch.setattr("services.workers.indexer_actor.send_indexing_callback", callback_mock)

    metadata = {"file_id": "f1", "doc_rev": "abc123", "datetime": "2026-01-01T00:00:00Z", "doctype": "text"}
    await worker.process_file(
        task_id="t-cb",
        path=str(path),
        metadata=metadata,
        partition="p",
        callback_url="https://cozy.example.com/callback",
    )

    callback_mock.assert_awaited_once_with(
        "https://cozy.example.com/callback", "p", "f1", "success", metadata, callback_token=None
    )


@pytest.mark.asyncio
async def test_a_replace_stores_the_metadata_indexed_and_echoes_the_callers_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "doc.txt"
    path.write_bytes(b"content")
    processed = ProcessedDocument(document_id="d1", text_blocks=[TextBlock(text="content")])
    chunks = [Chunk(id="c1", text="content", partition="p")]
    repo = FakeDocumentRepo()
    worker = IndexerWorker(
        pipeline=_make_pipeline(processed, chunks), task_state=RayTaskState(_fake_tsm()), document_repo=repo
    )
    callback_mock = AsyncMock()
    monkeypatch.setattr("services.workers.indexer_actor.send_indexing_callback", callback_mock)
    sent = {"file_id": "f1", "author": "alice"}

    await worker.process_file(
        task_id="t-cb-replace",
        path=str(path),
        metadata={**sent, "doc_rev": "3-abc"},
        partition="p",
        replace=True,
        callback_url="https://cozy.example.com/callback",
        callback_metadata=sent,
    )

    assert repo.update_calls[0]["file_metadata"]["doc_rev"] == "3-abc"
    callback_mock.assert_awaited_once_with(
        "https://cozy.example.com/callback", "p", "f1", "success", sent, callback_token=None
    )


@pytest.mark.asyncio
async def test_a_failed_replace_echoes_the_callers_own_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "empty.txt"
    path.write_bytes(b"")
    worker = IndexerWorker(
        pipeline=_make_pipeline(ProcessedDocument(document_id="d1", text_blocks=[]), []),
        task_state=RayTaskState(_fake_tsm()),
        document_repo=FakeDocumentRepo(),
    )
    callback_mock = AsyncMock()
    monkeypatch.setattr("services.workers.indexer_actor.send_indexing_callback", callback_mock)
    sent = {"file_id": "f1"}

    with pytest.raises(NoIndexableContentError):
        await worker.process_file(
            task_id="t-cb-replace-failed",
            path=str(path),
            metadata={**sent, "doc_rev": "3-abc"},
            partition="p",
            replace=True,
            callback_url="https://cozy.example.com/callback",
            callback_metadata=sent,
        )

    assert callback_mock.await_args.args[3:] == ("error", sent)


@pytest.mark.asyncio
async def test_a_broken_success_callback_does_not_flip_a_completed_task_to_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """send_indexing_callback is documented to never raise for Exception, but if it
    ever did (or the process is cancelled mid-await), the file is already COMPLETED
    at that point — the except block above must not reinterpret that as a failed
    indexing run, flip the state to FAILED, or fire a spurious "error" callback
    right after "success" was attempted."""
    path = tmp_path / "doc.txt"
    path.write_bytes(b"content")
    processed = ProcessedDocument(document_id="d1", text_blocks=[TextBlock(text="content")])
    chunks = [Chunk(id="c1", text="content", partition="p")]
    tsm = _fake_tsm()
    worker = IndexerWorker(pipeline=_make_pipeline(processed, chunks), task_state=RayTaskState(tsm))

    callback_mock = AsyncMock(side_effect=RuntimeError("boom"))
    monkeypatch.setattr("services.workers.indexer_actor.send_indexing_callback", callback_mock)

    with pytest.raises(RuntimeError, match="boom"):
        await worker.process_file(
            task_id="t-cb-broken",
            path=str(path),
            metadata={"file_id": "f1"},
            partition="p",
            callback_url="https://cozy.example.com/callback",
        )

    tsm.complete_with_degraded_stages.remote.assert_awaited_once_with("t-cb-broken", [])
    tsm.set_failed_if_not_cancelled.remote.assert_not_awaited()
    # Only the one (failing) "success" attempt — no follow-up "error" callback.
    callback_mock.assert_awaited_once()
    assert callback_mock.await_args[0][3] == "success"


@pytest.mark.asyncio
async def test_completion_retry_exhaustion_never_sends_success_callback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "doc.txt"
    path.write_bytes(b"content")
    processed = ProcessedDocument(document_id="d1", text_blocks=[TextBlock(text="content")])
    chunks = [Chunk(id="c1", text="content", partition="p")]
    tsm = _fake_tsm()
    worker = IndexerWorker(pipeline=_make_pipeline(processed, chunks), task_state=RayTaskState(tsm))
    callback_mock = AsyncMock()
    monkeypatch.setattr("services.workers.indexer_actor.send_indexing_callback", callback_mock)

    async def _completion_unavailable(submit, task_description: str = ""):
        if "complete_with_degraded_stages" in task_description:
            raise RuntimeError("task state completion did not recover")
        return await submit()

    monkeypatch.setattr(
        "services.workers.ray_task_state.retry_idempotent_ray_actor_method",
        _completion_unavailable,
    )

    with pytest.raises(RuntimeError, match="completion did not recover"):
        await worker.process_file(
            task_id="t-completion-down",
            path=str(path),
            metadata={"file_id": "f1"},
            partition="p",
            callback_url="https://cozy.example.com/callback",
        )

    assert [call.args[3] for call in callback_mock.await_args_list] == ["error"]
    tsm.set_degraded_stages.remote.assert_not_awaited()
    assert ("t-completion-down", "COMPLETED") not in [call.args for call in tsm.set_state.remote.call_args_list]


@pytest.mark.asyncio
async def test_rejected_atomic_completion_never_falls_back_to_split_writes(tmp_path: Path) -> None:
    path = tmp_path / "doc.txt"
    path.write_bytes(b"content")
    processed = ProcessedDocument(document_id="d1", text_blocks=[TextBlock(text="content")])
    chunks = [Chunk(id="c1", text="content", partition="p")]
    tsm = _fake_tsm()
    tsm.complete_with_degraded_stages.remote.return_value = "conflict"
    worker = IndexerWorker(pipeline=_make_pipeline(processed, chunks), task_state=RayTaskState(tsm))

    with pytest.raises(RuntimeError, match="rejected completion"):
        await worker.process_file(
            task_id="t-rejected-completion",
            path=str(path),
            metadata={"file_id": "f1"},
            partition="p",
        )

    tsm.set_degraded_stages.remote.assert_not_awaited()
    assert ("t-rejected-completion", "COMPLETED") not in [call.args for call in tsm.set_state.remote.call_args_list]


@pytest.mark.asyncio
async def test_missing_task_state_after_catalog_commit_reports_success_and_repairs_history(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "doc.txt"
    path.write_bytes(b"content")
    processed = ProcessedDocument(document_id="d1", text_blocks=[TextBlock(text="content")])
    chunks = [Chunk(id="c1", text="content", partition="p")]
    tsm = _fake_tsm()
    tsm.complete_with_degraded_stages.remote.return_value = "missing"
    job_repo = _RecordingJobRepo()
    callback = AsyncMock()
    monkeypatch.setattr("services.workers.indexer_actor.send_indexing_callback", callback)
    worker = IndexerWorker(
        pipeline=_make_pipeline(processed, chunks),
        task_state=RayTaskState(tsm, job_repo=job_repo),
        document_repo=FakeDocumentRepo(),
    )

    result = await worker.process_file(
        task_id="lost-task",
        path=str(path),
        metadata={"file_id": "f1"},
        partition="p",
        user={"id": 42},
        callback_url="https://cozy.example.com/callback",
    )

    assert result["stored_count"] == 1
    assert [job.status for job in job_repo.saved] == [DocumentStatus.SERIALIZING, DocumentStatus.COMPLETED]
    assert job_repo.saved[-1].completed_at is not None
    callback.assert_awaited_once()
    assert callback.await_args.args[3] == "success"
    tsm.set_failed_if_not_cancelled.remote.assert_not_awaited()


@pytest.mark.asyncio
async def test_cancelled_task_after_catalog_commit_finishes_without_error_or_callback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "doc.txt"
    path.write_bytes(b"content")
    processed = ProcessedDocument(document_id="d1", text_blocks=[TextBlock(text="content")])
    chunks = [Chunk(id="c1", text="content", partition="p")]
    tsm = _fake_tsm()
    tsm.complete_with_degraded_stages.remote.return_value = "cancelled"
    callback = AsyncMock()
    monkeypatch.setattr("services.workers.indexer_actor.send_indexing_callback", callback)
    worker = IndexerWorker(
        pipeline=_make_pipeline(processed, chunks),
        task_state=RayTaskState(tsm),
        document_repo=FakeDocumentRepo(),
    )

    result = await worker.process_file(
        task_id="cancelled-task",
        path=str(path),
        metadata={"file_id": "f1"},
        partition="p",
        callback_url="https://cozy.example.com/callback",
    )

    assert result["stored_count"] == 1
    callback.assert_not_awaited()
    tsm.set_failed_if_not_cancelled.remote.assert_not_awaited()


@pytest.mark.asyncio
async def test_process_file_failure_sends_error_callback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "bad.txt"
    path.write_bytes(b"x")

    class BrokenParser:
        async def parse(self, document: Document) -> ProcessedDocument:
            raise RuntimeError("parser exploded")

        def supported_types(self) -> list[str]:
            return [DocumentType.TEXT.value]

    pipeline = build_indexing_pipeline(
        parser=BrokenParser(),
        chunker=FakeChunker([]),
        embedder=FakeEmbedder(),
        vector_store=FakeVectorStore(),
    )
    worker = IndexerWorker(pipeline=pipeline, task_state=RayTaskState(_fake_tsm()))

    callback_mock = AsyncMock()
    monkeypatch.setattr("services.workers.indexer_actor.send_indexing_callback", callback_mock)

    metadata = {"file_id": "f1", "doc_rev": "abc123"}
    with pytest.raises(RuntimeError, match="parser exploded"):
        await worker.process_file(
            task_id="t-cb-fail",
            path=str(path),
            metadata=metadata,
            partition="p",
            callback_url="https://cozy.example.com/callback",
        )

    callback_mock.assert_awaited_once_with(
        "https://cozy.example.com/callback",
        "p",
        "f1",
        "error",
        metadata,
        callback_token=None,
        failure=Failure("fatal", "unexpected", retryable=False),
    )


@pytest.mark.asyncio
async def test_process_file_still_reports_the_original_failure_when_the_tsm_is_unreachable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """set_failed_if_not_cancelled itself raising (TSM down at report time — the
    likely cause of the original failure too) must not replace the real error
    with a TSM-unavailability one, and must not cost the client its callback."""
    path = tmp_path / "bad.txt"
    path.write_bytes(b"x")

    class BrokenParser:
        async def parse(self, document: Document) -> ProcessedDocument:
            raise RuntimeError("parser exploded")

        def supported_types(self) -> list[str]:
            return [DocumentType.TEXT.value]

    pipeline = build_indexing_pipeline(
        parser=BrokenParser(),
        chunker=FakeChunker([]),
        embedder=FakeEmbedder(),
        vector_store=FakeVectorStore(),
    )
    worker = IndexerWorker(pipeline=pipeline, task_state=RayTaskState(_fake_tsm()))

    callback_mock = AsyncMock()
    monkeypatch.setattr("services.workers.indexer_actor.send_indexing_callback", callback_mock)

    async def _serializing_ok_report_fails(submit, task_description: str = "") -> None:
        if "SERIALIZING" in task_description:
            return None
        raise RuntimeError("tsm unreachable")

    monkeypatch.setattr(
        "services.workers.ray_task_state.retry_idempotent_ray_actor_method",
        _serializing_ok_report_fails,
    )

    metadata = {"file_id": "f1", "doc_rev": "abc123"}
    with pytest.raises(RuntimeError, match="parser exploded"):
        await worker.process_file(
            task_id="t-cb-fail",
            path=str(path),
            metadata=metadata,
            partition="p",
            callback_url="https://cozy.example.com/callback",
        )

    callback_mock.assert_awaited_once_with(
        "https://cozy.example.com/callback",
        "p",
        "f1",
        "error",
        metadata,
        callback_token=None,
        failure=Failure("fatal", "unexpected", retryable=False),
    )


@pytest.mark.asyncio
async def test_process_file_success_forwards_callback_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The uploader's token must reach the sender, or the status is lost to a 401."""
    path = tmp_path / "doc.txt"
    path.write_bytes(b"content")
    processed = ProcessedDocument(document_id="d1", text_blocks=[TextBlock(text="content")])
    chunks = [Chunk(id="c1", text="content", partition="p")]
    worker = IndexerWorker(pipeline=_make_pipeline(processed, chunks), task_state=RayTaskState(_fake_tsm()))

    callback_mock = AsyncMock()
    monkeypatch.setattr("services.workers.indexer_actor.send_indexing_callback", callback_mock)

    metadata = {"file_id": "f1", "doc_rev": "abc123"}
    await worker.process_file(
        task_id="t-cb-token",
        path=str(path),
        metadata=metadata,
        partition="p",
        callback_url="https://cozy.example.com/ai/index/status",
        callback_token="jwt-token",
    )

    callback_mock.assert_awaited_once_with(
        "https://cozy.example.com/ai/index/status", "p", "f1", "success", metadata, callback_token="jwt-token"
    )
    # A credential, not payload: never in the metadata echoed back.
    assert "callback_token" not in metadata


@pytest.mark.asyncio
async def test_process_file_failure_forwards_callback_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "bad.txt"
    path.write_bytes(b"x")

    class BrokenParser:
        async def parse(self, document: Document) -> ProcessedDocument:
            raise RuntimeError("parser exploded")

        def supported_types(self) -> list[str]:
            return [DocumentType.TEXT.value]

    pipeline = build_indexing_pipeline(
        parser=BrokenParser(),
        chunker=FakeChunker([]),
        embedder=FakeEmbedder(),
        vector_store=FakeVectorStore(),
    )
    worker = IndexerWorker(pipeline=pipeline, task_state=RayTaskState(_fake_tsm()))

    callback_mock = AsyncMock()
    monkeypatch.setattr("services.workers.indexer_actor.send_indexing_callback", callback_mock)

    metadata = {"file_id": "f1"}
    with pytest.raises(RuntimeError, match="parser exploded"):
        await worker.process_file(
            task_id="t-cb-token-fail",
            path=str(path),
            metadata=metadata,
            partition="p",
            callback_url="https://cozy.example.com/ai/index/status",
            callback_token="jwt-token",
        )

    callback_mock.assert_awaited_once_with(
        "https://cozy.example.com/ai/index/status",
        "p",
        "f1",
        "error",
        metadata,
        callback_token="jwt-token",
        failure=Failure("fatal", "unexpected", retryable=False),
    )


@pytest.mark.asyncio
async def test_process_file_catalog_failure_sets_failed_state(tmp_path: Path) -> None:
    path = tmp_path / "doc.txt"
    path.write_bytes(b"content")
    processed = ProcessedDocument(document_id="d1", text_blocks=[TextBlock(text="content")])
    chunks = [Chunk(id="c1", text="content", partition="p")]
    tsm = _fake_tsm()

    class BrokenRepo:
        async def add_file_to_partition(self, **kwargs: Any) -> bool:
            raise RuntimeError("pg down")

    worker = IndexerWorker(
        pipeline=_make_pipeline(processed, chunks),
        task_state=RayTaskState(tsm),
        document_repo=BrokenRepo(),
    )

    with pytest.raises(RuntimeError, match="pg down"):
        await worker.process_file(
            task_id="t-fail",
            path=str(path),
            metadata={"file_id": "f1"},
            partition="p",
        )

    tsm.set_failed_if_not_cancelled.remote.assert_called_once()
    completed_calls = [call for call in tsm.set_state.remote.call_args_list if call.args == ("t-fail", "COMPLETED")]
    assert completed_calls == []


@pytest.mark.asyncio
async def test_process_file_cleans_vectors_when_catalog_write_loses_delete_race(tmp_path: Path) -> None:
    path = tmp_path / "doc.txt"
    path.write_bytes(b"content")

    class StoredPipeline:
        async def run(self, row: dict[str, Any]) -> dict[str, Any]:
            row["stored_count"] = 1
            row["stage"] = "stored"
            return row

    class MissingCatalogRepo:
        async def add_file_to_partition(self, **kwargs: Any) -> bool:
            return False

    vector_store = FakeVectorStore()
    worker = IndexerWorker(
        pipeline=StoredPipeline(),
        task_state=RayTaskState(_fake_tsm()),
        document_repo=MissingCatalogRepo(),
        vector_store=vector_store,
        collection="vdb",
    )

    with pytest.raises(RuntimeError, match="Catalog row was not written"):
        await worker.process_file(
            task_id="t-race",
            path=str(path),
            metadata={"file_id": "f1"},
            partition="p",
        )

    assert vector_store.deleted_filters == [{"partition": "p", "file_id": "f1", "_openrag_indexing_task_id": "t-race"}]


@pytest.mark.asyncio
async def test_process_file_hands_the_catalog_write_the_config_that_built_the_vectors(tmp_path: Path) -> None:
    """The catalog write checks the partition's embedder against the config the
    client was built from, stamped on it by the worker's factory (#958)."""
    path = tmp_path / "doc.txt"
    path.write_bytes(b"content")
    processed = ProcessedDocument(document_id="d1", text_blocks=[TextBlock(text="content")])
    chunks = [Chunk(id="c1", text="content", partition="p")]
    fingerprint = {"endpoint": "http://fake:8000/v1", "model_name": "fake-embed-v1"}
    embedder = FakeEmbedder()
    embedder.vector_fingerprint = fingerprint
    repo = FakeDocumentRepo()
    worker = IndexerWorker(
        pipeline=build_indexing_pipeline(
            parser=FakeParser(processed),
            chunker=FakeChunker(chunks),
            embedder=embedder,
            vector_store=FakeVectorStore(),
        ),
        task_state=RayTaskState(_fake_tsm()),
        document_repo=repo,
    )

    await worker.process_file(task_id="t", path=str(path), metadata={"file_id": "f1"}, partition="p", user={"id": 1})

    assert repo.add_calls[0]["embedder_fingerprint"] == fingerprint


@pytest.mark.asyncio
async def test_process_file_drops_vectors_the_catalog_refuses_as_stale(tmp_path: Path) -> None:
    """An embedder edited while the file indexed fails the file, and the vectors
    built with the previous config go with it."""
    from core.utils.exceptions import ConflictError

    path = tmp_path / "doc.txt"
    path.write_bytes(b"content")

    class StoredPipeline:
        async def run(self, row: dict[str, Any]) -> dict[str, Any]:
            row["stored_count"] = 1
            row["stage"] = "stored"
            row["embedder_fingerprint"] = {"model_name": "jina-v3"}
            return row

    class EditedEmbedderRepo:
        async def add_file_to_partition(self, **kwargs: Any) -> bool:
            raise ConflictError("changed", code="EMBEDDER_CHANGED_DURING_INDEXING")

        async def catalog_write_landed(self, *args):
            return False

    tsm = _fake_tsm()
    vector_store = FakeVectorStore()
    worker = IndexerWorker(
        pipeline=StoredPipeline(),
        task_state=RayTaskState(tsm),
        document_repo=EditedEmbedderRepo(),
        vector_store=vector_store,
        collection="vdb",
    )

    with pytest.raises(ConflictError):
        await worker.process_file(task_id="t-stale", path=str(path), metadata={"file_id": "f1"}, partition="p")

    assert vector_store.deleted_filters == [{"partition": "p", "file_id": "f1", "_openrag_indexing_task_id": "t-stale"}]
    tsm.set_failed_if_not_cancelled.remote.assert_awaited_once()


@pytest.mark.asyncio
async def test_process_file_drops_vectors_the_catalog_refuses_as_stale_without_a_fence_holder(tmp_path: Path) -> None:
    """The same refusal on the Ray path, where there is no fence holder: the real
    ``catalog_write_landed`` then answers ``None`` ("cannot prove the write"), which
    must not turn a definite refusal into an unknown outcome that keeps the chunks
    (#1614 review)."""
    from core.utils.exceptions import ConflictError, EmbedderChangedDuringIndexingError

    path = tmp_path / "doc.txt"
    path.write_bytes(b"content")

    class StoredPipeline:
        async def run(self, row: dict[str, Any]) -> dict[str, Any]:
            row["stored_count"] = 1
            row["stage"] = "stored"
            row["embedder_fingerprint"] = {"model_name": "jina-v3"}
            return row

    class EditedEmbedderRepo:
        async def add_file_to_partition(self, **kwargs: Any) -> bool:
            raise EmbedderChangedDuringIndexingError("changed")

        async def catalog_write_landed(self, partition, file_id, holder_id, indexed_at):
            # The Postgres contract: no holder means "cleanup cannot be proven safe".
            return None if holder_id is None else False

    tsm = _fake_tsm()
    vector_store = FakeVectorStore()
    worker = IndexerWorker(
        pipeline=StoredPipeline(),
        task_state=RayTaskState(tsm),
        document_repo=EditedEmbedderRepo(),
        vector_store=vector_store,
        collection="vdb",
    )

    with pytest.raises(ConflictError):
        await worker.process_file(task_id="t-stale", path=str(path), metadata={"file_id": "f1"}, partition="p")

    assert vector_store.deleted_filters == [{"partition": "p", "file_id": "f1", "_openrag_indexing_task_id": "t-stale"}]
    tsm.set_failed_if_not_cancelled.remote.assert_awaited_once()


@pytest.mark.asyncio
async def test_process_file_cleans_task_marked_vectors_when_store_stage_fails(tmp_path: Path) -> None:
    path = tmp_path / "doc.txt"
    path.write_bytes(b"content")

    class BrokenStorePipeline:
        async def run(self, row: dict[str, Any]) -> dict[str, Any]:
            row["stage"] = "store_failed"
            raise RuntimeError("milvus write timed out")

    vector_store = FakeVectorStore()
    worker = IndexerWorker(
        pipeline=BrokenStorePipeline(),
        task_state=RayTaskState(_fake_tsm()),
        vector_store=vector_store,
        collection="vdb",
    )

    with pytest.raises(RuntimeError, match="milvus write timed out"):
        await worker.process_file(
            task_id="t-store",
            path=str(path),
            metadata={"file_id": "f1"},
            partition="p",
        )

    assert vector_store.deleted_filters == [{"partition": "p", "file_id": "f1", "_openrag_indexing_task_id": "t-store"}]


@pytest.mark.asyncio
async def test_process_file_replaces_topic_tags_after_successful_pipeline(tmp_path: Path) -> None:
    path = tmp_path / "doc.txt"
    path.write_bytes(b"content")

    class TaggingPipeline:
        async def run(self, row: dict[str, Any]) -> dict[str, Any]:
            row["topic_tags"] = ["finance", "risk"]
            row["stored_count"] = 1
            row["stage"] = "stored"
            return row

    repo = FakeTopicTagRepo()
    worker = IndexerWorker(
        pipeline=TaggingPipeline(),
        task_state=RayTaskState(_fake_tsm()),
        topic_tag_repo=repo,
    )

    await worker.process_file(
        task_id="t-tags",
        path=str(path),
        metadata={"file_id": "f1"},
        partition="tenant-a",
    )

    assert repo.deleted == [("f1", "tenant-a")]
    assert repo.inserted == [
        [
            {"document_id": "f1", "partition": "tenant-a", "tag": "finance"},
            {"document_id": "f1", "partition": "tenant-a", "tag": "risk"},
        ]
    ]


@pytest.mark.asyncio
async def test_process_file_deletes_topic_tags_when_tagging_is_disabled(tmp_path: Path) -> None:
    path = tmp_path / "doc.txt"
    path.write_bytes(b"content")

    class UntaggedPipeline:
        async def run(self, row: dict[str, Any]) -> dict[str, Any]:
            row["stored_count"] = 1
            row["stage"] = "stored"
            return row

    repo = FakeTopicTagRepo()
    worker = IndexerWorker(
        pipeline=UntaggedPipeline(),
        task_state=RayTaskState(_fake_tsm()),
        topic_tag_repo=repo,
    )

    await worker.process_file(
        task_id="t-disabled-tags",
        path=str(path),
        metadata={"file_id": "f1"},
        partition="tenant-a",
        indexation_config={"enable_topic_tagging": False},
    )

    assert repo.deleted == [("f1", "tenant-a")]
    assert repo.inserted == []


@pytest.mark.asyncio
async def test_process_file_deletes_topic_tags_when_tagging_key_absent(tmp_path: Path) -> None:
    """An absent ``enable_topic_tagging`` key means disabled (mirrors the config
    default), so a re-index under a preset that never enabled tagging — e.g.
    ``legal``/``finance`` — still purges tags left behind by an earlier run.
    Guards against reverting the absent-key semantics to explicit ``is False``."""
    path = tmp_path / "doc.txt"
    path.write_bytes(b"content")

    class UntaggedPipeline:
        async def run(self, row: dict[str, Any]) -> dict[str, Any]:
            row["stored_count"] = 1
            row["stage"] = "stored"
            return row

    repo = FakeTopicTagRepo()
    worker = IndexerWorker(
        pipeline=UntaggedPipeline(),
        task_state=RayTaskState(_fake_tsm()),
        topic_tag_repo=repo,
    )

    await worker.process_file(
        task_id="t-absent-tags",
        path=str(path),
        metadata={"file_id": "f1"},
        partition="tenant-a",
        indexation_config={"enable_image_captioning": True},
    )

    assert repo.deleted == [("f1", "tenant-a")]
    assert repo.inserted == []


@pytest.mark.asyncio
async def test_process_file_rejects_malformed_topic_tags_before_delete(tmp_path: Path) -> None:
    path = tmp_path / "doc.txt"
    path.write_bytes(b"content")
    tsm = _fake_tsm()

    class BrokenTaggingPipeline:
        async def run(self, row: dict[str, Any]) -> dict[str, Any]:
            row["topic_tags"] = "finance"
            row["stored_count"] = 1
            row["stage"] = "stored"
            return row

    repo = FakeTopicTagRepo()
    document_repo = FakeDocumentRepo()
    vector_store = FakeVectorStore()
    worker = IndexerWorker(
        pipeline=BrokenTaggingPipeline(),
        task_state=RayTaskState(tsm),
        document_repo=document_repo,
        topic_tag_repo=repo,
        vector_store=vector_store,
    )

    with pytest.raises(TypeError, match="topic_tags"):
        await worker.process_file(
            task_id="t-bad-tags",
            path=str(path),
            metadata={"file_id": "f1"},
            partition="tenant-a",
        )

    assert repo.deleted == []
    assert repo.inserted == []
    assert len(document_repo.add_calls) == 1
    assert vector_store.deleted_filters == []
    tsm.set_failed_if_not_cancelled.remote.assert_called_once()


@pytest.mark.asyncio
async def test_serializing_state_failure_still_sends_the_error_callback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pool's pre-flight handler stops short of this call — nobody else notifies."""
    path = tmp_path / "doc.txt"
    path.write_bytes(b"x")

    processed = ProcessedDocument(document_id="d1", text_blocks=[TextBlock(text="x")])
    pipeline = _make_pipeline(processed, [Chunk(id="c1", text="x")])
    tsm = _fake_tsm()
    # Not retryable, so the helper gives up at once instead of burning its budget.
    tsm.set_state.remote = AsyncMock(side_effect=RuntimeError("task state manager is gone"))
    worker = IndexerWorker(pipeline=pipeline, task_state=RayTaskState(tsm))

    callback_mock = AsyncMock()
    monkeypatch.setattr("services.workers.indexer_actor.send_indexing_callback", callback_mock)

    metadata = {"file_id": "f1"}
    with pytest.raises(RuntimeError, match="task state manager is gone"):
        await worker.process_file(
            task_id="t-serializing",
            path=str(path),
            metadata=metadata,
            partition="p",
            callback_url="https://cozy.example.com/ai/index/status",
            callback_token="jwt",
        )

    callback_mock.assert_awaited_once_with(
        "https://cozy.example.com/ai/index/status",
        "p",
        "f1",
        "error",
        metadata,
        callback_token="jwt",
        failure=Failure("fatal", "unexpected", retryable=False),
    )


# ---------------------------------------------------------------------------
# Durable job start (issue #660)
# ---------------------------------------------------------------------------


class _RecordingJobRepo:
    """Captures ``upsert_job`` calls; optionally raises to prove writes are best-effort."""

    def __init__(self, *, raises: bool = False) -> None:
        self.saved: list[Any] = []
        self._raises = raises

    async def upsert_job(self, job: Any) -> Any:
        if self._raises:
            raise RuntimeError("postgres is down")
        self.saved.append(job)
        return job


@pytest.mark.asyncio
async def test_process_file_stamps_started_at_when_the_task_leaves_the_queue(tmp_path: Path) -> None:
    """``started_at`` is what makes queue wait separable from service time."""

    path = tmp_path / "doc.txt"
    path.write_bytes(b"content")
    processed = ProcessedDocument(document_id="d1", text_blocks=[TextBlock(text="content")])
    chunks = [Chunk(id="c1", text="content", partition="p")]
    repo = _RecordingJobRepo()

    worker = IndexerWorker(
        pipeline=_make_pipeline(processed, chunks),
        task_state=RayTaskState(_fake_tsm(), job_repo=repo),
    )
    await worker.process_file(
        task_id="t1",
        path=str(path),
        metadata={"file_id": "f1"},
        partition="p",
        user={"id": 42},
    )

    assert len(repo.saved) == 1
    job = repo.saved[0]
    assert (job.id, job.status, job.partition, job.file_id, job.user_id) == (
        "t1",
        DocumentStatus.SERIALIZING,
        "p",
        "f1",
        42,
    )
    assert job.started_at is not None
    assert job.completed_at is None


@pytest.mark.asyncio
async def test_process_file_persists_its_actual_pipeline_stage_events(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class StageHistoryRepo:
        def __init__(self) -> None:
            self.jobs = []
            self.writes = []

        async def upsert_job(self, job):
            self.jobs.append(job)
            return job

        async def write_stage_progress(self, *, events, summaries):
            self.writes.append((list(events), list(summaries)))
            return StageProgressWriteResult()

    path = tmp_path / "doc.txt"
    path.write_bytes(b"content")
    processed = ProcessedDocument(document_id="d1", text_blocks=[TextBlock(text="content")])
    repo = StageHistoryRepo()
    tsm = _fake_tsm()
    worker = IndexerWorker(
        pipeline=_make_pipeline(processed, [Chunk(id="c1", text="content", partition="p")]),
        task_state=RayTaskState(tsm, job_repo=repo),
        job_repo=repo,
    )
    assert worker._stage_writer is not None
    wait_for_summary_capacity = AsyncMock()
    monkeypatch.setattr(worker._stage_writer, "wait_for_summary_capacity", wait_for_summary_capacity)

    async def assert_capacity_checked_before_start(*_args: Any) -> None:
        assert wait_for_summary_capacity.await_count == 1

    tsm.set_state.remote.side_effect = assert_capacity_checked_before_start
    finish_task = MagicMock(wraps=worker._stage_writer.finish_task)
    monkeypatch.setattr(worker._stage_writer, "finish_task", finish_task)

    await worker.process_file(task_id="tracked-task", path=str(path), metadata={"file_id": "f1"}, partition="p")
    await worker.close_stage_writer()

    wait_for_summary_capacity.assert_awaited_once_with()
    finish_task.assert_called_once()
    assert repo.jobs[0].stage_tracking_version == 1
    events = [event for batch, _ in repo.writes for event in batch]
    starts = [event.stage_id for event in events if event.status is StageEventStatus.STARTED]
    assert starts == ["parse", "chunk", "embed", "store"]
    assert [event.sequence for event in events] == list(range(1, 9))
    summaries = [summary for _, batch in repo.writes for summary in batch]
    assert summaries[-1].expected_final_sequence == 8


@pytest.mark.asyncio
async def test_cancelled_pipeline_still_finalizes_stage_tracker_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class StageHistoryRepo:
        async def upsert_job(self, job):
            return job

        async def write_stage_progress(self, *, events, summaries):
            return StageProgressWriteResult()

    path = tmp_path / "doc.txt"
    path.write_bytes(b"content")
    pipeline = MagicMock()
    pipeline.run = AsyncMock(side_effect=asyncio.CancelledError)
    worker = IndexerWorker(
        pipeline=pipeline,
        task_state=RayTaskState(_fake_tsm()),
        job_repo=StageHistoryRepo(),
    )
    assert worker._stage_writer is not None
    finish_task = MagicMock(wraps=worker._stage_writer.finish_task)
    monkeypatch.setattr(worker._stage_writer, "finish_task", finish_task)

    with pytest.raises(asyncio.CancelledError):
        await worker.process_file(
            task_id="cancelled-stage-tracker", path=str(path), metadata={"file_id": "f1"}, partition="p"
        )

    finish_task.assert_called_once()
    await worker.close_stage_writer()


@pytest.mark.asyncio
async def test_stage_history_database_failure_does_not_change_indexing_result(tmp_path: Path) -> None:
    class UnavailableHistoryRepo:
        async def upsert_job(self, job):
            return job

        async def write_stage_progress(self, *, events, summaries):
            raise TimeoutError("history database unavailable")

    path = tmp_path / "doc.txt"
    path.write_bytes(b"content")
    processed = ProcessedDocument(document_id="d1", text_blocks=[TextBlock(text="content")])
    worker = IndexerWorker(
        pipeline=_make_pipeline(processed, [Chunk(id="c1", text="content", partition="p")]),
        task_state=RayTaskState(_fake_tsm()),
        job_repo=UnavailableHistoryRepo(),
    )

    result = await worker.process_file(
        task_id="history-outage",
        path=str(path),
        metadata={"file_id": "f1"},
        partition="p",
    )
    await worker.close_stage_writer()

    assert result["stored_count"] == 1
    assert worker._stage_writer is not None
    assert worker._stage_writer.write_failures >= 1
    assert worker._stage_writer.write_retries == worker._stage_writer.write_failures


@pytest.mark.asyncio
async def test_process_file_does_not_stamp_a_task_cancelled_before_start(tmp_path: Path) -> None:
    """A task fenced before it ran never left the queue, so it has no start."""
    path = tmp_path / "doc.txt"
    path.write_bytes(b"content")
    tsm = _fake_tsm()
    tsm.set_state.remote.return_value = False
    repo = _RecordingJobRepo()

    worker = IndexerWorker(pipeline=AsyncMock(), task_state=RayTaskState(tsm, job_repo=repo), job_repo=repo)

    with pytest.raises(RuntimeError, match="cancelled before indexing started"):
        await worker.process_file(task_id="t1", path=str(path), metadata={"file_id": "f1"}, partition="p")

    assert repo.saved == []


@pytest.mark.asyncio
async def test_a_failed_job_write_does_not_fail_indexing(tmp_path: Path) -> None:
    """History is best-effort: a Postgres outage must not lose the document."""
    path = tmp_path / "doc.txt"
    path.write_bytes(b"content")
    processed = ProcessedDocument(document_id="d1", text_blocks=[TextBlock(text="content")])
    chunks = [Chunk(id="c1", text="content", partition="p")]

    worker = IndexerWorker(
        pipeline=_make_pipeline(processed, chunks),
        task_state=RayTaskState(_fake_tsm()),
        job_repo=_RecordingJobRepo(raises=True),
    )
    result = await worker.process_file(
        task_id="t1",
        path=str(path),
        metadata={"file_id": "f1"},
        partition="p",
    )

    assert result["stored_count"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("replace", [False, True])
async def test_process_file_hands_the_catalog_write_its_fence_holder(tmp_path: Path, replace: bool) -> None:
    path = tmp_path / "doc.txt"
    path.write_bytes(b"content")
    processed = ProcessedDocument(document_id="d1", text_blocks=[TextBlock(text="content")])
    chunks = [Chunk(id="c1", text="content", partition="p")]
    repo = FakeDocumentRepo()
    worker = IndexerWorker(
        pipeline=_make_pipeline(processed, chunks),
        task_state=RayTaskState(_fake_tsm()),
        document_repo=repo,
    )

    await worker.process_file(
        task_id="t",
        path=str(path),
        metadata={"file_id": "f1"},
        partition="p",
        replace=replace,
        fence_holder_id="t",
    )

    calls = repo.update_calls if replace else repo.add_calls
    assert calls[0]["fence_holder_id"] == "t"


@pytest.mark.asyncio
async def test_process_file_without_a_fence_holder_writes_unchecked(tmp_path: Path) -> None:
    path = tmp_path / "doc.txt"
    path.write_bytes(b"content")
    processed = ProcessedDocument(document_id="d1", text_blocks=[TextBlock(text="content")])
    chunks = [Chunk(id="c1", text="content", partition="p")]
    repo = FakeDocumentRepo()
    worker = IndexerWorker(
        pipeline=_make_pipeline(processed, chunks),
        task_state=RayTaskState(_fake_tsm()),
        document_repo=repo,
    )

    await worker.process_file(task_id="t", path=str(path), metadata={"file_id": "f1"}, partition="p")

    assert "fence_holder_id" not in repo.add_calls[0]


@pytest.mark.asyncio
async def test_process_file_whose_fence_was_taken_removes_its_vectors(tmp_path: Path) -> None:
    from core.utils.exceptions import FileFenceLostError

    path = tmp_path / "doc.txt"
    path.write_bytes(b"content")

    class StoredPipeline:
        async def run(self, row: dict[str, Any]) -> dict[str, Any]:
            row["stored_count"] = 1
            row["stage"] = "stored"
            return row

    class FenceTakenRepo:
        async def add_file_to_partition(self, **kwargs: Any) -> bool:
            raise FileFenceLostError(kwargs["file_id"], kwargs["partition"])

    vector_store = FakeVectorStore()
    worker = IndexerWorker(
        pipeline=StoredPipeline(),
        task_state=RayTaskState(_fake_tsm()),
        document_repo=FenceTakenRepo(),
        vector_store=vector_store,
        collection="vdb",
    )

    with pytest.raises(FileFenceLostError):
        await worker.process_file(
            task_id="t-fenced",
            path=str(path),
            metadata={"file_id": "f1"},
            partition="p",
            fence_holder_id="t-fenced",
        )

    assert vector_store.deleted_filters == [
        {"partition": "p", "file_id": "f1", "_openrag_indexing_task_id": "t-fenced"}
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("fails", [False, True])
async def test_process_file_frees_the_file_before_reporting_the_outcome(tmp_path: Path, fails: bool) -> None:
    """A client that sees the task settle may replace the file at once (#1430)."""
    path = tmp_path / "doc.txt"
    path.write_bytes(b"content")
    processed = ProcessedDocument(document_id="d1", text_blocks=[TextBlock(text="content")])
    chunks = [Chunk(id="c1", text="content", partition="p")]
    events: list[str] = []
    fences = SimpleNamespace(release=AsyncMock(side_effect=lambda **_: events.append("released") or True))
    tsm = _fake_tsm()
    tsm.complete_with_degraded_stages.remote.side_effect = lambda *_: events.append("reported") or "completed"
    tsm.set_failed_if_not_cancelled.remote.side_effect = lambda *_args, **_kwargs: events.append("reported") or True
    repo = FakeDocumentRepo()
    if fails:
        repo.add_file_to_partition = AsyncMock(side_effect=RuntimeError("pg down"))
    worker = IndexerWorker(
        pipeline=_make_pipeline(processed, chunks),
        task_state=RayTaskState(tsm),
        document_repo=repo,
        file_fence_repo=fences,
    )

    try:
        await worker.process_file(
            task_id="t", path=str(path), metadata={"file_id": "f1"}, partition="p", fence_holder_id="t"
        )
    except RuntimeError:
        assert fails

    assert events[:2] == ["released", "reported"]
    fences.release.assert_awaited_with(partition="p", file_id="f1", holder_id="t")


def _ordered_worker(tmp_path: Path, events: list[str], monkeypatch: pytest.MonkeyPatch) -> tuple[IndexerWorker, Path]:
    """A fenced worker whose release, outcome report and callback append to *events*."""
    path = tmp_path / "doc.txt"
    path.write_bytes(b"content")
    processed = ProcessedDocument(document_id="d1", text_blocks=[TextBlock(text="content")])
    chunks = [Chunk(id="c1", text="content", partition="p")]
    fences = SimpleNamespace(release=AsyncMock(side_effect=lambda **_: events.append("released") or True))
    tsm = _fake_tsm()
    tsm.complete_with_degraded_stages.remote.side_effect = lambda *_: events.append("completed") or "completed"
    tsm.set_failed_if_not_cancelled.remote.side_effect = lambda *_args, **_kwargs: events.append("failed") or True

    async def callback(_url, _partition, _file_id, status, *_args, **_kwargs) -> None:
        events.append(f"callback {status}")

    monkeypatch.setattr("services.workers.indexer_actor.send_indexing_callback", callback)
    worker = IndexerWorker(
        pipeline=_make_pipeline(processed, chunks),
        task_state=RayTaskState(tsm),
        document_repo=FakeDocumentRepo(),
        file_fence_repo=fences,
    )
    return worker, path


@pytest.mark.asyncio
async def test_process_file_runs_the_last_writes_before_freeing_the_file_and_reporting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A client that sees the task settle finds the file attached and free (#1430)."""
    events: list[str] = []
    worker, path = _ordered_worker(tmp_path, events, monkeypatch)

    async def attach() -> None:
        events.append("attached")

    await worker.process_file(
        task_id="t",
        path=str(path),
        metadata={"file_id": "f1"},
        partition="p",
        callback_url="https://client.example/done",
        fence_holder_id="t",
        before_success=attach,
    )

    assert events == ["attached", "released", "completed", "callback success"]


@pytest.mark.asyncio
async def test_process_file_fails_the_run_when_its_last_writes_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []
    worker, path = _ordered_worker(tmp_path, events, monkeypatch)

    async def attach() -> None:
        raise RuntimeError("workspace store down")

    with pytest.raises(RuntimeError, match="workspace store down"):
        await worker.process_file(
            task_id="t",
            path=str(path),
            metadata={"file_id": "f1"},
            partition="p",
            callback_url="https://client.example/done",
            fence_holder_id="t",
            before_success=attach,
        )

    assert events == ["released", "failed", "callback error"]


@pytest.mark.asyncio
async def test_keep_file_fence_alive_renews_until_the_fence_is_lost(monkeypatch: pytest.MonkeyPatch) -> None:
    import services.workers.indexer_actor as module

    monkeypatch.setattr(module, "FILE_FENCE_RENEW_INTERVAL_SECONDS", 0)
    fences = SimpleNamespace(renew=AsyncMock(side_effect=[True, RuntimeError("pg down"), True, False]))
    worker = IndexerWorker(pipeline=MagicMock(), task_state=RayTaskState(_fake_tsm()), file_fence_repo=fences)

    await asyncio.wait_for(worker.keep_file_fence_alive(partition="p", file_id="f1", holder_id="t"), timeout=5)

    assert fences.renew.await_count == 4
    fences.renew.assert_awaited_with(
        partition="p", file_id="f1", holder_id="t", ttl_seconds=module.FILE_FENCE_TTL_SECONDS
    )


@pytest.mark.asyncio
async def test_keep_file_fence_alive_is_a_no_op_without_a_fence() -> None:
    fences = SimpleNamespace(renew=AsyncMock())
    worker = IndexerWorker(pipeline=MagicMock(), task_state=RayTaskState(_fake_tsm()), file_fence_repo=fences)

    await asyncio.wait_for(worker.keep_file_fence_alive(partition="p", file_id="f1", holder_id=None), timeout=1)

    fences.renew.assert_not_awaited()


# --- the original a replace leaves behind --------------------------------------------


class _ReplacedOriginalCleaner:
    """Stands in for OriginalsCleaner: names the row's current source, records the deletes."""

    def __init__(self, events: list[str], source: str | None = "/data/1_old.pdf") -> None:
        self.events = events
        self.source = source
        self.deleted: list[list[str]] = []

    async def original_of(self, file_id: str, partition: str) -> str | None:
        self.events.append("read source")
        return self.source

    async def delete_unreferenced(self, sources) -> int:
        self.events.append("delete original")
        self.deleted.append(list(sources))
        return len(self.deleted[-1])


def _replacing_worker(events: list[str], cleaner: Any, *, commits: bool = True) -> IndexerWorker:
    class ReplacePipeline:
        async def run(self, row: dict[str, Any]) -> dict[str, Any]:
            row["stored_count"] = 1
            row["stage"] = "stored"
            row[REPLACE_OLD_CHUNK_COLLECTION_ROW_KEY] = "default"
            row[REPLACE_OLD_CHUNK_IDS_ROW_KEY] = ["old-1"]
            return row

    class CatalogRepo:
        async def update_file_in_partition(self, **kwargs: Any) -> bool:
            events.append("commit")
            return commits

        async def add_file_to_partition(self, **kwargs: Any) -> bool:
            events.append("commit")
            return commits

    class VectorStore(FakeVectorStore):
        async def delete(self, ids: list[str], collection: str = "default") -> int:
            events.append("delete old chunks")
            return await super().delete(ids, collection)

    worker = IndexerWorker(
        pipeline=ReplacePipeline(),
        task_state=RayTaskState(_fake_tsm()),
        document_repo=CatalogRepo(),
        vector_store=VectorStore(),
        originals_cleaner=cleaner,
    )
    worker.release_file_fence = AsyncMock(side_effect=lambda **_: events.append("release fence"))
    return worker


@pytest.mark.asyncio
async def test_a_replace_deletes_the_previous_original_before_it_releases_the_fence(tmp_path: Path) -> None:
    path = tmp_path / "2_new.txt"
    path.write_bytes(b"content")
    events: list[str] = []
    cleaner = _ReplacedOriginalCleaner(events)

    async def attach() -> None:
        events.append("attach")

    await _replacing_worker(events, cleaner).process_file(
        task_id="t",
        path=str(path),
        metadata={"file_id": "f1", "source": str(path)},
        partition="p",
        replace=True,
        before_success=attach,
    )

    assert events == ["read source", "commit", "delete old chunks", "delete original", "attach", "release fence"]
    assert cleaner.deleted == [["/data/1_old.pdf"]]


@pytest.mark.asyncio
async def test_a_replace_that_does_not_commit_keeps_the_previous_original(tmp_path: Path) -> None:
    path = tmp_path / "2_new.txt"
    path.write_bytes(b"content")
    events: list[str] = []
    cleaner = _ReplacedOriginalCleaner(events)

    with pytest.raises(RuntimeError, match="Catalog row was not written"):
        await _replacing_worker(events, cleaner, commits=False).process_file(
            task_id="t", path=str(path), metadata={"file_id": "f1"}, partition="p", replace=True
        )

    assert cleaner.deleted == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("replace", "source"), [(False, "/data/1_old.pdf"), (True, None)], ids=["new-file", "no-previous-source"]
)
async def test_nothing_is_deleted_without_a_previous_original(tmp_path: Path, replace: bool, source) -> None:
    path = tmp_path / "2_new.txt"
    path.write_bytes(b"content")
    events: list[str] = []
    cleaner = _ReplacedOriginalCleaner(events, source=source)

    await _replacing_worker(events, cleaner).process_file(
        task_id="t", path=str(path), metadata={"file_id": "f1"}, partition="p", replace=replace
    )

    assert cleaner.deleted == []
    assert ("read source" in events) is replace


# --- The worker reports through TaskStatePort only ------------------------------
#
# The worker runs here with an in-memory port, no TaskStateManager and no Ray:
# what it reports, and what it does with each answer, depends on the port alone.


def _wrapped(cause: Exception) -> RuntimeError:
    try:
        raise cause
    except Exception as exc:
        try:
            raise RuntimeError("remote parse failed") from exc
        except RuntimeError as wrapper:
            return wrapper


class InMemoryTaskState(TaskStatePort):
    def __init__(self, *, started: bool = True, completion: TaskCompletion = "completed", failed: bool = True):
        self.calls: list[tuple[Any, ...]] = []
        self._started, self._completion, self._failed = started, completion, failed

    async def start(self, task: TaskRef) -> bool:
        self.calls.append(("start", task))
        return self._started

    async def complete(self, task: TaskRef, degraded_stages: list[str]) -> TaskCompletion:
        self.calls.append(("complete", task.task_id, list(degraded_stages)))
        return self._completion

    async def fail(self, task: TaskRef, failure: Failure, traceback_text: str, error_reason: str) -> bool:
        self.calls.append(("fail", task.task_id, failure, error_reason))
        return self._failed


class _ExplodingParser:
    def __init__(self, error: Exception | None = None) -> None:
        self._error = error or RuntimeError("parser exploded")

    async def parse(self, document: Document) -> ProcessedDocument:
        raise self._error

    def supported_types(self) -> list[str]:
        return [DocumentType.TEXT.value]


@pytest.fixture
def upload_file(tmp_path: Path) -> str:
    path = tmp_path / "doc.txt"
    path.write_bytes(b"content")
    return str(path)


@pytest.fixture
def sent_callbacks(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    sent = AsyncMock()
    monkeypatch.setattr("services.workers.indexer_actor.send_indexing_callback", sent)
    return sent


def _indexing_pipeline():
    processed = ProcessedDocument(document_id="d1", text_blocks=[TextBlock(text="content")])
    return _make_pipeline(processed, [Chunk(id="c1", text="content", partition="p")])


def _failing_pipeline(error: Exception | None = None):
    return build_indexing_pipeline(
        parser=_ExplodingParser(error), chunker=FakeChunker([]), embedder=FakeEmbedder(), vector_store=FakeVectorStore()
    )


async def _run(worker: IndexerWorker, upload: str) -> dict[str, Any]:
    return await worker.process_file(
        task_id="t1",
        path=upload,
        metadata={"file_id": "f1"},
        partition="p",
        user={"id": 7},
        callback_url="https://client.example/callback",
    )


@pytest.mark.asyncio
async def test_a_success_starts_then_completes_and_sends_the_success_callback(upload_file, sent_callbacks) -> None:
    state = InMemoryTaskState()
    worker = IndexerWorker(pipeline=_indexing_pipeline(), task_state=state, document_repo=FakeDocumentRepo())

    assert (await _run(worker, upload_file))["stored_count"] == 1

    assert state.calls == [
        ("start", TaskRef(task_id="t1", partition="p", file_id="f1", user_id=7)),
        ("complete", "t1", []),
    ]
    assert [call.args[3] for call in sent_callbacks.await_args_list] == ["success"]


@pytest.mark.asyncio
async def test_the_worker_writes_no_task_state_of_its_own(upload_file, sent_callbacks) -> None:
    """The port is the only way the task's state is reported: the jobs row is the adapter's to write."""
    job_repo = _RecordingJobRepo()
    worker = IndexerWorker(
        pipeline=_indexing_pipeline(),
        task_state=InMemoryTaskState(),
        document_repo=FakeDocumentRepo(),
        job_repo=job_repo,
    )

    await _run(worker, upload_file)

    assert job_repo.saved == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "kind", "code"),
    [
        # A dependency outage, wrapped as Ray wraps a remote error: its cause decides.
        (RuntimeError("parse stage failed"), "fatal", "unexpected"),
        (_wrapped(InferenceConnectionError("Cannot reach VLM")), "dependency", "dependency_unavailable"),
        (NoIndexableContentError("nothing to index"), "fatal", "no_indexable_content"),
    ],
)
async def test_a_failure_reaches_the_task_state_classified(upload_file, sent_callbacks, error, kind, code) -> None:
    state = InMemoryTaskState()
    worker = IndexerWorker(pipeline=_failing_pipeline(error), task_state=state)

    with pytest.raises(type(error)):
        await _run(worker, upload_file)

    [failed] = [call for call in state.calls if call[0] == "fail"]
    assert (failed[2].kind, failed[2].error_code) == (kind, code)
    # The callback carries the very same classification.
    [callback] = sent_callbacks.await_args_list
    assert (callback.args[3], callback.kwargs["failure"]) == ("error", failed[2])


@pytest.mark.asyncio
async def test_a_failure_the_task_state_does_not_end_the_task_with_sends_no_callback(
    upload_file, sent_callbacks
) -> None:
    """A cancelled task, a stale attempt, a failure the state retries: no error callback."""
    worker = IndexerWorker(pipeline=_failing_pipeline(), task_state=InMemoryTaskState(failed=False))

    with pytest.raises(RuntimeError, match="parser exploded"):
        await _run(worker, upload_file)

    sent_callbacks.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_failure_whose_outcome_is_unknown_sends_no_callback(upload_file, sent_callbacks) -> None:
    """The state couldn't be reached: whatever settles the task later tells the client, not this worker."""

    class Unreachable(InMemoryTaskState):
        async def fail(self, task: TaskRef, failure: Failure, traceback_text: str, error_reason: str) -> bool:
            raise RuntimeError("task state unreachable")

    worker = IndexerWorker(pipeline=_failing_pipeline(), task_state=Unreachable())

    with pytest.raises(RuntimeError, match="parser exploded"):
        await _run(worker, upload_file)

    sent_callbacks.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_task_cancelled_before_it_started_runs_nothing_and_reports_nothing(upload_file, sent_callbacks) -> None:
    state = InMemoryTaskState(started=False)
    worker = IndexerWorker(pipeline=_indexing_pipeline(), task_state=state, document_repo=FakeDocumentRepo())

    with pytest.raises(RuntimeError, match="cancelled before indexing started"):
        await _run(worker, upload_file)

    assert [call[0] for call in state.calls] == ["start"]
    sent_callbacks.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_cancel_after_the_commit_completes_without_a_callback(upload_file, sent_callbacks) -> None:
    state = InMemoryTaskState(completion="cancelled")
    worker = IndexerWorker(pipeline=_indexing_pipeline(), task_state=state, document_repo=FakeDocumentRepo())

    assert (await _run(worker, upload_file))["stored_count"] == 1

    assert [call[0] for call in state.calls] == ["start", "complete"]
    sent_callbacks.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_rejected_completion_fails_the_run(upload_file, sent_callbacks) -> None:
    state = InMemoryTaskState(completion="rejected")
    worker = IndexerWorker(pipeline=_indexing_pipeline(), task_state=state, document_repo=FakeDocumentRepo())

    with pytest.raises(RuntimeError, match="rejected completion"):
        await _run(worker, upload_file)

    assert [call[0] for call in state.calls] == ["start", "complete", "fail"]
    assert [call.args[3] for call in sent_callbacks.await_args_list] == ["error"]


# ---------------------------------------------------------------------------
# A queue attempt: JobsTaskState and the attempt's fencing token
# ---------------------------------------------------------------------------

QUEUE_OWNER = "host-1-abc"


class _QueueJobs:
    def __init__(self, *, cancel_requested: bool = False, settled: str = "settled", failed: str = "failed") -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.vector_writes: list[dict[str, Any]] = []
        self._cancel_requested = cancel_requested
        self._settled = settled
        self._failed = failed

    @asynccontextmanager
    async def vector_write_guard(self, **kwargs: Any):
        self.vector_writes.append(kwargs)
        yield VectorWrite()

    async def heartbeat_jobs(self, **kwargs: Any) -> dict[str, bool]:
        self.calls.append(("heartbeat_jobs", kwargs))
        return {job_id: self._cancel_requested for job_id, _ in kwargs["claims"]}

    async def settle_job(self, **kwargs: Any) -> str:
        self.calls.append(("settle_job", kwargs))
        return self._settled

    async def fail_job(self, **kwargs: Any) -> str:
        self.calls.append(("fail_job", kwargs))
        return self._failed


class _Callbacks:
    def __init__(self) -> None:
        self.statuses: list[str] = []

    async def __call__(self, url, partition, file_id, status, *args, **kwargs) -> None:
        self.statuses.append(status)


@pytest.fixture
def callbacks(monkeypatch: pytest.MonkeyPatch) -> _Callbacks:
    sent = _Callbacks()
    monkeypatch.setattr("services.workers.indexer_actor.send_indexing_callback", sent)
    return sent


def _queue_file(tmp_path: Path) -> str:
    path = tmp_path / "doc.txt"
    path.write_bytes(b"content")
    return str(path)


async def _run_queue_attempt(worker: IndexerWorker, tmp_path: Path, **kwargs: Any) -> dict[str, Any]:
    return await worker.process_file(
        task_id="job-1",
        path=_queue_file(tmp_path),
        metadata={"file_id": "f1"},
        partition="p",
        callback_url="https://client.example/cb",
        attempt=2,
        fence_holder_id="job-1",
        lease_owner=QUEUE_OWNER,
        **kwargs,
    )


@pytest.mark.asyncio
async def test_a_queue_attempt_tags_its_chunks_and_commits_and_settles_under_its_token(tmp_path, callbacks) -> None:
    jobs = _QueueJobs()
    docs = FakeDocumentRepo()
    pipeline = _indexing_pipeline()
    worker = IndexerWorker(pipeline=pipeline, task_state=JobsTaskState(jobs, lease_seconds=90), document_repo=docs)

    result = await _run_queue_attempt(worker, tmp_path)

    assert result["stored_count"] == 1
    [(chunks, _, _)] = pipeline.vector_store.calls
    assert chunks[0].metadata[INDEXING_TASK_ID_METADATA_KEY] == "job-1"
    assert chunks[0].metadata[INDEXING_ATTEMPT_METADATA_KEY] == 2
    [commit] = docs.add_calls
    assert (commit["queue_attempt"], commit["queue_owner"]) == (2, QUEUE_OWNER)
    [write] = jobs.vector_writes
    assert (write["job_id"], write["attempt"], write["owner"]) == ("job-1", 2, QUEUE_OWNER)
    assert (write["partition"], write["file_id"], write["timeout"]) == ("p", "f1", 120.0)
    assert commit["quota_reservation_id"] == "job-1"
    assert [name for name, _ in jobs.calls] == ["heartbeat_jobs", "settle_job"]
    assert jobs.calls[1][1] == {
        "job_id": "job-1",
        "attempt": 2,
        "owner": QUEUE_OWNER,
        "status": DocumentStatus.COMPLETED,
        "degraded_stages": [],
    }
    assert callbacks.statuses == ["success"]


class _TaggingPipeline:
    async def run(self, row: dict[str, Any]) -> dict[str, Any]:
        row["topic_tags"] = ["finance", "risk"]
        row["stored_count"] = 1
        row["stage"] = "stored"
        return row


@pytest.mark.asyncio
async def test_a_queue_attempt_replaces_its_topic_tags_under_its_token(tmp_path, callbacks) -> None:
    """The tags go through the guarded replace, never the unguarded delete and insert."""
    tags = FakeTopicTagRepo()
    worker = IndexerWorker(
        pipeline=_TaggingPipeline(),
        task_state=JobsTaskState(_QueueJobs(), lease_seconds=90),
        document_repo=FakeDocumentRepo(),
        topic_tag_repo=tags,
    )

    await _run_queue_attempt(worker, tmp_path)

    assert tags.queue_replaced == [
        ("f1", "p", ["finance", "risk"], {"job_id": "job-1", "attempt": 2, "owner": QUEUE_OWNER})
    ]
    assert (tags.deleted, tags.inserted) == ([], [])
    assert callbacks.statuses == ["success"]


@pytest.mark.asyncio
async def test_a_stale_attempt_leaves_the_topic_tags_to_its_successor(tmp_path, callbacks) -> None:
    """Its lease expired after its commit: the guarded replace refuses, and the run ends stale, quietly."""
    tags = FakeTopicTagRepo()
    tags.attempt_holds_job = False
    jobs = _QueueJobs(settled="stale")
    worker = IndexerWorker(
        pipeline=_TaggingPipeline(),
        task_state=JobsTaskState(jobs, lease_seconds=90),
        document_repo=FakeDocumentRepo(),
        topic_tag_repo=tags,
    )

    await _run_queue_attempt(worker, tmp_path)

    assert len(tags.queue_replaced) == 1
    assert (tags.deleted, tags.inserted) == ([], [])
    assert [name for name, _ in jobs.calls] == ["heartbeat_jobs", "settle_job"]
    assert callbacks.statuses == []


@pytest.mark.asyncio
async def test_a_replace_commits_under_the_token_too(tmp_path, callbacks) -> None:
    docs = FakeDocumentRepo()
    worker = IndexerWorker(
        pipeline=_indexing_pipeline(), task_state=JobsTaskState(_QueueJobs(), lease_seconds=90), document_repo=docs
    )

    await _run_queue_attempt(worker, tmp_path, replace=True)

    [commit] = docs.update_calls
    assert (commit["queue_attempt"], commit["queue_owner"]) == (2, QUEUE_OWNER)


@pytest.mark.asyncio
async def test_a_job_cancelled_before_its_start_runs_nothing_and_calls_nothing_back(tmp_path, callbacks) -> None:
    jobs = _QueueJobs(cancel_requested=True)
    docs = FakeDocumentRepo()
    worker = IndexerWorker(
        pipeline=_indexing_pipeline(), task_state=JobsTaskState(jobs, lease_seconds=90), document_repo=docs
    )

    with pytest.raises(RuntimeError, match="cancelled before indexing started"):
        await _run_queue_attempt(worker, tmp_path)

    assert [name for name, _ in jobs.calls] == ["heartbeat_jobs", "settle_job"]
    assert jobs.calls[1][1]["status"] == DocumentStatus.CANCELLED
    assert docs.add_calls == []
    assert callbacks.statuses == []


@pytest.mark.asyncio
async def test_a_stale_attempts_completion_calls_nothing_back(tmp_path, callbacks) -> None:
    worker = IndexerWorker(
        pipeline=_indexing_pipeline(),
        task_state=JobsTaskState(_QueueJobs(settled="stale"), lease_seconds=90),
        document_repo=FakeDocumentRepo(),
    )

    await _run_queue_attempt(worker, tmp_path)

    assert callbacks.statuses == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("outcome", "statuses"), [("failed", ["error"]), ("requeued", []), ("stale", [])])
async def test_a_failed_attempt_removes_only_its_own_chunks(tmp_path, callbacks, outcome, statuses) -> None:
    jobs = _QueueJobs(failed=outcome)
    vectors = FakeVectorStore()
    worker = IndexerWorker(
        pipeline=_StoreFailedPipeline(), task_state=JobsTaskState(jobs, lease_seconds=90), vector_store=vectors
    )

    with pytest.raises(RuntimeError, match="boom"):
        await _run_queue_attempt(worker, tmp_path)

    assert vectors.deleted_filters == [
        {
            "partition": "p",
            "file_id": "f1",
            INDEXING_TASK_ID_METADATA_KEY: "job-1",
            INDEXING_ATTEMPT_METADATA_KEY: 2,
        }
    ]
    [(name, kwargs)] = [call for call in jobs.calls if call[0] == "fail_job"]
    assert (kwargs["attempt"], kwargs["owner"], kwargs["failure"].kind) == (2, QUEUE_OWNER, "fatal")
    assert callbacks.statuses == statuses


@pytest.mark.asyncio
async def test_without_an_attempt_the_cleanup_and_commit_are_the_ray_paths(tmp_path, callbacks) -> None:
    """The Ray path passes no token: its chunks, commit and cleanup carry the task id alone."""
    vectors = FakeVectorStore()
    worker = IndexerWorker(pipeline=_StoreFailedPipeline(), task_state=RayTaskState(_fake_tsm()), vector_store=vectors)
    with pytest.raises(RuntimeError, match="boom"):
        await worker.process_file(task_id="t1", path=_queue_file(tmp_path), metadata={"file_id": "f1"}, partition="p")
    assert vectors.deleted_filters == [{"partition": "p", "file_id": "f1", INDEXING_TASK_ID_METADATA_KEY: "t1"}]

    docs = FakeDocumentRepo()
    pipeline = _indexing_pipeline()
    worker = IndexerWorker(pipeline=pipeline, task_state=RayTaskState(_fake_tsm()), document_repo=docs)
    await worker.process_file(task_id="t2", path=_queue_file(tmp_path), metadata={"file_id": "f2"}, partition="p")
    [commit] = docs.add_calls
    assert "queue_attempt" not in commit and "queue_owner" not in commit
    [(chunks, _, _)] = pipeline.vector_store.calls
    assert INDEXING_ATTEMPT_METADATA_KEY not in chunks[0].metadata


class _Fences:
    """A file fence repository: records the releases a run makes."""

    def __init__(self) -> None:
        self.released: list[tuple[str, str, str]] = []

    async def release(self, *, partition: str, file_id: str, holder_id: str) -> bool:
        self.released.append((partition, file_id, holder_id))
        return True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("pipeline", "jobs"),
    [
        (_indexing_pipeline, _QueueJobs()),
        (_indexing_pipeline, _QueueJobs(settled="stale")),
        (_StoreFailedPipeline, _QueueJobs(failed="failed")),
        (_StoreFailedPipeline, _QueueJobs(failed="requeued")),
        (_StoreFailedPipeline, _QueueJobs(failed="stale")),
    ],
    ids=["completed", "stale-completion", "failed", "requeued", "stale-failure"],
)
async def test_a_queue_attempt_leaves_the_fence_to_its_settle(tmp_path, callbacks, pipeline, jobs) -> None:
    """Every attempt holds the fence under the job's id: releasing it by that id would free a successor's."""
    fences = _Fences()
    worker = IndexerWorker(
        pipeline=pipeline(),
        task_state=JobsTaskState(jobs, lease_seconds=90),
        document_repo=FakeDocumentRepo(),
        file_fence_repo=fences,
    )

    try:
        await _run_queue_attempt(worker, tmp_path)
    except RuntimeError:
        pass

    assert fences.released == []


@pytest.mark.asyncio
@pytest.mark.parametrize("pipeline", [_indexing_pipeline, _StoreFailedPipeline], ids=["completed", "failed"])
async def test_a_ray_task_still_releases_its_fence_before_reporting(tmp_path, callbacks, pipeline) -> None:
    fences = _Fences()
    worker = IndexerWorker(
        pipeline=pipeline(),
        task_state=RayTaskState(_fake_tsm()),
        document_repo=FakeDocumentRepo(),
        file_fence_repo=fences,
    )

    try:
        await worker.process_file(
            task_id="t1",
            path=_queue_file(tmp_path),
            metadata={"file_id": "f1"},
            partition="p",
            fence_holder_id="t1",
        )
    except RuntimeError:
        pass

    assert fences.released == [("p", "f1", "t1")]


@pytest.mark.asyncio
@pytest.mark.parametrize(("attempt", "recorded"), [(3, 3), (None, 1)], ids=["queue-attempt", "ray-task"])
async def test_the_stage_events_carry_the_attempt(tmp_path, callbacks, monkeypatch, attempt, recorded) -> None:
    import services.workers.indexer_actor as indexer_actor

    attempts: list[int] = []

    class _RecordingTracker(indexer_actor.StageTracker):
        def __init__(self, task_id: str, **kwargs: Any) -> None:
            super().__init__(task_id, **kwargs)
            attempts.append(self.attempt)

    monkeypatch.setattr(indexer_actor, "StageTracker", _RecordingTracker)
    task_state = JobsTaskState(_QueueJobs(), lease_seconds=90) if attempt is not None else RayTaskState(_fake_tsm())
    worker = IndexerWorker(pipeline=_indexing_pipeline(), task_state=task_state)

    await worker.process_file(
        task_id="job-1",
        path=_queue_file(tmp_path),
        metadata={"file_id": "f1"},
        partition="p",
        attempt=attempt,
        fence_holder_id="job-1" if attempt is not None else None,
        lease_owner=QUEUE_OWNER if attempt is not None else None,
    )

    assert attempts == [recorded]


# The plan's worker test: the port's two adapters behave the same for the pipeline.


def _ray_adapter(outcome: str) -> tuple[TaskStatePort, dict[str, Any]]:
    tsm = _fake_tsm()
    if outcome == "cancelled-before-start":
        tsm.set_state.remote.return_value = False
    return RayTaskState(tsm), {}


def _jobs_adapter(outcome: str) -> tuple[TaskStatePort, dict[str, Any]]:
    jobs = _QueueJobs(cancel_requested=outcome == "cancelled-before-start")
    return JobsTaskState(jobs, lease_seconds=90), {"attempt": 1, "lease_owner": QUEUE_OWNER, "fence_holder_id": "job-1"}


class _CountingPipeline:
    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.runs = 0

    async def run(self, row: dict[str, Any]) -> dict[str, Any]:
        self.runs += 1
        return await self.inner.run(row)


@pytest.mark.asyncio
@pytest.mark.parametrize("adapter", [_ray_adapter, _jobs_adapter], ids=["ray", "jobs"])
@pytest.mark.parametrize(
    ("outcome", "pipeline", "raises", "statuses", "runs"),
    [
        ("completed", _indexing_pipeline, None, ["success"], 1),
        ("failed", _StoreFailedPipeline, "boom", ["error"], 1),
        ("cancelled-before-start", _indexing_pipeline, "cancelled before indexing started", [], 0),
    ],
)
async def test_both_adapters_run_the_pipeline_the_same_way(
    tmp_path, callbacks, adapter, outcome, pipeline, raises, statuses, runs
) -> None:
    task_state, token = adapter(outcome)
    counted = _CountingPipeline(pipeline())
    docs = FakeDocumentRepo()
    worker = IndexerWorker(pipeline=counted, task_state=task_state, document_repo=docs)
    run = worker.process_file(
        task_id="job-1",
        path=_queue_file(tmp_path),
        metadata={"file_id": "f1"},
        partition="p",
        callback_url="https://client.example/cb",
        **token,
    )

    if raises is None:
        assert (await run)["stored_count"] == 1
    else:
        with pytest.raises(RuntimeError, match=raises):
            await run

    assert counted.runs == runs
    assert len(docs.add_calls) == (1 if outcome == "completed" else 0)
    assert callbacks.statuses == statuses


@pytest.mark.asyncio
async def test_a_stop_requested_ends_the_run_through_the_task_state_without_a_callback(tmp_path, callbacks) -> None:
    """The cancel of a running queue job: the pipeline stops, fail_job ends it CANCELLED, nothing is sent."""
    jobs = _QueueJobs(failed="cancelled")
    docs = FakeDocumentRepo()
    worker = IndexerWorker(
        pipeline=_indexing_pipeline(), task_state=JobsTaskState(jobs, lease_seconds=90), document_repo=docs
    )

    from core.utils.exceptions import IndexingCancelledError

    with pytest.raises(IndexingCancelledError):
        await _run_queue_attempt(worker, tmp_path, stop_requested=lambda: True)

    [(_, failed)] = [call for call in jobs.calls if call[0] == "fail_job"]
    assert failed["error_reason"].startswith("IndexingCancelledError")
    assert docs.add_calls == []
    assert callbacks.statuses == []


@pytest.mark.asyncio
async def test_the_catalog_write_is_announced_after_every_chunk_is_stored(tmp_path, callbacks) -> None:
    """A stopped run removes its chunks unless it reached its catalog write (#1614 review): the hook fires once,
    after the store and before the write, and never for a run stopped before it."""
    jobs = _QueueJobs()
    docs = FakeDocumentRepo()
    pipeline = _indexing_pipeline()
    worker = IndexerWorker(pipeline=pipeline, task_state=JobsTaskState(jobs, lease_seconds=90), document_repo=docs)
    seen: list[tuple[int, int]] = []

    await _run_queue_attempt(
        worker,
        tmp_path,
        on_catalog_write=lambda started: seen.append((started, len(pipeline.vector_store.calls), len(docs.add_calls))),
    )

    assert seen == [(True, 1, 0)]


@pytest.mark.asyncio
async def test_a_run_stopped_before_its_catalog_write_never_announces_it(tmp_path, callbacks) -> None:
    from core.utils.exceptions import IndexingCancelledError

    worker = IndexerWorker(
        pipeline=_indexing_pipeline(),
        task_state=JobsTaskState(_QueueJobs(failed="cancelled"), lease_seconds=90),
        document_repo=FakeDocumentRepo(),
    )
    seen: list[bool] = []

    with pytest.raises(IndexingCancelledError):
        await _run_queue_attempt(worker, tmp_path, stop_requested=lambda: True, on_catalog_write=seen.append)

    assert seen == []


@pytest.mark.asyncio
async def test_a_refused_catalog_write_takes_its_announcement_back(tmp_path, callbacks) -> None:
    """A write refused for a lost fence wrote nothing: the run's chunks are not the file's (#1614 review)."""
    from core.utils.exceptions import FileFenceLostError

    docs = FakeDocumentRepo()

    async def refused(*args, **kwargs):
        raise FileFenceLostError("f1", "p")

    docs.add_file_to_partition = refused
    worker = IndexerWorker(
        pipeline=_indexing_pipeline(),
        task_state=JobsTaskState(_QueueJobs(failed="cancelled"), lease_seconds=90),
        document_repo=docs,
    )
    seen: list[bool] = []

    with pytest.raises(FileFenceLostError):
        await _run_queue_attempt(worker, tmp_path, on_catalog_write=seen.append)

    assert seen == [True, False]


@pytest.mark.parametrize("holder", [None, "", "other-job"])
async def test_invalid_queue_holder_is_rejected_before_start(tmp_path, holder):
    state = AsyncMock()
    worker = IndexerWorker(pipeline=_indexing_pipeline(), task_state=state)
    with pytest.raises(ValueError, match="fence holder"):
        await worker.process_file(
            task_id="job-1",
            path=_queue_file(tmp_path),
            metadata={"file_id": "f1"},
            partition="p",
            attempt=1,
            lease_owner=QUEUE_OWNER,
            fence_holder_id=holder,
        )
    state.start.assert_not_awaited()
    state.fail.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "seen"),
    [
        ("written", [True]),
        ("not-written", [True, False]),
        ("refused", [True, False]),
        ("not-started", [True, False]),
        ("embedder-changed", [True, False]),
        # Failed for another reason (a connection lost on release, after the commit): unknown, not "nothing written".
        ("failed", [True, None]),
        ("still-going", [True, None]),
    ],
)
async def test_a_stop_during_the_catalog_write_lets_it_finish_and_tells_its_outcome(
    tmp_path, callbacks, monkeypatch, outcome, seen
) -> None:
    """Independent review of #1614: a stop that cancelled the write in flight left the announcement standing whatever
    the write did, so a run that wrote nothing kept its chunks beside the attempt that committed. The write now
    finishes, for a bounded time, and one that surely wrote nothing takes the announcement back. One whose outcome
    is unknown (still going, or failed in a way that can follow the commit) says so: removing the chunks could
    remove the file's."""
    import services.workers.indexer_actor as indexer_actor
    from core.utils.exceptions import (
        CatalogWriteNotStartedError,
        EmbedderChangedDuringIndexingError,
        FileFenceLostError,
    )

    monkeypatch.setattr(indexer_actor, "CATALOG_WRITE_WAIT_SECONDS", 0.2 if outcome != "still-going" else 0.05)
    docs = FakeDocumentRepo()
    entered, release = asyncio.Event(), asyncio.Event()

    async def write(**kwargs: Any) -> bool:
        entered.set()
        await release.wait()
        if outcome == "refused":
            raise FileFenceLostError("f1", "p")
        if outcome == "embedder-changed":
            raise EmbedderChangedDuringIndexingError("Embedder changed")
        if outcome == "not-started":
            raise CatalogWriteNotStartedError("The catalog could not be reached to begin the write.")
        if outcome == "failed":
            raise ConnectionResetError("connection lost on release")
        return outcome == "written"

    docs.add_file_to_partition = write
    worker = IndexerWorker(
        pipeline=_indexing_pipeline(),
        task_state=JobsTaskState(_QueueJobs(failed="cancelled"), lease_seconds=90),
        document_repo=docs,
    )
    announced: list[bool] = []
    run = asyncio.create_task(_run_queue_attempt(worker, tmp_path, on_catalog_write=announced.append))
    await asyncio.wait_for(entered.wait(), timeout=5)

    run.cancel()
    if outcome != "still-going":
        # Released after a real delay within the wait, not in the same loop turn: a wait cut short reports the
        # write's outcome as unknown.
        await asyncio.sleep(0.05)
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(run, timeout=5)

    assert announced == seen
    if outcome == "still-going":
        assert len(indexer_actor._outliving_writes) == 1
        release.set()
        await asyncio.sleep(0.01)
        assert not indexer_actor._outliving_writes


@pytest.mark.asyncio
async def test_a_catalog_write_that_never_began_removes_a_queue_attempts_chunks(tmp_path, callbacks) -> None:
    """CodeRabbit on #1614: a write that couldn't get a connection or begin its transaction wrote nothing, as a
    refused one didn't, so the attempt removes its chunks now rather than leaving them to a later attempt."""
    from core.utils.exceptions import CatalogWriteNotStartedError

    docs = FakeDocumentRepo()

    async def never_began(**kwargs: Any) -> bool:
        raise CatalogWriteNotStartedError("The catalog could not be reached to begin the write.")

    docs.add_file_to_partition = never_began
    pipeline = _indexing_pipeline()
    announced: list = []
    worker = IndexerWorker(
        pipeline=pipeline,
        task_state=JobsTaskState(_QueueJobs(failed="requeued"), lease_seconds=90),
        document_repo=docs,
    )

    with pytest.raises(CatalogWriteNotStartedError):
        await _run_queue_attempt(worker, tmp_path, on_catalog_write=announced.append)

    assert announced == [True, False]
    assert pipeline.vector_store.deleted_filters


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("landed", "cleaned"),
    [
        ("committed", False),  # the row carries this run's stamp: the chunks are the file's
        ("nothing", True),  # no row: nothing landed
        ("other-stamp", True),  # a row this write didn't stamp
        ("unreadable", False),  # can't tell: the chunks stay
    ],
)
async def test_a_ray_tasks_catalog_write_that_raises_keeps_its_chunks_when_the_row_landed(
    tmp_path, callbacks, landed, cleaned
) -> None:
    """#1638: a Ray task's write can commit and then raise (a connection lost on its release). Its failure path
    reads the row back under the file's fence before removing anything: a row stamped with this run's ``indexed_at``
    means the write landed, and removing the chunks would leave an indexed file nothing can find."""
    from datetime import UTC, datetime

    docs = FakeDocumentRepo()

    async def lost(**kwargs: Any) -> bool:
        key = (kwargs["partition"], kwargs["file_id"])
        if landed == "committed":
            docs.recorded[key] = kwargs["indexed_at"]
        elif landed == "other-stamp":
            docs.recorded[key] = datetime(2020, 1, 1, tzinfo=UTC)
        raise ConnectionResetError("connection lost on release")

    async def unreadable(*args):
        raise ConnectionResetError("still down")

    docs.add_file_to_partition = lost
    if landed == "unreadable":
        docs.catalog_write_landed = unreadable
    pipeline = _indexing_pipeline()
    worker = IndexerWorker(pipeline=pipeline, task_state=RayTaskState(_fake_tsm()), document_repo=docs)

    attach = AsyncMock()
    run = worker.process_file(
        task_id="t-1",
        path=_queue_file(tmp_path),
        metadata={"file_id": "f1"},
        partition="p",
        before_success=attach,
        # The read-back needs the file's fence, as the Postgres contract requires a holder to prove the write.
        fence_holder_id="t-1",
    )
    if landed == "committed":
        await run
        attach.assert_awaited_once()
    else:
        with pytest.raises(ConnectionResetError):
            await run
        attach.assert_not_awaited()

    assert bool(pipeline.vector_store.deleted_filters) is cleaned


@pytest.mark.asyncio
async def test_a_ray_tasks_unprovable_catalog_read_keeps_its_chunks(tmp_path, callbacks) -> None:
    """Without a fence holder (or a stamp), the read-back can't prove the write either way: the Postgres contract
    answers None, and the chunks stay rather than risk removing an indexed file's."""
    docs = FakeDocumentRepo()

    async def lost(**kwargs: Any) -> bool:
        raise ConnectionResetError("connection lost on release")

    docs.add_file_to_partition = lost
    pipeline = _indexing_pipeline()
    worker = IndexerWorker(pipeline=pipeline, task_state=RayTaskState(_fake_tsm()), document_repo=docs)

    with pytest.raises(ConnectionResetError):
        await worker.process_file(task_id="t-1", path=_queue_file(tmp_path), metadata={"file_id": "f1"}, partition="p")

    assert not pipeline.vector_store.deleted_filters


@pytest.mark.asyncio
@pytest.mark.parametrize(("queue", "cleaned"), [(True, False), (False, True)], ids=["queue", "ray"])
async def test_a_catalog_write_that_raises_after_a_possible_commit_keeps_a_queue_attempts_chunks(
    tmp_path, callbacks, queue, cleaned
) -> None:
    """CodeRabbit on #1614: a write can commit and then raise (a connection lost on its release). A queue attempt
    then keeps its chunks: the next attempt keeps them if the catalog names the job, and removes them otherwise. A
    Ray task reads the row back: here no row was written, so it removes them (the other cases:
    test_a_ray_tasks_catalog_write_that_raises_keeps_its_chunks_when_the_row_landed)."""
    docs = FakeDocumentRepo()

    async def lost(**kwargs: Any) -> bool:
        raise ConnectionResetError("connection lost on release")

    docs.add_file_to_partition = lost
    pipeline = _indexing_pipeline()
    announced: list = []
    if queue:
        worker = IndexerWorker(
            pipeline=pipeline,
            task_state=JobsTaskState(_QueueJobs(failed="requeued"), lease_seconds=90),
            document_repo=docs,
        )
        run = _run_queue_attempt(worker, tmp_path, on_catalog_write=announced.append)
    else:
        worker = IndexerWorker(pipeline=pipeline, task_state=RayTaskState(_fake_tsm()), document_repo=docs)
        run = worker.process_file(
            task_id="t-1",
            path=_queue_file(tmp_path),
            metadata={"file_id": "f1"},
            partition="p",
            # A Ray task that holds the file's fence: the read-back can prove the write.
            fence_holder_id="t-1",
        )

    with pytest.raises(ConnectionResetError):
        await run

    assert bool(pipeline.vector_store.deleted_filters) is cleaned
    if queue:
        assert announced == [True, None]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("queue", "replace", "recorded"),
    [(True, False, ["ws-1", "ws-2"]), (False, False, None), (True, True, None)],
    ids=["queue-insert", "ray", "queue-replace"],
)
async def test_a_queue_insert_records_the_workspaces_its_attachment_is_for(queue, replace, recorded) -> None:
    """#1645: the queue's commit records the workspaces its attachment is for, so a later attempt finishes it rather
    than replays it. The Ray path has no later attempt, and a replace attaches nothing."""
    from services.workers.indexer_actor import _write_catalog_record

    docs = FakeDocumentRepo()
    token = {"fence_holder_id": "job-1", "queue_attempt": 1, "queue_owner": "worker-a"} if queue else {}

    assert await _write_catalog_record(
        doc_repo=docs,
        metadata={"file_id": "f1"},
        task_id="job-1",
        partition="p",
        user=None,
        replace=replace,
        indexation_config=None,
        workspace_ids=["ws-1", "ws-2"],
        **token,
    )

    [call] = docs.update_calls if replace else docs.add_calls
    assert call.get("queue_workspace_ids") == recorded
