from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from core.models.chunk import Chunk
from core.models.document import Document, DocumentType, ProcessedDocument, TextBlock
from core.models.stage_progress import (
    StageEventStatus,
    StageProgressCoverage,
    StageProgressWriteResult,
)
from core.utils.error_summary import failure_reason_from_exception
from core.utils.exceptions import FileFenceLostError, NoIndexableContentError, PipelineError
from loguru import logger
from ray.exceptions import ActorUnavailableError
from services.workers.indexer_actor import (
    IndexerWorker,
    _cleanup_abandoned_queue_vectors,
    _cleanup_indexed_vectors,
    _load_document,
)
from services.workers.pipeline_builder import (
    REPLACE_OLD_CHUNK_COLLECTION_ROW_KEY,
    REPLACE_OLD_CHUNK_IDS_ROW_KEY,
    build_indexing_pipeline,
)

# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _keep_unit_file_reads_inside_the_test_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    """Avoid the workspace sandbox's blocked filesystem reads in executor threads.

    These tests assert indexing behavior, not executor scheduling. Production
    continues to offload file reads through ``asyncio.to_thread``.
    """

    async def run_inline(function, /, *args, **kwargs):
        return function(*args, **kwargs)

    monkeypatch.setattr("services.workers.indexer_actor.asyncio.to_thread", run_inline)


@pytest.mark.asyncio
async def test_stale_attempt_cleanup_uses_the_trusted_claim_not_metadata() -> None:
    vector_store = SimpleNamespace(
        collection_exists=AsyncMock(return_value=True),
        delete_by_filter=AsyncMock(),
    )

    await _cleanup_indexed_vectors(
        vector_store=vector_store,
        collection="default",
        metadata={"file_id": "file-1", "attempt": 99},
        partition="tenant-a",
        task_id="task-1",
        queue_attempt=4,
    )

    vector_store.delete_by_filter.assert_awaited_once_with(
        {
            "partition": "tenant-a",
            "file_id": "file-1",
            "_openrag_indexing_task_id": "task-1",
            "_openrag_indexing_attempt": 4,
        }
    )


@pytest.mark.asyncio
async def test_legacy_cleanup_ignores_caller_supplied_attempt_metadata() -> None:
    vector_store = SimpleNamespace(
        collection_exists=AsyncMock(return_value=True),
        delete_by_filter=AsyncMock(),
    )

    await _cleanup_indexed_vectors(
        vector_store=vector_store,
        collection="default",
        metadata={"file_id": "file-1", "attempt": 4},
        partition="tenant-a",
        task_id="task-1",
    )

    vector_store.delete_by_filter.assert_awaited_once_with(
        {
            "partition": "tenant-a",
            "file_id": "file-1",
            "_openrag_indexing_task_id": "task-1",
        }
    )


@pytest.mark.asyncio
async def test_abandoned_attempt_cleanup_preserves_committed_vector_revision() -> None:
    vector_store = SimpleNamespace(
        collection_exists=AsyncMock(return_value=True),
        delete_by_filter=AsyncMock(),
    )

    await _cleanup_abandoned_queue_vectors(
        vector_store=vector_store,
        collection="default",
        partition="tenant-a",
        file_id="file-1",
        task_id="task-1",
        before_attempt=4,
        keep_attempt=3,
    )

    vector_store.delete_by_filter.assert_awaited_once_with(
        {
            "partition": "tenant-a",
            "file_id": "file-1",
            "_openrag_indexing_task_id": "task-1",
            "expr": "_openrag_indexing_attempt < 4 and _openrag_indexing_attempt != 3",
        }
    )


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
    ) -> int:
        self.calls.append((chunks, collection, indexed_at))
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
    def __init__(self) -> None:
        self.add_calls: list[dict[str, Any]] = []
        self.update_calls: list[dict[str, Any]] = []

    async def add_file_to_partition(self, **kwargs: Any) -> bool:
        self.add_calls.append(kwargs)
        return True

    async def update_file_in_partition(self, **kwargs: Any) -> bool:
        self.update_calls.append(kwargs)
        return True


class FakeTopicTagRepo:
    def __init__(self) -> None:
        self.deleted: list[tuple[str, str]] = []
        self.inserted: list[list[dict[str, str]]] = []

    async def delete_by_document(self, document_id: str, partition: str) -> int:
        self.deleted.append((document_id, partition))
        return 0

    async def bulk_insert(self, tags: list[dict]) -> int:
        self.inserted.append(tags)
        return len(tags)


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

    worker = IndexerWorker(pipeline=pipeline, task_state_manager=tsm)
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
async def test_process_file_recovers_matching_catalog_commit_without_reindexing() -> None:
    pipeline = AsyncMock()
    tsm = _fake_tsm()

    async def run_with_live_attempt(**kwargs):
        return await kwargs["operation"]()

    document_repo = SimpleNamespace(
        run_with_live_queue_attempt=AsyncMock(side_effect=run_with_live_attempt),
        get_queue_catalog_commit=AsyncMock(
            return_value={
                "indexed_by_job": "job-1",
                "indexed_by_attempt": 1,
                "indexed_at": datetime.now(),
                "chunk_count": 2,
                "file_metadata": {"degraded_stages": []},
                "indexation_config": {},
                "indexed_topic_tags": ["finance"],
            }
        ),
        get_pending_queue_vector_cleanups=AsyncMock(
            return_value=[
                {
                    "id": 8,
                    "collection_name": "default",
                    "chunk_ids": ["old-chunk-1", "old-chunk-2"],
                }
            ]
        ),
        complete_queue_vector_cleanup=AsyncMock(return_value=True),
    )
    topic_tag_repo = SimpleNamespace(replace_for_queue_attempt=AsyncMock(return_value=True))
    vector_store = SimpleNamespace(
        collection_exists=AsyncMock(return_value=True),
        delete_by_filter=AsyncMock(),
        delete=AsyncMock(return_value=2),
        publish_staged_attempt=AsyncMock(return_value=2),
    )

    class QueueJobRepo:
        async def settle_job(self, **_kwargs):
            return True

        async def write_stage_progress(self, *, events, summaries, **_kwargs):
            return StageProgressWriteResult(
                coverage=[
                    StageProgressCoverage(
                        task_id=summary.task_id,
                        attempt=summary.attempt,
                        persisted_through_sequence=summary.expected_final_sequence or 0,
                    )
                    for summary in summaries
                ]
            )

    worker = IndexerWorker(
        pipeline=pipeline,
        task_state_manager=tsm,
        document_repo=document_repo,
        topic_tag_repo=topic_tag_repo,
        vector_store=vector_store,
        job_repo=QueueJobRepo(),
    )

    result = await worker.process_file(
        task_id="job-1",
        path="/path/that/is/not/needed/after/catalog-commit",
        metadata={"file_id": "file-1", "attempt": 2, "lease_owner": "worker-2"},
        partition="tenant-a",
        fence_holder_id="job-1",
        queue_attempt=2,
        queue_owner="worker-2",
    )

    assert result["stored_count"] == 2
    assert result["stage"] == "catalog_recovered"
    pipeline.run.assert_not_called()
    document_repo.get_queue_catalog_commit.assert_awaited_once_with("file-1", "tenant-a")
    assert document_repo.run_with_live_queue_attempt.await_count == 3
    vector_store.publish_staged_attempt.assert_awaited_once_with(
        partition="tenant-a",
        file_id="file-1",
        task_id="job-1",
        attempt=1,
        collection="default",
    )
    document_repo.get_pending_queue_vector_cleanups.assert_awaited_once_with(job_id="job-1", attempt=1)
    vector_store.delete.assert_awaited_once_with(["old-chunk-1", "old-chunk-2"], "default")
    document_repo.complete_queue_vector_cleanup.assert_awaited_once_with(8)
    vector_store.delete_by_filter.assert_awaited_once_with(
        {
            "partition": "tenant-a",
            "file_id": "file-1",
            "_openrag_indexing_task_id": "job-1",
            "expr": "_openrag_indexing_attempt < 2 and _openrag_indexing_attempt != 1",
        }
    )
    topic_tag_repo.replace_for_queue_attempt.assert_awaited_once_with(
        document_id="file-1",
        partition="tenant-a",
        tags=["finance"],
        job_id="job-1",
        attempt=2,
        owner="worker-2",
    )
    tsm.complete_with_degraded_stages.remote.assert_not_awaited()
    await worker.close_stage_writer()


@pytest.mark.asyncio
async def test_stale_queue_attempt_does_not_change_task_state_or_send_error_callback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tsm = _fake_tsm()
    document_repo = SimpleNamespace(
        run_with_live_queue_attempt=AsyncMock(side_effect=FileFenceLostError("job-1", "queue-attempt")),
    )

    class QueueJobRepo:
        async def settle_job(self, **_kwargs):
            return False

        async def write_stage_progress(self, *, events, summaries, **_kwargs):
            return StageProgressWriteResult()

    callback = AsyncMock()
    monkeypatch.setattr("services.workers.indexer_actor.send_indexing_callback", callback)
    worker = IndexerWorker(
        pipeline=AsyncMock(),
        task_state_manager=tsm,
        document_repo=document_repo,
        job_repo=QueueJobRepo(),
    )

    with pytest.raises(FileFenceLostError):
        await worker.process_file(
            task_id="job-1",
            path="unused",
            metadata={"file_id": "file-1"},
            partition="tenant-a",
            fence_holder_id="job-1",
            queue_attempt=3,
            queue_owner="stale-owner",
            callback_url="https://callback.invalid",
        )

    tsm.set_state.remote.assert_not_awaited()
    tsm.set_failed_if_not_cancelled.remote.assert_not_awaited()
    callback.assert_not_awaited()
    await worker.close_stage_writer()


@pytest.mark.asyncio
async def test_process_file_stops_when_task_was_cancelled_before_start(tmp_path: Path) -> None:
    path = tmp_path / "doc.txt"
    path.write_bytes(b"content")
    pipeline = AsyncMock()
    tsm = _fake_tsm()
    tsm.set_state.remote.return_value = False

    worker = IndexerWorker(pipeline=pipeline, task_state_manager=tsm)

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

    worker = IndexerWorker(pipeline=pipeline, task_state_manager=tsm)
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
    worker = IndexerWorker(pipeline=RecordingPipeline(), task_state_manager=tsm)

    await worker.process_file(
        task_id="t1",
        path=str(path),
        metadata={"file_id": "f1"},
        partition="p",
    )

    assert captured["task_id"] == "t1"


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
    worker = IndexerWorker(pipeline=pipeline, task_state_manager=tsm)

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
    worker = IndexerWorker(pipeline=_StoreFailedPipeline(), task_state_manager=tsm)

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
    worker = IndexerWorker(pipeline=pipeline, task_state_manager=tsm)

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
        task_state_manager=tsm,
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
        "https://cozy.example.com/callback", "p", "f-empty", "error", metadata, callback_token=None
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
        task_state_manager=_fake_tsm(),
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
    worker = IndexerWorker(pipeline=pipeline, task_state_manager=_fake_tsm())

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

    logs = await _logs_of_failing_file(IndexerWorker(pipeline=_ExplodingPipeline(), task_state_manager=tsm), tmp_path)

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

    logs = await _logs_of_failing_file(IndexerWorker(pipeline=_ExplodingPipeline(), task_state_manager=tsm), tmp_path)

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
        IndexerWorker(pipeline=_StoreFailedPipeline(), task_state_manager=tsm), tmp_path, match="cleanup down"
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
        IndexerWorker(pipeline=_StoreFailedPipeline(), task_state_manager=tsm),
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
        IndexerWorker(pipeline=_ExplodingPipeline(), task_state_manager=_fake_tsm()),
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
    worker = IndexerWorker(pipeline=pipeline, task_state_manager=tsm)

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
    worker = IndexerWorker(pipeline=pipeline, task_state_manager=tsm)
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
        task_state_manager=_fake_tsm(),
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
    worker = IndexerWorker(pipeline=pipeline, task_state_manager=_fake_tsm(), document_repo=repo)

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
        task_state_manager=_fake_tsm(),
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
        task_state_manager=_fake_tsm(),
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
        task_state_manager=_fake_tsm(),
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
        task_state_manager=tsm,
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
        task_state_manager=_fake_tsm(),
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
async def test_process_file_deletes_replaced_chunks_after_catalog_update(tmp_path: Path) -> None:
    path = tmp_path / "doc.txt"
    path.write_bytes(b"content")

    class ReplacePipeline:
        async def run(self, row: dict[str, Any]) -> dict[str, Any]:
            row["stored_count"] = 1
            row["stage"] = "stored"
            row[REPLACE_OLD_CHUNK_COLLECTION_ROW_KEY] = "default"
            row[REPLACE_OLD_CHUNK_IDS_ROW_KEY] = ["old-1", "old-2"]
            return row

    repo = FakeDocumentRepo()
    vector_store = FakeVectorStore()
    worker = IndexerWorker(
        pipeline=ReplacePipeline(),
        task_state_manager=_fake_tsm(),
        document_repo=repo,
        vector_store=vector_store,
    )

    await worker.process_file(
        task_id="t-replace",
        path=str(path),
        metadata={"file_id": "f1"},
        partition="p",
        replace=True,
    )

    assert len(repo.update_calls) == 1
    assert vector_store.deleted_ids == [(["old-1", "old-2"], "default")]
    assert vector_store.deleted_filters == []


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
        task_state_manager=_fake_tsm(),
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
        task_state_manager=_fake_tsm(),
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
    worker = IndexerWorker(pipeline=_make_pipeline(processed, chunks), task_state_manager=_fake_tsm())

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


@pytest.mark.parametrize("holder_outcome", ["cancelled", "failed"])
@pytest.mark.asyncio
async def test_replacement_callback_handoff_suppresses_cancelled_holder_and_reports_replacement_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, holder_outcome: str
) -> None:
    path = tmp_path / "doc.txt"
    path.write_bytes(b"content")
    processed = ProcessedDocument(document_id="d1", text_blocks=[TextBlock(text="content")])
    chunks = [Chunk(id="c1", text="content", partition="p")]
    callback = AsyncMock()
    monkeypatch.setattr("services.workers.indexer_actor.send_indexing_callback", callback)

    holder_tsm = _fake_tsm()
    if holder_outcome == "cancelled":
        holder_tsm.complete_with_degraded_stages.remote.return_value = "cancelled"
        holder = IndexerWorker(pipeline=_make_pipeline(processed, chunks), task_state_manager=holder_tsm)
        await holder.process_file(
            task_id="holder-job",
            path=str(path),
            metadata={"file_id": "f1"},
            partition="p",
            callback_url="https://old.example/callback",
            callback_token="old-token",
        )
        callback.assert_not_awaited()
    else:

        class FailingPipeline:
            async def run(self, _row: dict[str, Any]) -> dict[str, Any]:
                raise RuntimeError("holder failed")

        holder = IndexerWorker(pipeline=FailingPipeline(), task_state_manager=holder_tsm)
        with pytest.raises(RuntimeError, match="holder failed"):
            await holder.process_file(
                task_id="holder-job",
                path=str(path),
                metadata={"file_id": "f1"},
                partition="p",
                callback_url="https://old.example/callback",
                callback_token="old-token",
            )
        callback.assert_awaited_once_with(
            "https://old.example/callback", "p", "f1", "error", {"file_id": "f1"}, callback_token="old-token"
        )

    replacement = IndexerWorker(pipeline=_make_pipeline(processed, chunks), task_state_manager=_fake_tsm())
    await replacement.process_file(
        task_id="replacement-job",
        path=str(path),
        metadata={"file_id": "f1"},
        partition="p",
        callback_url="https://new.example/callback",
        callback_token="new-token",
    )

    assert callback.await_count == (1 if holder_outcome == "cancelled" else 2)
    assert callback.await_args_list[-1].args == (
        "https://new.example/callback",
        "p",
        "f1",
        "success",
        {"file_id": "f1"},
    )
    assert callback.await_args_list[-1].kwargs == {"callback_token": "new-token"}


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
    worker = IndexerWorker(pipeline=_make_pipeline(processed, chunks), task_state_manager=tsm)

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
    worker = IndexerWorker(pipeline=_make_pipeline(processed, chunks), task_state_manager=tsm)
    callback_mock = AsyncMock()
    monkeypatch.setattr("services.workers.indexer_actor.send_indexing_callback", callback_mock)

    async def _completion_unavailable(submit, task_description: str = ""):
        if "complete_with_degraded_stages" in task_description:
            raise RuntimeError("task state completion did not recover")
        return await submit()

    monkeypatch.setattr(
        "services.workers.indexer_actor.retry_idempotent_ray_actor_method",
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
    worker = IndexerWorker(pipeline=_make_pipeline(processed, chunks), task_state_manager=tsm)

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
    from core.models.catalog import DocumentStatus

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
        task_state_manager=tsm,
        document_repo=FakeDocumentRepo(),
        job_repo=job_repo,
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
        task_state_manager=tsm,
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
    worker = IndexerWorker(pipeline=pipeline, task_state_manager=_fake_tsm())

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
        "https://cozy.example.com/callback", "p", "f1", "error", metadata, callback_token=None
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
    worker = IndexerWorker(pipeline=pipeline, task_state_manager=_fake_tsm())

    callback_mock = AsyncMock()
    monkeypatch.setattr("services.workers.indexer_actor.send_indexing_callback", callback_mock)

    async def _serializing_ok_report_fails(submit, task_description: str = "") -> None:
        if "SERIALIZING" in task_description:
            return None
        raise RuntimeError("tsm unreachable")

    monkeypatch.setattr(
        "services.workers.indexer_actor.retry_idempotent_ray_actor_method",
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
        "https://cozy.example.com/callback", "p", "f1", "error", metadata, callback_token=None
    )


@pytest.mark.asyncio
async def test_process_file_success_forwards_callback_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The uploader's token must reach the sender, or the status is lost to a 401."""
    path = tmp_path / "doc.txt"
    path.write_bytes(b"content")
    processed = ProcessedDocument(document_id="d1", text_blocks=[TextBlock(text="content")])
    chunks = [Chunk(id="c1", text="content", partition="p")]
    worker = IndexerWorker(pipeline=_make_pipeline(processed, chunks), task_state_manager=_fake_tsm())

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
    worker = IndexerWorker(pipeline=pipeline, task_state_manager=_fake_tsm())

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
        "https://cozy.example.com/ai/index/status", "p", "f1", "error", metadata, callback_token="jwt-token"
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
        task_state_manager=tsm,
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
        task_state_manager=_fake_tsm(),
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
        task_state_manager=_fake_tsm(),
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

    tsm = _fake_tsm()
    vector_store = FakeVectorStore()
    worker = IndexerWorker(
        pipeline=StoredPipeline(),
        task_state_manager=tsm,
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
        task_state_manager=_fake_tsm(),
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
        task_state_manager=_fake_tsm(),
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
        task_state_manager=_fake_tsm(),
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
        task_state_manager=_fake_tsm(),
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
        task_state_manager=tsm,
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
    worker = IndexerWorker(pipeline=pipeline, task_state_manager=tsm)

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
        "https://cozy.example.com/ai/index/status", "p", "f1", "error", metadata, callback_token="jwt"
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
    from core.models.catalog import DocumentStatus

    path = tmp_path / "doc.txt"
    path.write_bytes(b"content")
    processed = ProcessedDocument(document_id="d1", text_blocks=[TextBlock(text="content")])
    chunks = [Chunk(id="c1", text="content", partition="p")]
    repo = _RecordingJobRepo()

    worker = IndexerWorker(
        pipeline=_make_pipeline(processed, chunks),
        task_state_manager=_fake_tsm(),
        job_repo=repo,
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
        task_state_manager=tsm,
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
        task_state_manager=_fake_tsm(),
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
        task_state_manager=_fake_tsm(),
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

    worker = IndexerWorker(pipeline=AsyncMock(), task_state_manager=tsm, job_repo=repo)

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
        task_state_manager=_fake_tsm(),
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
        task_state_manager=_fake_tsm(),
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
        task_state_manager=_fake_tsm(),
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
        task_state_manager=_fake_tsm(),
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
        task_state_manager=tsm,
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
        task_state_manager=tsm,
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
    worker = IndexerWorker(pipeline=MagicMock(), task_state_manager=_fake_tsm(), file_fence_repo=fences)

    await asyncio.wait_for(worker.keep_file_fence_alive(partition="p", file_id="f1", holder_id="t"), timeout=5)

    assert fences.renew.await_count == 4
    fences.renew.assert_awaited_with(
        partition="p", file_id="f1", holder_id="t", ttl_seconds=module.FILE_FENCE_TTL_SECONDS
    )


@pytest.mark.asyncio
async def test_keep_file_fence_alive_is_a_no_op_without_a_fence() -> None:
    fences = SimpleNamespace(renew=AsyncMock())
    worker = IndexerWorker(pipeline=MagicMock(), task_state_manager=_fake_tsm(), file_fence_repo=fences)

    await asyncio.wait_for(worker.keep_file_fence_alive(partition="p", file_id="f1", holder_id=None), timeout=1)

    fences.renew.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(("holder", "expected"), [("t", True), ("delete-1", False), (None, False)])
async def test_holds_file_fence_compares_the_current_holder(holder, expected) -> None:
    current = None if holder is None else SimpleNamespace(holder_id=holder)
    fences = SimpleNamespace(get=AsyncMock(return_value=current))
    worker = IndexerWorker(pipeline=MagicMock(), task_state_manager=_fake_tsm(), file_fence_repo=fences)

    assert await worker.holds_file_fence(partition="p", file_id="f1", holder_id="t") is expected


@pytest.mark.asyncio
async def test_holds_file_fence_without_fences_is_always_true() -> None:
    worker = IndexerWorker(pipeline=MagicMock(), task_state_manager=_fake_tsm())

    assert await worker.holds_file_fence(partition="p", file_id="f1", holder_id=None) is True


# --- the original a replace leaves behind --------------------------------------------


class _ReplacedOriginalCleaner:
    """Stands in for OriginalsCleaner: names the row's current source, records the deletes."""

    def __init__(self, events: list[str], source: str | None = "/data/1_old.pdf") -> None:
        self.events = events
        self.source = source
        self.deleted: list[list[str]] = []

    async def source_of(self, file_id: str, partition: str) -> str | None:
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
        task_state_manager=_fake_tsm(),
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
