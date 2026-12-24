import asyncio
import inspect
import re
from contextlib import asynccontextmanager
from typing import Any

import pytest
from core.config.indexation_pipeline import IndexationPipelineConfig
from core.indexing.contextualize import ChunkContextualizer
from core.indexing.topic_tags import TopicTagger
from core.models.chunk import Chunk
from core.models.document import Document, DocumentType, ImageBlock, ProcessedDocument, TextBlock
from core.models.stage_progress import StageEventStatus, StageFailureEffect
from core.ports.object_store import ObjectStore
from core.prompts.vlm_prompt_builder import wrap_caption
from core.utils import object_keys
from core.utils.exceptions import (
    ConfigError,
    InferenceError,
    NoIndexableContentError,
    ObjectStoreError,
    PipelineError,
)
from services.inference import runtime as runtime_module
from services.storage.fs_object_store import FsObjectStore
from services.workers import pipeline_builder as pipeline_builder_module
from services.workers.pipeline_builder import build_indexing_pipeline
from services.workers.stage_tracker import StageTracker
from services.workers.stages import caption as caption_module


@pytest.fixture(autouse=True)
def _noop_vlm_semaphore(monkeypatch):
    """Stub the cluster-wide VLM semaphore so caption tests don't boot Ray."""

    @asynccontextmanager
    async def _noop():
        yield

    monkeypatch.setattr(caption_module, "get_vlm_semaphore", _noop)


@pytest.fixture(autouse=True)
def _stub_language_detector(monkeypatch):
    """Keep these tests off the real language detector and its model download."""
    monkeypatch.setattr(runtime_module, "detect_language", lambda _text, **_kwargs: "en")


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
    def __init__(self, chunks: list[Chunk], error: Exception | None = None) -> None:
        self.chunks = chunks
        self.error = error
        self.calls: list[tuple[ProcessedDocument, str]] = []

    def chunk(self, document: ProcessedDocument, partition: str = "default") -> list[Chunk]:
        self.calls.append((document, partition))
        if self.error is not None:
            raise self.error
        return self.chunks


class FakeEmbedder:
    def __init__(self, vectors: list[list[float]]) -> None:
        self.vectors = vectors
        self.calls: list[list[str]] = []

    async def embed(self, texts: list[str]) -> list[list[float]]:
        self.calls.append(texts)
        return self.vectors


class FakeVectorStore:
    def __init__(self) -> None:
        self.calls: list[tuple[list[Chunk], str]] = []
        self.ensure_calls: list[tuple[str, int]] = []

    async def upsert(
        self,
        chunks: list[Chunk],
        collection: str = "default",
        *,
        indexed_at=None,
        vector_field=None,
        protected_metadata=None,
    ) -> int:
        self.calls.append((chunks, collection))
        return len(chunks)

    async def ensure_collection(self, name: str, dimension: int, **kwargs) -> None:
        self.ensure_calls.append((name, dimension))


class FakeVLM:
    def __init__(self) -> None:
        self.calls: list[bytes] = []
        self.prompts: list[str | None] = []

    async def caption_image(self, image_bytes: bytes, prompt: str | None = None) -> str:
        self.calls.append(image_bytes)
        self.prompts.append(prompt)
        return "caption"


class FakeContextualizer:
    def __init__(self) -> None:
        self.calls: list[tuple[list[Chunk], str, str]] = []

    async def contextualize(
        self,
        chunks,
        *,
        filename: str = "",
        lang: str = "en",
        system_prompt: str | None = None,
        on_failure=None,
    ) -> list[Chunk]:
        self.calls.append((list(chunks), filename, lang))
        return [chunk.model_copy(update={"text": f"ctx {chunk.text}", "context": "ctx"}) for chunk in chunks]


class FakeTopicTagger:
    def __init__(self, tags: list[str] | None = None) -> None:
        self.tags = tags or ["finance", "risk"]
        self.calls: list[tuple[list[Chunk], str, int, str]] = []

    async def tag(
        self,
        chunks,
        *,
        filename: str = "",
        max_tags: int = 7,
        lang: str = "en",
        system_prompt: str | None = None,
        on_failure=None,
    ) -> list[str]:
        self.calls.append((list(chunks), filename, max_tags, lang))
        return self.tags


@pytest.mark.asyncio
async def test_pipeline_runs_required_stages_in_order_and_keeps_row_object():
    document = Document(filename="note.txt", text="hello", partition="tenant-a")
    processed = ProcessedDocument(document_id=document.id, text_blocks=[TextBlock(text="hello")])
    chunks = [Chunk(id="c1", text="hello", partition="tenant-a")]
    parser = FakeParser(processed)
    chunker = FakeChunker(chunks)
    embedder = FakeEmbedder([[1.0, 0.0]])
    vector_store = FakeVectorStore()
    pipeline = build_indexing_pipeline(
        parser=parser,
        chunker=chunker,
        embedder=embedder,
        vector_store=vector_store,
    )
    row = {"document": document, "partition": "tenant-a", "token": "secret"}

    result = await pipeline.run(row)

    assert result is row
    assert parser.calls == [document]
    assert chunker.calls == [(processed, "tenant-a")]
    assert embedder.calls == [["hello"]]
    assert vector_store.ensure_calls == [("default", 2)]
    assert vector_store.calls == [(row["chunks"], "default")]
    assert row["stage"] == "stored"
    assert row["stored_count"] == 1
    assert row["chunks"][0].embedding == [1.0, 0.0]
    assert "token" not in row


@pytest.mark.asyncio
async def test_pipeline_stage_timeline_contains_only_stages_that_are_entered() -> None:
    document = Document(filename="note.txt", text="hello", partition="tenant-a")
    processed = ProcessedDocument(document_id=document.id, text_blocks=[TextBlock(text="hello")])
    pipeline = build_indexing_pipeline(
        parser=FakeParser(processed),
        chunker=FakeChunker([Chunk(id="c1", text="hello", partition="tenant-a")]),
        embedder=FakeEmbedder([[1.0, 0.0]]),
        vector_store=FakeVectorStore(),
    )
    observed = []
    tracker = StageTracker("task-optional-stage", deliver=lambda event, summary, tail: observed.append(event) or True)

    await pipeline.run({"document": document, "partition": "tenant-a"}, stage_tracker=tracker)

    events = [event for event in observed if event is not None]
    assert [event.stage_id for event in events if event.status is StageEventStatus.STARTED] == [
        "parse",
        "chunk",
        "embed",
        "store",
    ]
    assert all(event.status in {StageEventStatus.STARTED, StageEventStatus.COMPLETED} for event in events)


@pytest.mark.asyncio
async def test_pipeline_tracking_error_does_not_replace_stage_failure() -> None:
    document = Document(filename="note.txt", text="hello", partition="tenant-a")
    processed = ProcessedDocument(document_id=document.id, text_blocks=[TextBlock(text="hello")])
    original = RuntimeError("chunking failed")
    pipeline = build_indexing_pipeline(
        parser=FakeParser(processed),
        chunker=FakeChunker([], error=original),
        embedder=FakeEmbedder([[1.0, 0.0]]),
        vector_store=FakeVectorStore(),
    )

    class BrokenTracker:
        def start_stage(self, *_args, **_kwargs):
            raise RuntimeError("tracking failed")

        def finish_stage(self, *_args, **_kwargs):
            raise RuntimeError("tracking failed")

    with pytest.raises(RuntimeError, match="chunking failed") as exc_info:
        await pipeline.run({"document": document, "partition": "tenant-a"}, stage_tracker=BrokenTracker())

    assert exc_info.value is original


@pytest.mark.asyncio
async def test_degraded_contextualization_is_failed_in_history_then_embedding_continues() -> None:
    class BrokenContextualizer(FakeContextualizer):
        async def contextualize(self, *_args, **_kwargs):
            raise RuntimeError("context service unavailable")

    document = Document(filename="note.txt", text="hello", partition="tenant-a")
    processed = ProcessedDocument(document_id=document.id, text_blocks=[TextBlock(text="hello")])
    pipeline = build_indexing_pipeline(
        parser=FakeParser(processed),
        chunker=FakeChunker([Chunk(id="c1", text="hello", partition="tenant-a")]),
        embedder=FakeEmbedder([[1.0, 0.0]]),
        vector_store=FakeVectorStore(),
        contextualizer=BrokenContextualizer(),
    )
    observed = []
    tracker = StageTracker("task-degraded", deliver=lambda event, summary, tail: observed.append(event) or True)

    result = await pipeline.run({"document": document, "partition": "tenant-a"}, stage_tracker=tracker)

    assert result["stored_count"] == 1
    events = [event for event in observed if event is not None]
    contextualize_failure = next(
        event for event in events if event.stage_id == "contextualize" and event.status is StageEventStatus.FAILED
    )
    assert contextualize_failure.failure_effect is StageFailureEffect.CONTINUED_DEGRADED
    assert any(event.stage_id == "embed" and event.status is StageEventStatus.STARTED for event in events)


def _save_markdown_pipeline(save_markdown: bool, store, processed: ProcessedDocument | None = None):
    """A pipeline that saves the markdown to ``store``, a store or a filesystem root."""
    if processed is None:
        processed = ProcessedDocument(
            text_blocks=[TextBlock(text="# Title"), TextBlock(text=""), TextBlock(text="body")]
        )
    if store is not None and not isinstance(store, ObjectStore):
        store = FsObjectStore(store)
    return build_indexing_pipeline(
        parser=FakeParser(processed),
        chunker=FakeChunker([Chunk(id="c1", text="body", partition="tenant-a")]),
        embedder=FakeEmbedder([[1.0, 0.0]]),
        vector_store=FakeVectorStore(),
        save_markdown=save_markdown,
        upload_store=store,
    )


def _stored_document(path, *, source=None) -> Document:
    """A document read from ``path``, its upload named by ``source`` (``path`` by default)."""
    return Document(
        filename=path.name,
        text="x",
        partition="tenant-a",
        source_path=str(path),
        metadata={"source": str(source if source is not None else path)},
    )


@pytest.mark.asyncio
async def test_save_markdown_writes_parsed_text_next_to_the_upload(tmp_path):
    upload = tmp_path / "report.pdf"
    upload.write_bytes(b"%PDF-1.4")
    document = _stored_document(upload)

    await _save_markdown_pipeline(True, tmp_path).run({"document": document, "partition": "tenant-a"})

    assert (tmp_path / "report.pdf.md").read_text(encoding="utf-8") == "# Title\n\nbody"
    assert upload.read_bytes() == b"%PDF-1.4"


@pytest.mark.asyncio
async def test_save_markdown_stores_the_sidecar_of_the_uploads_object(memory_object_store, tmp_path):
    # The parser read a local copy (another store downloads one): the sidecar
    # still goes next to the upload's object, found by its source.
    key = object_keys.original_key("tenant-a", "f1", object_keys.new_upload_id(), ".pdf")
    await memory_object_store.put_bytes(key, b"%PDF-1.4")
    local_copy = tmp_path / "tmpk3x9q2.pdf"
    local_copy.write_bytes(b"%PDF-1.4")
    document = _stored_document(local_copy, source=memory_object_store.source_for(key))

    await _save_markdown_pipeline(True, memory_object_store).run({"document": document, "partition": "tenant-a"})

    assert set(memory_object_store.objects) == {key, f"{key}.md"}
    assert memory_object_store.objects[f"{key}.md"][0] == b"# Title\n\nbody"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["tmpk3x9q2.pdf"]


@pytest.mark.asyncio
async def test_save_markdown_stores_the_sidecar_of_the_tasks_key(memory_object_store, tmp_path):
    # The task names its upload by key; its source may name another mount.
    key = object_keys.original_key("tenant-a", "f1", object_keys.new_upload_id(), ".pdf")
    await memory_object_store.put_bytes(key, b"%PDF")
    document = _stored_document(tmp_path / "copy.pdf", source="/old/mount/x.pdf")
    document.metadata["object_key"] = key

    await _save_markdown_pipeline(True, memory_object_store).run({"document": document, "partition": "tenant-a"})

    assert memory_object_store.objects[f"{key}.md"][0] == b"# Title\n\nbody"


@pytest.mark.asyncio
async def test_save_markdown_stores_the_sidecar_of_an_object_without_a_suffix(memory_object_store, tmp_path):
    # An index_url download of "https://host/notes", stored as {upload_id}.
    key = object_keys.original_key("tenant-a", "notes", object_keys.new_upload_id())
    await memory_object_store.put_bytes(key, b"text")
    document = _stored_document(tmp_path / "copy", source=memory_object_store.source_for(key))
    row = {"document": document, "partition": "tenant-a"}

    await _save_markdown_pipeline(True, memory_object_store).run(row)

    assert row["stage"] == "stored"
    assert memory_object_store.objects[f"{key}.md"][0] == b"# Title\n\nbody"


@pytest.mark.asyncio
async def test_save_markdown_skips_a_legacy_name_with_no_room_for_a_sidecar(tmp_path):
    upload = tmp_path / ("r" * 253)
    upload.write_text("text", encoding="utf-8")
    row = {"document": _stored_document(upload), "partition": "tenant-a"}

    await _save_markdown_pipeline(True, tmp_path).run(row)

    assert row["stage"] == "stored"
    assert [path.name for path in tmp_path.iterdir()] == [upload.name]


@pytest.mark.asyncio
async def test_save_markdown_does_not_overwrite_a_markdown_upload(tmp_path):
    upload = tmp_path / "notes.md"
    upload.write_text("original", encoding="utf-8")
    document = _stored_document(upload)

    await _save_markdown_pipeline(True, tmp_path).run({"document": document, "partition": "tenant-a"})

    assert upload.read_text(encoding="utf-8") == "original"
    assert (tmp_path / "notes.md.md").exists()


@pytest.mark.parametrize("store", ["fs", None], ids=["off", "no-store"])
@pytest.mark.asyncio
async def test_save_markdown_off_writes_nothing(tmp_path, store):
    upload = tmp_path / "report.pdf"
    upload.write_bytes(b"%PDF-1.4")
    document = _stored_document(upload)
    pipeline = _save_markdown_pipeline(store is None, tmp_path if store else None)

    await pipeline.run({"document": document, "partition": "tenant-a"})

    assert sorted(p.name for p in tmp_path.iterdir()) == ["report.pdf"]


class _FailingStore(FsObjectStore):
    async def put_stream(self, key, stream, metadata=None):
        raise ObjectStoreError(f"Filesystem error on {key!r}: No space left on device.")


@pytest.mark.asyncio
async def test_save_markdown_write_failure_does_not_fail_the_file(tmp_path):
    upload = tmp_path / "report.pdf"
    upload.write_bytes(b"%PDF-1.4")
    row = {"document": _stored_document(upload), "partition": "tenant-a"}

    await _save_markdown_pipeline(True, _FailingStore(tmp_path)).run(row)

    assert row["stage"] == "stored"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["report.pdf"]


def _upload(tmp_path) -> Document:
    upload = tmp_path / "report.pdf"
    upload.write_bytes(b"%PDF-1.4")
    return _stored_document(upload)


@pytest.mark.asyncio
async def test_save_markdown_skips_a_source_path_outside_the_data_dir(tmp_path):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    temp_download = tmp_path / "tmp" / "tmpk3x9q2"
    temp_download.parent.mkdir()
    temp_download.write_bytes(b"%PDF-1.4")
    document = _stored_document(temp_download)
    row = {"document": document, "partition": "tenant-a"}

    await _save_markdown_pipeline(True, data_dir).run(row)

    assert row["stage"] == "stored"
    assert sorted(p.name for p in temp_download.parent.iterdir()) == ["tmpk3x9q2"]
    assert list(data_dir.iterdir()) == []


@pytest.mark.asyncio
async def test_save_markdown_marks_page_changes(tmp_path):
    document = _upload(tmp_path)
    processed = ProcessedDocument(
        text_blocks=[
            TextBlock(text="intro", page_number=1),
            TextBlock(text="more intro", page_number=1),
            TextBlock(text="results", page_number=2),
            TextBlock(text="appendix", page_number=4),
        ]
    )

    await _save_markdown_pipeline(True, tmp_path, processed).run({"document": document, "partition": "tenant-a"})

    assert (tmp_path / "report.pdf.md").read_text(encoding="utf-8") == (
        "<!-- page 1 -->\n\nintro\n\nmore intro\n\n<!-- page 2 -->\n\nresults\n\n<!-- page 4 -->\n\nappendix"
    )


@pytest.mark.asyncio
async def test_save_markdown_adds_no_page_marker_to_a_single_page_document(tmp_path):
    document = _upload(tmp_path)
    processed = ProcessedDocument(text_blocks=[TextBlock(text="a", page_number=1), TextBlock(text="b", page_number=1)])

    await _save_markdown_pipeline(True, tmp_path, processed).run({"document": document, "partition": "tenant-a"})

    assert (tmp_path / "report.pdf.md").read_text(encoding="utf-8") == "a\n\nb"


@pytest.mark.asyncio
async def test_save_markdown_replaces_undescribed_image_placeholders(tmp_path):
    document = _upload(tmp_path)
    processed = ProcessedDocument(
        text_blocks=[
            TextBlock(text="before ![](docling_img_1) after"),
            TextBlock(text="![chart](openrag-embedded-image-1)"),
            TextBlock(text="![logo](https://example.com/logo.png)"),
        ],
        images=[
            ImageBlock(image_bytes=b"png", metadata={"markdown_ref": "![](docling_img_1)"}),
            ImageBlock(
                image_bytes=b"png",
                metadata={"markdown_ref": "![chart](openrag-embedded-image-1)", "alt": "chart"},
            ),
            ImageBlock(
                source_url="https://example.com/logo.png",
                metadata={"markdown_ref": "![logo](https://example.com/logo.png)", "alt": "logo"},
            ),
        ],
    )

    await _save_markdown_pipeline(True, tmp_path, processed).run({"document": document, "partition": "tenant-a"})

    assert (tmp_path / "report.pdf.md").read_text(encoding="utf-8") == (
        "before [Image] after\n\nchart\n\n![logo](https://example.com/logo.png)"
    )


@pytest.mark.asyncio
async def test_a_file_with_no_vector_field_to_index_into_fails_before_it_is_parsed():
    document = Document(filename="note.txt", text="hello", partition="tenant-a")
    processed = ProcessedDocument(document_id=document.id, text_blocks=[TextBlock(text="hello")])
    parser = FakeParser(processed)
    embedder = FakeEmbedder([[1.0, 0.0]])

    def no_field(name: str) -> str | None:
        raise ConfigError(f"Embedder '{name}' is not registered")

    pipeline = build_indexing_pipeline(
        parser=parser,
        chunker=FakeChunker([Chunk(id="c1", text="hello", partition="tenant-a")]),
        embedder=embedder,
        vector_store=FakeVectorStore(),
        vector_field_resolver=no_field,
    )

    with pytest.raises(ConfigError, match="'default' is not registered"):
        await pipeline.run({"document": document, "partition": "tenant-a"})

    assert parser.calls == []
    assert embedder.calls == []


@pytest.mark.asyncio
async def test_pipeline_stops_before_later_stages_when_a_stage_fails():
    document = Document(filename="note.txt", text="hello", partition="tenant-a")
    processed = ProcessedDocument(document_id=document.id, text_blocks=[TextBlock(text="hello")])
    chunker = FakeChunker([], error=RuntimeError("chunk failed"))
    vector_store = FakeVectorStore()
    pipeline = build_indexing_pipeline(
        parser=FakeParser(processed),
        chunker=chunker,
        embedder=FakeEmbedder([]),
        vector_store=vector_store,
    )
    row = {"document": document, "password": "secret"}

    with pytest.raises(RuntimeError, match="chunk failed"):
        await pipeline.run(row)

    assert row["stage"] == "chunk_failed"
    assert row["error"] == "chunk failed"
    assert vector_store.calls == []
    assert "password" not in row


@pytest.mark.asyncio
async def test_pipeline_indexation_config_disables_caption_and_contextualization():
    document = Document(filename="note.txt", text="hello", partition="tenant-a")
    processed = ProcessedDocument(
        document_id=document.id,
        text_blocks=[TextBlock(text="hello")],
        images=[ImageBlock(image_bytes=b"png")],
    )
    chunks = [Chunk(id="c1", text="hello", partition="tenant-a")]
    vlm = FakeVLM()
    contextualizer = FakeContextualizer()
    pipeline = build_indexing_pipeline(
        parser=FakeParser(processed),
        chunker=FakeChunker(chunks),
        embedder=FakeEmbedder([[1.0]]),
        vector_store=FakeVectorStore(),
        vlm=vlm,
        contextualizer=contextualizer,
        indexation_config=IndexationPipelineConfig(
            enable_image_captioning=False,
            enable_contextualization=False,
        ),
    )

    row = {"document": document, "partition": "tenant-a", "filename": "note.txt"}
    await pipeline.run(row)

    assert vlm.calls == []
    assert contextualizer.calls == []
    assert row["stage"] == "stored"


class PeakTrackingVLM:
    """Records the peak number of caption calls running at once."""

    def __init__(self) -> None:
        self.calls = 0
        self.in_flight = 0
        self.peak = 0

    async def caption_image(self, image_bytes: bytes, prompt: str | None = None) -> str:
        self.calls += 1
        self.in_flight += 1
        self.peak = max(self.peak, self.in_flight)
        try:
            await asyncio.sleep(0.01)
        finally:
            self.in_flight -= 1
        return "caption"


def _many_image_pipeline(vlm, *, caption_concurrency: int | None, image_count: int = 20):
    document = Document(filename="album.txt", text="hello", partition="tenant-a")
    processed = ProcessedDocument(
        document_id=document.id,
        text_blocks=[TextBlock(text="hello")],
        images=[ImageBlock(image_bytes=b"png") for _ in range(image_count)],
    )
    pipeline = build_indexing_pipeline(
        parser=FakeParser(processed),
        chunker=FakeChunker([Chunk(id="c1", text="hello", partition="tenant-a")]),
        embedder=FakeEmbedder([[1.0]]),
        vector_store=FakeVectorStore(),
        vlm=vlm,
        caption_concurrency=caption_concurrency,
    )
    return pipeline, document


@pytest.mark.asyncio
async def test_pipeline_run_forwards_caption_concurrency_to_the_caption_stage():
    # caption_stage's own bound is covered in test_pipeline_stages; this covers
    # the forwarding hop. Drop ``max_concurrency=self.caption_concurrency`` from
    # ``run()`` and the stage silently goes unbounded again.
    vlm = PeakTrackingVLM()
    pipeline, document = _many_image_pipeline(vlm, caption_concurrency=3)

    row = {"document": document, "partition": "tenant-a", "filename": "album.txt"}
    await pipeline.run(row)

    # Captioning is a best-effort enrichment: a raising stage is swallowed and
    # would leave peak at 0, so assert the work actually happened.
    assert vlm.calls == 20
    assert "degraded_stages" not in row
    assert vlm.peak <= 3


@pytest.mark.asyncio
async def test_pipeline_run_leaves_caption_fan_out_unbounded_without_a_limit():
    # Guards the test above against passing for the wrong reason (the stage
    # having gone serial), and preserves the pre-cap default.
    vlm = PeakTrackingVLM()
    pipeline, document = _many_image_pipeline(vlm, caption_concurrency=None)

    await pipeline.run({"document": document, "partition": "tenant-a", "filename": "album.txt"})

    assert vlm.calls == 20
    assert vlm.peak > 3


def _caption_pipeline(vlm: FakeVLM, caption_prompt: str | None):
    document = Document(filename="note.txt", text="hello", partition="tenant-a")
    processed = ProcessedDocument(
        document_id=document.id,
        text_blocks=[TextBlock(text="hello")],
        images=[ImageBlock(image_bytes=b"png")],
    )
    pipeline = build_indexing_pipeline(
        parser=FakeParser(processed),
        chunker=FakeChunker([Chunk(id="c1", text="hello", partition="tenant-a")]),
        embedder=FakeEmbedder([[1.0]]),
        vector_store=FakeVectorStore(),
        vlm=vlm,
        caption_prompt=caption_prompt,
    )
    return pipeline, document


@pytest.mark.asyncio
async def test_pipeline_injects_configured_caption_prompt():
    # The captioning template configured on the pipeline (image_describer) must
    # reach the VLM instead of its bare built-in fallback.
    vlm = FakeVLM()
    pipeline, document = _caption_pipeline(vlm, caption_prompt="DESCRIBE THE IMAGE TEMPLATE")
    await pipeline.run({"document": document, "partition": "tenant-a", "filename": "note.txt"})
    assert vlm.prompts == ["DESCRIBE THE IMAGE TEMPLATE"]


@pytest.mark.asyncio
async def test_pipeline_row_caption_prompt_overrides_configured_default():
    # An explicit per-row caption_prompt wins over the pipeline default.
    vlm = FakeVLM()
    pipeline, document = _caption_pipeline(vlm, caption_prompt="DEFAULT TEMPLATE")
    await pipeline.run(
        {"document": document, "partition": "tenant-a", "filename": "note.txt", "caption_prompt": "ROW OVERRIDE"}
    )
    assert vlm.prompts == ["ROW OVERRIDE"]


@pytest.mark.asyncio
async def test_pipeline_falls_back_to_existing_vlm_when_default_registry_vlm_is_missing():
    def _missing_default(_name: str):
        raise KeyError("Unknown vlm 'default'")

    document = Document(filename="note.txt", text="hello", partition="tenant-a")
    processed = ProcessedDocument(
        document_id=document.id,
        text_blocks=[TextBlock(text="hello")],
        images=[ImageBlock(image_bytes=b"png")],
    )
    chunks = [Chunk(id="c1", text="hello", partition="tenant-a")]
    vlm = FakeVLM()
    pipeline = build_indexing_pipeline(
        parser=FakeParser(processed),
        chunker=FakeChunker(chunks),
        embedder=FakeEmbedder([[1.0]]),
        vector_store=FakeVectorStore(),
        vlm=vlm,
        vlm_factory=_missing_default,
    )
    row = {
        "document": document,
        "partition": "tenant-a",
        "filename": "note.txt",
        "indexation_config": {
            "enable_image_captioning": True,
        },
    }

    await pipeline.run(row)

    assert vlm.calls == [b"png"]


@pytest.mark.asyncio
async def test_pipeline_falls_back_when_explicit_named_vlm_is_missing():
    # A named VLM endpoint deleted/renamed after assignment must not fail the
    # whole indexing job — captioning is enrichment, so it falls back to the
    # legacy VLM with a warning (mirrors the contextualizer/topic-tagger paths).
    def _missing_named(name: str):
        raise KeyError(f"Unknown vlm '{name}'")

    document = Document(filename="note.txt", text="hello", partition="tenant-a")
    processed = ProcessedDocument(
        document_id=document.id,
        text_blocks=[TextBlock(text="hello")],
        images=[ImageBlock(image_bytes=b"png")],
    )
    fallback_vlm = FakeVLM()
    pipeline = build_indexing_pipeline(
        parser=FakeParser(processed),
        chunker=FakeChunker([Chunk(id="c1", text="hello", partition="tenant-a")]),
        embedder=FakeEmbedder([[1.0]]),
        vector_store=FakeVectorStore(),
        vlm=fallback_vlm,
        vlm_factory=_missing_named,
    )
    row = {
        "document": document,
        "partition": "tenant-a",
        "filename": "note.txt",
        "indexation_config": {
            "enable_image_captioning": True,
            "vlm": "missing-vlm",
        },
    }

    await pipeline.run(row)  # no raise

    assert fallback_vlm.calls == [b"png"]  # captioned via the legacy fallback VLM


@pytest.mark.asyncio
async def test_pipeline_row_indexation_config_selects_components():
    document = Document(filename="note.txt", text="hello", partition="tenant-a")
    default_processed = ProcessedDocument(document_id="default", text_blocks=[TextBlock(text="default")])
    selected_processed = ProcessedDocument(
        document_id="selected",
        text_blocks=[TextBlock(text="selected")],
        images=[ImageBlock(image_bytes=b"png")],
    )
    selected_chunk = Chunk(id="selected", text="selected", partition="tenant-a")
    selected_parser = FakeParser(selected_processed)
    selected_chunker = FakeChunker([selected_chunk])
    selected_embedder = FakeEmbedder([[0.5]])
    selected_vlm = FakeVLM()
    selected_contextualizer = FakeContextualizer()
    selected_topic_tagger = FakeTopicTagger(["portfolio"])
    parser_calls: list[str] = []
    chunker_calls: list[object] = []
    embedder_calls: list[str] = []
    vlm_calls: list[str] = []
    contextualizer_calls: list[str] = []
    topic_tagger_calls: list[str] = []

    pipeline = build_indexing_pipeline(
        parser=FakeParser(default_processed),
        chunker=FakeChunker([Chunk(id="default", text="default")]),
        embedder=FakeEmbedder([[1.0]]),
        vector_store=FakeVectorStore(),
        parser_factory=lambda name: parser_calls.append(name) or selected_parser,
        chunker_factory=lambda config: chunker_calls.append(config) or selected_chunker,
        embedder_factory=lambda name: embedder_calls.append(name) or selected_embedder,
        vlm_factory=lambda name: vlm_calls.append(name) or selected_vlm,
        contextualizer_factory=lambda name: contextualizer_calls.append(name) or selected_contextualizer,
        topic_tagger_factory=lambda name: topic_tagger_calls.append(name) or selected_topic_tagger,
    )
    row = {
        "document": document,
        "partition": "tenant-a",
        "filename": "note.txt",
        "embedder_name": "embed-fast",
        "indexation_config": {
            "parsing_strategy": "pymupdf",
            "chunking": {"name": "recursive_splitter", "chunk_size": 128, "chunk_overlap_rate": 0.1},
            "enable_image_captioning": True,
            "vlm": "vlm-fast",
            "enable_contextualization": True,
            "contextualization_llm": "llm-context",
            "enable_topic_tagging": True,
            "topic_tagging_llm": "llm-topic",
            "max_topic_tags": 3,
        },
    }

    await pipeline.run(row)

    assert parser_calls == ["pymupdf"]
    assert chunker_calls[0].chunk_size == 128
    assert embedder_calls == ["embed-fast"]
    assert vlm_calls == ["vlm-fast"]
    assert contextualizer_calls == ["llm-context"]
    assert topic_tagger_calls == ["llm-topic"]
    assert selected_parser.calls == [document]
    assert selected_chunker.calls == [(row["processed_document"], "tenant-a")]
    assert selected_vlm.calls == [b"png"]
    assert selected_contextualizer.calls[0][1:] == ("note.txt", "en")
    assert selected_topic_tagger.calls == [
        ([row["chunks"][0].model_copy(update={"embedding": None})], "note.txt", 3, "en")
    ]
    assert row["topic_tags"] == ["portfolio"]
    assert row["chunks"][0].embedding == [0.5]


@pytest.mark.asyncio
async def test_pipeline_uses_named_embedder_and_vlm_hydrated_after_factory_build():
    from core.config.model_endpoints import ModelEndpointConfig
    from core.embeddings import embedder_registry
    from core.vlm import vlm_registry
    from services.workers.indexer_pool import _build_embedder_factory, _build_vlm_factory

    class ProbeEmbedder:
        instances = []

        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.calls: list[list[str]] = []
            self.instances.append(self)

        async def embed(self, texts: list[str]) -> list[list[float]]:
            self.calls.append(texts)
            return [[0.25] for _ in texts]

    class ProbeVLM:
        instances = []

        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.calls: list[bytes] = []
            self.instances.append(self)

        async def caption_image(self, image_bytes: bytes, prompt: str | None = None) -> str:
            self.calls.append(image_bytes)
            return "named caption"

    embedder_registry.register("e2e-probe-embedder")(ProbeEmbedder)
    vlm_registry.register("e2e-probe-vlm")(ProbeVLM)
    try:
        embedder_endpoints: dict = {}
        vlm_endpoints: dict = {}
        cfg = type(
            "Cfg",
            (),
            {
                "models": type("Models", (), {"embedder": embedder_endpoints, "vlm": vlm_endpoints})(),
                "embedder": type("EmbedderCfg", (), {"base_url": "", "model_name": "", "api_key": ""})(),
                "vlm": type(
                    "VLMCfg",
                    (),
                    {"base_url": "", "model": "", "api_key": "", "timeout": 60, "enable_thinking": None},
                )(),
            },
        )()

        embedder_factory = _build_embedder_factory(cfg)
        vlm_factory = _build_vlm_factory(cfg)

        embedder_endpoints["named-embedder"] = ModelEndpointConfig(
            endpoint="http://embedder.example/v1",
            model_name="embed-model",
            extra={"implementation": "e2e-probe-embedder"},
        )
        vlm_endpoints["named-vlm"] = ModelEndpointConfig(
            endpoint="http://vlm.example/v1",
            model_name="vlm-model",
            extra={"implementation": "e2e-probe-vlm"},
        )

        document = Document(filename="note.txt", text="hello", partition="tenant-a")
        processed = ProcessedDocument(
            document_id=document.id,
            text_blocks=[TextBlock(text="hello")],
            images=[ImageBlock(image_bytes=b"png")],
        )
        default_embedder = FakeEmbedder([[9.9]])
        default_vlm = FakeVLM()
        pipeline = build_indexing_pipeline(
            parser=FakeParser(processed),
            chunker=FakeChunker([Chunk(id="c1", text="hello", partition="tenant-a")]),
            embedder=default_embedder,
            vector_store=FakeVectorStore(),
            vlm=default_vlm,
            embedder_factory=embedder_factory,
            vlm_factory=vlm_factory,
        )
        row = {
            "document": document,
            "partition": "tenant-a",
            "filename": "note.txt",
            "embedder_name": "named-embedder",
            "indexation_config": {
                "enable_image_captioning": True,
                "vlm": "named-vlm",
                "enable_topic_tagging": False,
            },
        }

        await pipeline.run(row)

        assert default_embedder.calls == []
        assert default_vlm.calls == []
        assert ProbeEmbedder.instances[0].calls == [["hello"]]
        assert ProbeVLM.instances[0].calls == [b"png"]
        assert ProbeEmbedder.instances[0].kwargs["endpoint"] == "http://embedder.example/v1"
        assert ProbeVLM.instances[0].kwargs["endpoint"] == "http://vlm.example/v1"
        assert row["chunks"][0].embedding == [0.25]
    finally:
        embedder_registry._registry.pop("e2e-probe-embedder", None)
        vlm_registry._registry.pop("e2e-probe-vlm", None)


@pytest.mark.asyncio
async def test_pipeline_skips_contextualization_when_llm_unresolvable():
    # An enabled contextualization LLM the factory can't resolve must NOT fail the
    # whole file — the stage is skipped and indexing completes.
    def _raise(name: str):
        raise KeyError(f"Unknown llm '{name}'. Available: []")

    pipeline = build_indexing_pipeline(
        parser=FakeParser(ProcessedDocument(document_id="d", text_blocks=[TextBlock(text="t")])),
        chunker=FakeChunker([Chunk(id="c", text="t", partition="tenant-a")]),
        embedder=FakeEmbedder([[1.0]]),
        vector_store=FakeVectorStore(),
        contextualizer_factory=_raise,
    )
    row = {
        "document": Document(filename="note.txt", text="hello", partition="tenant-a"),
        "partition": "tenant-a",
        "filename": "note.txt",
        "indexation_config": {
            "enable_contextualization": True,
            "contextualization_llm": "missing-endpoint",
        },
    }
    result = await pipeline.run(row)  # must not raise
    assert result is row


@pytest.mark.asyncio
async def test_pipeline_propagates_non_keyerror_contextualizer_factory_error():
    # Only an unresolvable-endpoint KeyError is skipped. A different factory
    # error (e.g. a broken prompt/client config) is a real fault and must
    # surface, not be silently swallowed (the file should fail loudly).
    def _raise(name: str):
        raise ValueError("prompt template failed to load")

    pipeline = build_indexing_pipeline(
        parser=FakeParser(ProcessedDocument(document_id="d", text_blocks=[TextBlock(text="t")])),
        chunker=FakeChunker([Chunk(id="c", text="t", partition="tenant-a")]),
        embedder=FakeEmbedder([[1.0]]),
        vector_store=FakeVectorStore(),
        contextualizer_factory=_raise,
    )
    row = {
        "document": Document(filename="note.txt", text="hello", partition="tenant-a"),
        "partition": "tenant-a",
        "filename": "note.txt",
        "indexation_config": {
            "enable_contextualization": True,
            "contextualization_llm": "ctx",
        },
    }
    with pytest.raises(ValueError, match="prompt template"):
        await pipeline.run(row)


@pytest.mark.asyncio
async def test_pipeline_always_captions_standalone_image_even_when_partition_disables_it():
    # A standalone image file's caption is its only text content, so it is
    # captioned even when the partition's enable_image_captioning is off
    # (legacy parity).
    document = Document(filename="logo.png", content_type=DocumentType.IMAGE, raw_bytes=b"img")
    processed = ProcessedDocument(
        document_id=document.id,
        text_blocks=[],
        images=[ImageBlock(image_bytes=b"png")],
    )
    vlm = FakeVLM()
    pipeline = build_indexing_pipeline(
        parser=FakeParser(processed),
        chunker=FakeChunker([Chunk(id="c1", text="caption", partition="tenant-a")]),
        embedder=FakeEmbedder([[1.0]]),
        vector_store=FakeVectorStore(),
        vlm=vlm,
        indexation_config=IndexationPipelineConfig(enable_image_captioning=False),
    )
    row = {"document": document, "partition": "tenant-a", "filename": "logo.png"}

    await pipeline.run(row)

    assert vlm.calls == [b"png"]


@pytest.mark.asyncio
async def test_pipeline_skips_embedded_image_caption_when_partition_disables_it():
    # Images embedded in a non-image document stay gated by the per-partition
    # (preset) enable_image_captioning setting.
    document = Document(filename="note.txt", text="hello", partition="tenant-a")
    processed = ProcessedDocument(
        document_id=document.id,
        text_blocks=[TextBlock(text="hello")],
        images=[ImageBlock(image_bytes=b"png")],
    )
    vlm = FakeVLM()
    pipeline = build_indexing_pipeline(
        parser=FakeParser(processed),
        chunker=FakeChunker([Chunk(id="c1", text="hello", partition="tenant-a")]),
        embedder=FakeEmbedder([[1.0]]),
        vector_store=FakeVectorStore(),
        vlm=vlm,
        indexation_config=IndexationPipelineConfig(enable_image_captioning=False),
    )
    row = {"document": document, "partition": "tenant-a", "filename": "note.txt"}

    await pipeline.run(row)

    assert vlm.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("captioning", "with_vlm", "expected"),
    [
        (False, True, False),  # the preset doesn't caption
        (True, False, False),  # nothing can caption
        (True, True, True),
    ],
)
async def test_pipeline_tells_the_parser_before_the_parse_whether_images_are_wanted(captioning, with_vlm, expected):
    """#1533: Marker extracted, copied and held every image of a PDF even when the
    preset doesn't caption, only for the pipeline to drop them after the parse."""
    seen: list[bool] = []

    class RecordingParser(FakeParser):
        async def parse(self, document: Document) -> ProcessedDocument:
            seen.append(document.extract_images)
            return await super().parse(document)

    document = Document(filename="report.pdf", content_type=DocumentType.PDF, raw_bytes=b"%PDF", partition="tenant-a")
    processed = ProcessedDocument(document_id=document.id, text_blocks=[TextBlock(text="hello")])
    pipeline = build_indexing_pipeline(
        parser=RecordingParser(processed),
        chunker=FakeChunker([Chunk(id="c1", text="hello", partition="tenant-a")]),
        embedder=FakeEmbedder([[1.0]]),
        vector_store=FakeVectorStore(),
        vlm=FakeVLM() if with_vlm else None,
        indexation_config=IndexationPipelineConfig(enable_image_captioning=captioning),
    )

    await pipeline.run({"document": document, "partition": "tenant-a", "filename": "report.pdf"})

    assert seen == [expected]


@pytest.mark.asyncio
async def test_pipeline_indexation_config_disables_topic_tagging():
    document = Document(filename="note.txt", text="hello", partition="tenant-a")
    processed = ProcessedDocument(document_id=document.id, text_blocks=[TextBlock(text="hello")])
    chunks = [Chunk(id="c1", text="hello", partition="tenant-a")]
    topic_tagger = FakeTopicTagger()
    pipeline = build_indexing_pipeline(
        parser=FakeParser(processed),
        chunker=FakeChunker(chunks),
        embedder=FakeEmbedder([[1.0]]),
        vector_store=FakeVectorStore(),
        topic_tagger=topic_tagger,
        indexation_config=IndexationPipelineConfig(enable_topic_tagging=False),
    )

    row = {"document": document, "partition": "tenant-a", "filename": "note.txt"}
    await pipeline.run(row)

    assert topic_tagger.calls == []
    assert row.get("topic_tags") is None


@pytest.mark.asyncio
async def test_pipeline_logs_per_stage_timings(monkeypatch):
    """run() emits one structured line per file with per-stage durations so a
    slow backend/stage (e.g. docling vs marker parse) is visible in the logs."""
    import services.workers.pipeline_builder as pb

    class _RecordingLogger:
        def __init__(self) -> None:
            self.bound: dict | None = None
            self.message: str | None = None
            self.debug_bound: dict | None = None
            self.debug_message: str | None = None

        def bind(self, **kwargs):
            self.bound = kwargs
            return self

        def info(self, message: str) -> None:
            self.message = message

        def debug(self, message: str) -> None:
            self.debug_message = message
            self.debug_bound = self.bound

    recorder = _RecordingLogger()
    monkeypatch.setattr(pb, "logger", recorder)

    document = Document(filename="note.txt", text="hello", partition="tenant-a")
    processed = ProcessedDocument(document_id=document.id, text_blocks=[TextBlock(text="hello")])
    pipeline = build_indexing_pipeline(
        parser=FakeParser(processed),
        chunker=FakeChunker([Chunk(id="c1", text="hello", partition="tenant-a")]),
        embedder=FakeEmbedder([[1.0, 0.0]]),
        vector_store=FakeVectorStore(),
    )

    await pipeline.run({"task_id": "t1", "document": document, "partition": "tenant-a", "filename": "note.txt"})

    assert recorder.message == "indexing stage timings (ms)"
    assert recorder.bound is not None
    for key in ("ms_parse", "ms_chunk", "ms_embed", "ms_store", "ms_total"):
        assert key in recorder.bound
    # Optional stages weren't configured, so they aren't timed.
    assert "ms_caption" not in recorder.bound
    assert recorder.bound["task_id"] == "t1"
    assert recorder.bound["n_chunks"] == 1
    assert recorder.bound["filename"] == "note.txt"

    # The endpoint-resolution breadcrumb fired too: no VLM/contextualizer/topic
    # tagger were configured, and the row carried no embedder_name.
    assert recorder.debug_message == "model endpoints resolved for indexing (None = stage disabled)"
    assert recorder.debug_bound is not None
    assert recorder.debug_bound["vlm"] is None
    assert recorder.debug_bound["contextualization_llm"] is None
    assert recorder.debug_bound["topic_tagging_llm"] is None
    assert recorder.debug_bound["embedder"] == "default"


@pytest.mark.asyncio
async def test_pipeline_breadcrumb_reflects_resolved_named_endpoints(monkeypatch):
    """The breadcrumb names the actually-resolved endpoint per stage, not just
    ``None`` — the named-endpoint counterpart to the all-disabled case above."""
    import services.workers.pipeline_builder as pb

    class _RecordingLogger:
        def __init__(self) -> None:
            self.bound: dict | None = None
            self.debug_bound: dict | None = None

        def bind(self, **kwargs):
            self.bound = kwargs
            return self

        def info(self, message: str) -> None:  # unused here, kept for parity
            pass

        def debug(self, message: str) -> None:
            self.debug_bound = self.bound

        def warning(self, message: str) -> None:
            pass

    recorder = _RecordingLogger()
    monkeypatch.setattr(pb, "logger", recorder)

    document = Document(filename="note.txt", text="hello", partition="tenant-a")
    processed = ProcessedDocument(
        document_id=document.id,
        text_blocks=[TextBlock(text="hello")],
        images=[ImageBlock(image_bytes=b"png")],
    )
    pipeline = build_indexing_pipeline(
        parser=FakeParser(processed),
        chunker=FakeChunker([Chunk(id="c1", text="hello", partition="tenant-a")]),
        embedder=FakeEmbedder([[1.0]]),
        vector_store=FakeVectorStore(),
        vlm_factory=lambda name: FakeVLM(),
        contextualizer_factory=lambda name: FakeContextualizer(),
        topic_tagger_factory=lambda name: FakeTopicTagger(),
    )
    row = {
        "task_id": "t1",
        "document": document,
        "partition": "tenant-a",
        "filename": "note.txt",
        "embedder_name": "embed-fast",
        "indexation_config": {
            "enable_image_captioning": True,
            "vlm": "vlm-fast",
            "enable_contextualization": True,
            "contextualization_llm": "ctx-llm",
            "enable_topic_tagging": True,
            "topic_tagging_llm": "topic-llm",
        },
    }

    await pipeline.run(row)

    assert recorder.debug_bound is not None
    assert recorder.debug_bound["vlm"] == "vlm-fast"
    assert recorder.debug_bound["contextualization_llm"] == "ctx-llm"
    assert recorder.debug_bound["topic_tagging_llm"] == "topic-llm"
    assert recorder.debug_bound["embedder"] == "embed-fast"


class RecordingVectorStore:
    """Vector store fake that logs call order so tests can assert the re-index
    insert-before-delete contract (#657)."""

    def __init__(self, existing_ids: list[str] | None = None) -> None:
        self.existing_ids = list(existing_ids or [])
        self.events: list[str] = []
        self.query_filters: list[dict] = []
        self.deleted: list[list[str]] = []
        self.collection_exists_result = True
        self.query_error: Exception | None = None
        self.delete_error: Exception | None = None

    async def collection_exists(self, name: str) -> bool:
        return self.collection_exists_result

    async def query_ids_by_filter(self, collection: str, filters: dict) -> list[str]:
        self.events.append("query")
        self.query_filters.append(filters)
        if self.query_error is not None:
            raise self.query_error
        return list(self.existing_ids)

    async def upsert(
        self,
        chunks: list[Chunk],
        collection: str = "default",
        *,
        indexed_at=None,
        vector_field=None,
        protected_metadata=None,
    ) -> int:
        self.events.append("upsert")
        return len(chunks)

    async def ensure_collection(self, name: str, dimension: int, **kwargs) -> None:
        pass

    async def delete(self, ids: list[str], collection: str = "default") -> int:
        self.events.append("delete")
        if self.delete_error is not None:
            raise self.delete_error
        self.deleted.append(list(ids))
        return len(ids)


def _reindex_pipeline(vector_store, *, defer_replace_cleanup: bool = False):
    document = Document(filename="note.txt", text="hi", partition="tenant-a")
    processed = ProcessedDocument(document_id=document.id, text_blocks=[TextBlock(text="hi")])
    pipeline = build_indexing_pipeline(
        parser=FakeParser(processed),
        chunker=FakeChunker([Chunk(id="c1", text="hi", partition="tenant-a")]),
        embedder=FakeEmbedder([[1.0]]),
        vector_store=vector_store,
        defer_replace_cleanup=defer_replace_cleanup,
    )
    return pipeline, document


@pytest.mark.asyncio
async def test_reindex_direct_pipeline_deletes_prior_chunks_after_store():
    # #657: replace=True must snapshot the file's existing chunks, store the new
    # set, then delete exactly that old set for direct pipeline callers.
    vs = RecordingVectorStore(existing_ids=["101", "102"])
    pipeline, document = _reindex_pipeline(vs)

    row = await pipeline.run({"document": document, "partition": "tenant-a", "replace": True})

    # Snapshot is scoped to this file + partition only.
    assert vs.query_filters == [{"partition": "tenant-a", "file_id": document.id}]
    assert "_replace_old_chunk_collection" not in row
    assert "_replace_old_chunk_ids" not in row
    assert vs.deleted == [["101", "102"]]
    assert vs.events == ["query", "upsert", "delete"]


@pytest.mark.asyncio
async def test_reindex_deferred_pipeline_exposes_prior_chunks_for_worker_cleanup():
    # Worker indexing updates the catalog after storing vectors. In that path,
    # cleanup is deferred so a catalog failure cannot remove the old chunk set.
    vs = RecordingVectorStore(existing_ids=["101", "102"])
    pipeline, document = _reindex_pipeline(vs, defer_replace_cleanup=True)

    row = await pipeline.run({"document": document, "partition": "tenant-a", "replace": True})

    assert vs.query_filters == [{"partition": "tenant-a", "file_id": document.id}]
    assert row["_replace_old_chunk_collection"] == "default"
    assert row["_replace_old_chunk_ids"] == ["101", "102"]
    assert vs.deleted == []
    assert vs.events == ["query", "upsert"]


@pytest.mark.asyncio
async def test_reindex_no_delete_when_file_had_no_prior_chunks():
    vs = RecordingVectorStore(existing_ids=[])
    pipeline, document = _reindex_pipeline(vs)

    await pipeline.run({"document": document, "partition": "tenant-a", "replace": True})

    assert vs.query_filters == [{"partition": "tenant-a", "file_id": document.id}]
    assert vs.deleted == []
    assert "delete" not in vs.events


@pytest.mark.asyncio
async def test_first_time_index_never_queries_or_deletes():
    # Without replace, the plain insert path is untouched (no snapshot, no delete).
    vs = RecordingVectorStore(existing_ids=["999"])
    pipeline, document = _reindex_pipeline(vs)

    await pipeline.run({"document": document, "partition": "tenant-a"})

    assert vs.query_filters == []
    assert vs.deleted == []
    assert vs.events == ["upsert"]


@pytest.mark.asyncio
async def test_reindex_snapshot_failure_skips_cleanup_but_still_indexes():
    # A snapshot lookup failure must not lose the new indexing: duplicates are
    # recoverable, deleting blindly is not. Indexing completes; cleanup is skipped.
    vs = RecordingVectorStore(existing_ids=["1"])
    vs.query_error = RuntimeError("milvus unavailable")
    pipeline, document = _reindex_pipeline(vs)

    row = await pipeline.run({"document": document, "partition": "tenant-a", "replace": True})

    assert row["stage"] == "stored"
    assert "upsert" in vs.events
    assert vs.deleted == []


@pytest.mark.asyncio
async def test_reindex_defers_cleanup_delete_to_worker():
    # The pipeline must not delete stale chunks itself. The worker does that
    # after the catalog write, so a later catalog failure cannot leave the file
    # with neither the old nor the new vector set.
    vs = RecordingVectorStore(existing_ids=["1"])
    vs.delete_error = RuntimeError("delete failed")
    pipeline, document = _reindex_pipeline(vs, defer_replace_cleanup=True)

    row = await pipeline.run({"document": document, "partition": "tenant-a", "replace": True})

    assert row["stage"] == "stored"
    assert row["_replace_old_chunk_ids"] == ["1"]
    assert vs.events == ["query", "upsert"]


@pytest.mark.asyncio
async def test_reindex_with_zero_new_chunks_keeps_old_chunks():
    # A blank file chunks to [] without chunk_stage raising. run() fails before
    # store, so the previous chunk set is never deleted.
    vs = RecordingVectorStore(existing_ids=["101", "102"])
    document = Document(filename="blank.txt", text="", partition="tenant-a")
    processed = ProcessedDocument(document_id=document.id, text_blocks=[])
    pipeline = build_indexing_pipeline(
        parser=FakeParser(processed),
        chunker=FakeChunker([]),
        embedder=FakeEmbedder([]),
        vector_store=vs,
    )

    with pytest.raises(NoIndexableContentError, match="No indexable content was extracted"):
        await pipeline.run({"document": document, "partition": "tenant-a", "replace": True})

    assert vs.deleted == []
    assert "delete" not in vs.events


@pytest.mark.asyncio
async def test_empty_chunks_after_a_failed_caption_name_the_caption_error():
    document = Document(filename="photo.png", text="", content_type=DocumentType.IMAGE, partition="tenant-a")
    processed = ProcessedDocument(
        document_id=document.id,
        text_blocks=[],
        images=[ImageBlock(image_bytes=b"png")],
    )
    embedder = FakeEmbedder([])
    vector_store = FakeVectorStore()
    pipeline = build_indexing_pipeline(
        parser=FakeParser(processed),
        chunker=FakeChunker([]),
        embedder=embedder,
        vector_store=vector_store,
        vlm=FailingVLM(),
    )

    with pytest.raises(PipelineError, match="image captioning failed: vlm unreachable") as exc_info:
        await pipeline.run({"document": document, "partition": "tenant-a", "filename": "photo.png"})

    assert type(exc_info.value) is PipelineError
    assert embedder.calls == []
    assert vector_store.calls == []


_BUDGET_REASON = "2 image(s) not captioned: over MARKER_MAX_IMAGE_MB_PER_DOCUMENT=1 MiB"


@pytest.mark.asyncio
async def test_empty_chunks_after_the_parser_dropped_every_image_name_the_budget_not_captioning():
    """#1533: the images the budget dropped are the file's outcome; the captioner never failed."""
    document = Document(filename="scan.pdf", text="", content_type=DocumentType.PDF, partition="tenant-a")
    processed = ProcessedDocument(document_id=document.id, text_blocks=[], degraded_stages={"caption": _BUDGET_REASON})
    pipeline = build_indexing_pipeline(
        parser=FakeParser(processed),
        chunker=FakeChunker([]),
        embedder=FakeEmbedder([]),
        vector_store=FakeVectorStore(),
        vlm=FakeVLM(),
    )

    expected = f"No text was extracted and the document's images were not captioned: {_BUDGET_REASON}"
    with pytest.raises(NoIndexableContentError, match=re.escape(expected)):
        await pipeline.run({"document": document, "partition": "tenant-a", "filename": "scan.pdf"})


@pytest.mark.asyncio
async def test_a_caption_stage_that_raises_keeps_the_parsers_reason_beside_its_own(monkeypatch):
    """#1533: the parser dropped images, then the caption stage failed: the row names both."""

    async def failing_caption_stage(row, *args, **kwargs):
        raise RuntimeError("vlm down")

    monkeypatch.setattr(pipeline_builder_module, "caption_stage", failing_caption_stage)
    document = Document(filename="figs.pdf", raw_bytes=b"z" * 512, content_type=DocumentType.PDF, partition="tenant-a")
    processed = ProcessedDocument(
        document_id=document.id,
        text_blocks=[TextBlock(text="body")],
        images=[ImageBlock(image_bytes=b"png")],
        degraded_stages={"caption": _BUDGET_REASON},
    )
    pipeline = build_indexing_pipeline(
        parser=FakeParser(processed),
        chunker=FakeChunker([Chunk(id="c1", text="body", partition="tenant-a")]),
        embedder=FakeEmbedder([[1.0]]),
        vector_store=FakeVectorStore(),
        vlm=FakeVLM(),
    )

    row = await pipeline.run({"document": document, "partition": "tenant-a", "filename": "figs.pdf"})

    assert row["degraded_stages"] == {"caption": f"{_BUDGET_REASON}; vlm down"}


@pytest.mark.asyncio
async def test_empty_chunks_name_images_that_were_never_captioned():
    document = Document(filename="scan.pdf", text="", content_type=DocumentType.PDF, partition="tenant-a")
    processed = ProcessedDocument(
        document_id=document.id,
        text_blocks=[],
        images=[ImageBlock(image_bytes=b"png"), ImageBlock(image_bytes=b"png")],
    )
    embedder = FakeEmbedder([])
    pipeline = build_indexing_pipeline(
        parser=FakeParser(processed),
        chunker=FakeChunker([]),
        embedder=embedder,
        vector_store=FakeVectorStore(),
    )

    with pytest.raises(NoIndexableContentError, match=r"document's 2 image\(s\) were not captioned"):
        await pipeline.run(
            {
                "document": document,
                "partition": "tenant-a",
                "filename": "scan.pdf",
                "indexation_config": {"enable_image_captioning": False},
            }
        )

    assert embedder.calls == []


def test_ingest_flag_defaults_come_from_the_model_not_from_absence():
    """A sparse indexation config that omits enable_image_captioning still
    captions during ingest (the model default is True). Reading the flag with a
    bare .get() treated that as disabled and skipped prompt resolution, leaving
    captioning silently on the disk seed while the preset named another prompt.
    """
    from services.workers.indexer_pool import _ingest_flag_default

    assert _ingest_flag_default("enable_image_captioning") is True
    assert _ingest_flag_default("enable_contextualization") is False
    assert _ingest_flag_default("enable_topic_tagging") is False


def _capture_warnings():
    """Collect loguru records — loguru does not propagate to pytest's caplog."""
    from loguru import logger as _logger

    messages: list[str] = []
    sink_id = _logger.add(lambda m: messages.append(str(m)), level="WARNING")
    return messages, sink_id


def test_warns_when_a_chunk_exceeds_the_embedder_window():
    """A chunk past truncate_prompt_tokens is silently cut by vLLM — surface it."""
    from types import SimpleNamespace

    from loguru import logger as _logger
    from services.workers.pipeline_builder import IndexingPipeline

    row = {
        "task_id": "t1",
        "filename": "big.pdf",
        "partition": "p",
        "chunks": [
            SimpleNamespace(token_count=100, chunk_index=0, chunk_type=None),
            SimpleNamespace(token_count=2500, chunk_index=1, chunk_type=None),
        ],
    }
    messages, sink_id = _capture_warnings()
    try:
        IndexingPipeline._warn_on_embedder_overflow(row, 2047)
    finally:
        _logger.remove(sink_id)
    assert any("truncated before embedding" in m for m in messages)
    assert any("2046-token limit" in m for m in messages)


def test_no_warning_when_chunks_fit_or_window_unknown():
    from types import SimpleNamespace

    from loguru import logger as _logger
    from services.workers.pipeline_builder import IndexingPipeline

    messages, sink_id = _capture_warnings()
    try:
        # Comfortably inside the window.
        IndexingPipeline._warn_on_embedder_overflow(
            {"chunks": [SimpleNamespace(token_count=500, chunk_index=0, chunk_type=None)]}, 2047
        )
        # Window unknown => nothing to compare against, so stay quiet.
        IndexingPipeline._warn_on_embedder_overflow(
            {"chunks": [SimpleNamespace(token_count=99999, chunk_index=0, chunk_type=None)]}, None
        )
    finally:
        _logger.remove(sink_id)
    assert not [m for m in messages if "truncated before embedding" in m]


def test_overflow_warning_measures_text_not_stale_token_count():
    """Contextualization rewrites ``text`` with the [CONTEXT] envelope via
    model_copy and does not refresh ``token_count``, so trusting the stored
    count misses exactly the chunks the envelope pushes over the limit."""
    from types import SimpleNamespace

    from loguru import logger as _logger
    from services.workers.pipeline_builder import IndexingPipeline

    # Realistic stale case: the chunker sized this at 2000 (just under the
    # 2046 limit) and contextualization then prepended the [CONTEXT] envelope
    # without refreshing the count. A stored count far below the limit is not
    # re-tokenised on purpose — no envelope can close that gap.
    chunk = SimpleNamespace(token_count=2000, text="x " * 3000, chunk_index=0, chunk_type=None)
    messages, sink_id = _capture_warnings()
    try:
        IndexingPipeline._warn_on_embedder_overflow({"chunks": [chunk]}, 2047, lambda s: len(s.split()))
    finally:
        _logger.remove(sink_id)
    assert any("truncated before embedding" in m for m in messages)


def test_overflow_warning_falls_back_to_token_count_without_a_counter():
    from types import SimpleNamespace

    from loguru import logger as _logger
    from services.workers.pipeline_builder import IndexingPipeline

    chunk = SimpleNamespace(token_count=3000, text="short", chunk_index=0, chunk_type=None)
    messages, sink_id = _capture_warnings()
    try:
        IndexingPipeline._warn_on_embedder_overflow({"chunks": [chunk]}, 2047, None)
    finally:
        _logger.remove(sink_id)
    assert any("truncated before embedding" in m for m in messages)


def _pipeline_with_chunker_factory(factory):
    """Minimal IndexingPipeline carrying only what _select_chunker touches."""
    from services.workers.pipeline_builder import IndexingPipeline

    return IndexingPipeline(
        parser=object(),
        chunker=object(),
        embedder=object(),
        vector_store=object(),
        chunker_factory=factory,
    )


def test_chunker_factory_arity_is_decided_by_signature_not_by_catching():
    """A compatible factory that raises TypeError internally must surface that
    error, not be silently retried with one argument (building twice and
    reporting the arity fallback instead of the real failure)."""
    from types import SimpleNamespace

    import pytest
    from services.workers.pipeline_builder import _accepts_embedder_window

    calls = []

    def modern(config, window=None):
        calls.append(window)
        raise TypeError("boom inside the factory")

    assert _accepts_embedder_window(modern) is True
    assert _accepts_embedder_window(lambda config: None) is False
    assert _accepts_embedder_window(lambda *args: None) is True

    pipeline = _pipeline_with_chunker_factory(modern)
    with pytest.raises(TypeError, match="boom inside the factory"):
        pipeline._select_chunker(SimpleNamespace(chunking=object()), "default", 2047)
    assert len(calls) == 1, "the factory must not be invoked twice"


def test_legacy_single_argument_chunker_factory_still_works():
    from types import SimpleNamespace

    from services.workers.pipeline_builder import IndexingPipeline

    sentinel = object()
    pipeline = _pipeline_with_chunker_factory(lambda config: sentinel)
    assert pipeline._select_chunker(SimpleNamespace(chunking=object()), "default", 2047) is sentinel
    assert isinstance(pipeline, IndexingPipeline)


def test_overflow_warning_skips_chunks_far_below_the_limit():
    """The pass runs synchronously on the event loop for every file, including
    partitions using nothing else from this feature. Re-tokenising every chunk
    cost ~360 ms per 3000-chunk document; the stored count settles all but the
    band near the limit."""
    from types import SimpleNamespace

    from loguru import logger as _logger
    from services.workers.pipeline_builder import IndexingPipeline

    counted = []

    def counter(text: str) -> int:
        counted.append(text)
        return len(text.split())

    chunks = [SimpleNamespace(token_count=500, text="w " * 500, chunk_index=i, chunk_type=None) for i in range(100)]
    messages, sink_id = _capture_warnings()
    try:
        IndexingPipeline._warn_on_embedder_overflow({"chunks": chunks}, 2047, counter)
    finally:
        _logger.remove(sink_id)
    assert counted == [], "chunks far below the limit must not be re-tokenised"
    assert not messages


class FailingVLM:
    async def caption_image(self, image_bytes: bytes, prompt: str | None = None) -> str:
        raise RuntimeError("vlm unreachable")


class FailingContextualizer:
    async def contextualize(self, chunks, *, filename="", lang="en", system_prompt=None, on_failure=None):
        raise RuntimeError("llm unreachable")


class FailingTopicTagger:
    async def tag(self, chunks, *, filename="", max_tags=7, lang="en", system_prompt=None, on_failure=None):
        raise RuntimeError("llm unreachable")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stage", "components", "config"),
    [
        ("caption", {"vlm": FailingVLM()}, {"enable_image_captioning": True}),
        (
            "contextualize",
            {"contextualizer": FailingContextualizer()},
            {"enable_contextualization": True},
        ),
        ("topic_tag", {"topic_tagger": FailingTopicTagger()}, {"enable_topic_tagging": True}),
    ],
)
async def test_enrichment_stage_failure_does_not_lose_the_file(stage, components, config):
    # #702: an enrichment failure (VLM/LLM timeout, unreachable endpoint, bad
    # response) must not abort parse->chunk->embed->store. The file is still
    # indexed from its base content, minus that enrichment.
    document = Document(filename="note.txt", text="hello", partition="tenant-a")
    processed = ProcessedDocument(
        document_id=document.id,
        text_blocks=[TextBlock(text="hello")],
        images=[ImageBlock(image_bytes=b"png")],
    )
    vector_store = FakeVectorStore()
    pipeline = build_indexing_pipeline(
        parser=FakeParser(processed),
        chunker=FakeChunker([Chunk(id="c1", text="hello", partition="tenant-a")]),
        embedder=FakeEmbedder([[1.0]]),
        vector_store=vector_store,
        **components,
    )
    row = {
        "document": document,
        "partition": "tenant-a",
        "filename": "note.txt",
        "indexation_config": config,
    }

    result = await pipeline.run(row)

    assert result["stage"] == "stored"
    assert result["stored_count"] == 1
    assert vector_store.calls, "chunks were never stored"
    assert stage in result["degraded_stages"]


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["contextualize", "topic_tag"])
async def test_enrichment_records_failures_swallowed_by_best_effort_helpers(stage: str):
    class UnreachableLLM:
        async def chat(self, messages, **kwargs):
            raise InferenceError("llm unavailable")

    document = Document(filename="note.txt", text="hello", partition="tenant-a")
    processed = ProcessedDocument(document_id=document.id, text_blocks=[TextBlock(text="hello")])
    vector_store = FakeVectorStore()
    components = (
        {"contextualizer": ChunkContextualizer(UnreachableLLM(), "context prompt")}
        if stage == "contextualize"
        else {"topic_tagger": TopicTagger(UnreachableLLM(), "topic prompt")}
    )
    config = {"enable_contextualization": True} if stage == "contextualize" else {"enable_topic_tagging": True}
    pipeline = build_indexing_pipeline(
        parser=FakeParser(processed),
        chunker=FakeChunker([Chunk(id="c1", text="hello", partition="tenant-a")]),
        embedder=FakeEmbedder([[1.0]]),
        vector_store=vector_store,
        **components,
    )
    observed = []
    tracker = StageTracker(stage, deliver=lambda event, summary, tail: observed.append(event) or True)

    result = await pipeline.run(
        {
            "document": document,
            "partition": "tenant-a",
            "filename": "note.txt",
            "indexation_config": config,
        },
        stage_tracker=tracker,
    )

    assert result["stored_count"] == 1
    assert set(result["degraded_stages"]) == {stage}
    assert "llm unavailable" in result["degraded_stages"][stage]
    events = [event for event in observed if event is not None]
    failure = next(event for event in events if event.stage_id == stage and event.status is StageEventStatus.FAILED)
    assert failure.failure_effect is StageFailureEffect.CONTINUED_DEGRADED
    assert any(event.stage_id == "embed" and event.status is StageEventStatus.STARTED for event in events)


@pytest.mark.asyncio
async def test_enrichment_cancellation_still_aborts_the_pipeline():
    # Degrading on failure must not swallow cancellation: a cancelled task has
    # to stop, not quietly index a half-enriched file.
    class CancelledVLM:
        async def caption_image(self, image_bytes: bytes, prompt: str | None = None) -> str:
            raise asyncio.CancelledError

    document = Document(filename="note.txt", text="hello", partition="tenant-a")
    processed = ProcessedDocument(
        document_id=document.id,
        text_blocks=[TextBlock(text="hello")],
        images=[ImageBlock(image_bytes=b"png")],
    )
    vector_store = FakeVectorStore()
    pipeline = build_indexing_pipeline(
        parser=FakeParser(processed),
        chunker=FakeChunker([Chunk(id="c1", text="hello", partition="tenant-a")]),
        embedder=FakeEmbedder([[1.0]]),
        vector_store=vector_store,
        vlm=CancelledVLM(),
    )
    row = {"document": document, "partition": "tenant-a", "filename": "note.txt"}

    with pytest.raises(asyncio.CancelledError):
        await pipeline.run(row)

    assert vector_store.calls == []


# ---------------------------------------------------------------------------
# #846 — the file payload must not outlive the parse
# ---------------------------------------------------------------------------


def _payload_pipeline(parser=None, vector_store=None, **kwargs):
    document = Document(
        filename="report.pdf",
        raw_bytes=b"x" * 4096,
        content_type=DocumentType.PDF,
        partition="tenant-a",
    )
    processed = ProcessedDocument(document_id=document.id, text_blocks=[TextBlock(text="hello")])
    pipeline = build_indexing_pipeline(
        parser=parser or FakeParser(processed),
        chunker=FakeChunker([Chunk(id="c1", text="hello", partition="tenant-a")]),
        embedder=FakeEmbedder([[1.0]]),
        vector_store=vector_store or FakeVectorStore(),
        **kwargs,
    )
    return pipeline, document


@pytest.mark.asyncio
async def test_raw_bytes_are_released_once_parsing_has_consumed_them():
    """The payload is the whole file. Holding it to the end of ``run()`` kept it
    resident through embed and store — the slow stages — so up to
    ``max_tasks_per_worker`` whole files piled up in one worker process."""
    pipeline, document = _payload_pipeline()

    row = {"document": document, "partition": "tenant-a", "filename": "report.pdf"}
    await pipeline.run(row)

    assert row["stage"] == "stored", "guard: the pipeline must have run to completion"
    assert row["document"] is document, "the Document itself stays — only the payload goes"
    assert document.raw_bytes is None


@pytest.mark.asyncio
async def test_the_parser_still_receives_the_payload():
    """Guards the test above against passing for the wrong reason: freeing the
    bytes *before* the parser reads them would also satisfy it."""
    seen: list[int | None] = []

    class RecordingParser:
        async def parse(self, document: Document) -> ProcessedDocument:
            seen.append(len(document.raw_bytes) if document.raw_bytes is not None else None)
            return ProcessedDocument(document_id=document.id, text_blocks=[TextBlock(text="hello")])

        def supported_types(self) -> list[str]:
            return [DocumentType.PDF.value]

    pipeline, document = _payload_pipeline(parser=RecordingParser())

    await pipeline.run({"document": document, "partition": "tenant-a", "filename": "report.pdf"})

    assert seen == [4096]
    assert document.raw_bytes is None


@pytest.mark.asyncio
async def test_a_failed_parse_leaves_the_payload_intact():
    """``parse_stage`` re-raises, so the release is never reached. The caller
    still owns the bytes for error reporting or a retry decision."""

    class BrokenParser:
        async def parse(self, document: Document) -> ProcessedDocument:
            raise RuntimeError("parser exploded")

        def supported_types(self) -> list[str]:
            return [DocumentType.PDF.value]

    pipeline, document = _payload_pipeline(parser=BrokenParser())

    with pytest.raises(RuntimeError, match="parser exploded"):
        await pipeline.run({"document": document, "partition": "tenant-a", "filename": "report.pdf"})

    assert document.raw_bytes is not None


@pytest.mark.asyncio
async def test_reindex_still_resolves_its_delete_target_after_the_release():
    """The re-index snapshot reads ``row["document"].id`` after the release.
    Dropping the whole Document instead of its payload would silently skip the
    snapshot and leave the file's old chunks duplicated (#657)."""
    vs = RecordingVectorStore(existing_ids=["101", "102"])
    pipeline, document = _payload_pipeline(vector_store=vs)

    await pipeline.run({"document": document, "partition": "tenant-a", "filename": "report.pdf", "replace": True})

    assert vs.query_filters == [{"partition": "tenant-a", "file_id": document.id}]
    assert vs.deleted == [["101", "102"]]


@pytest.mark.asyncio
async def test_reindex_falls_back_to_the_documents_own_partition_after_the_release():
    """``_replace_target`` scopes the delete by ``row["partition"] or
    document.partition``. The fallback is the branch the release could break
    without anything noticing: ``indexer_actor`` always sets ``row["partition"]``,
    so every other test takes the first arm and a cleared ``document.partition``
    stays invisible.

    An unscoped or wrongly-scoped delete on the re-index path is the dangerous
    kind, so the defensive arm gets its own coverage rather than being trusted
    because production does not reach it.
    """
    vs = RecordingVectorStore(existing_ids=["201"])
    pipeline, document = _payload_pipeline(vector_store=vs)

    # No "partition" key: the resolver must read it off the Document.
    await pipeline.run({"document": document, "filename": "report.pdf", "replace": True})

    assert vs.query_filters == [{"partition": "tenant-a", "file_id": document.id}]
    assert vs.deleted == [["201"]]


# ---------------------------------------------------------------------------
# #846 — extracted image payloads must not outlive the caption decision
# ---------------------------------------------------------------------------


def _image_pipeline(vlm=None, image_count: int = 6, **kwargs):
    document = Document(filename="figs.pdf", raw_bytes=b"z" * 512, content_type=DocumentType.PDF, partition="tenant-a")
    processed = ProcessedDocument(
        document_id=document.id,
        text_blocks=[TextBlock(text="body")],
        images=[ImageBlock(image_bytes=b"\x89PNG" + b"y" * 4096, page_number=i) for i in range(image_count)],
    )
    chunker = FakeChunker([Chunk(id="c1", text="body", partition="tenant-a")])
    pipeline = build_indexing_pipeline(
        parser=FakeParser(processed),
        chunker=chunker,
        embedder=FakeEmbedder([[1.0]]),
        vector_store=FakeVectorStore(),
        vlm=vlm,
        **kwargs,
    )
    return pipeline, document, chunker


def _row(document):
    return {"document": document, "partition": "tenant-a", "filename": "figs.pdf"}


@pytest.mark.asyncio
async def test_image_bytes_are_released_after_captioning():
    """The only consumer is ``ImageBlock.image_url`` for the VLM request. Held to
    the end of ``run()`` they survive embed and store — the larger half of the
    payload ``_release_raw_bytes`` frees."""
    vlm = FakeVLM()
    pipeline, document, _ = _image_pipeline(vlm=vlm)

    row = _row(document)
    await pipeline.run(row)

    assert row["stage"] == "stored", "guard: the pipeline must have run to completion"
    # ``FakeVLM.calls`` stores the payload, so a count alone would pass against
    # six empty ones — i.e. against the release running *before* the caption.
    assert len(vlm.calls) == 6, "guard: the VLM must have been called once per image"
    assert all(call.startswith(b"\x89PNG") and len(call) > 4096 for call in vlm.calls), (
        "the VLM received empty payloads — the release ran before captioning"
    )
    images = row["processed_document"].images
    assert len(images) == 6, "guard: the images must survive the release"
    assert all(image.image_bytes == b"" for image in images)


@pytest.mark.asyncio
async def test_image_bytes_are_released_even_when_captioning_never_runs():
    """No VLM means nothing was ever going to read them, so holding them is pure
    waste. This is why the release sits outside the ``vlm is not None`` branch."""
    pipeline, document, _ = _image_pipeline(vlm=None)

    row = _row(document)
    await pipeline.run(row)

    assert row["stage"] == "stored"
    images = row["processed_document"].images
    # ``all`` is vacuously true over an empty list, so a release that dropped the
    # ImageBlocks outright would satisfy the payload assertion below.
    assert len(images) == 6, "guard: the images must survive the release"
    assert all(image.image_bytes == b"" for image in images)


@pytest.mark.asyncio
async def test_image_bytes_are_released_when_captioning_fails():
    """``_timed_enrichment`` swallows the failure and indexes the file anyway; a
    failed caption makes the bytes no more useful than a successful one."""
    pipeline, document, _ = _image_pipeline(vlm=FailingVLM())

    row = _row(document)
    await pipeline.run(row)

    assert "caption" in row.get("degraded_stages", {}), "guard: captioning must have failed"
    images = row["processed_document"].images
    assert len(images) == 6, "guard: the images must survive the release"
    assert all(image.image_bytes == b"" for image in images)


def _deferred_image_pipeline(vlm, *, enable_image_captioning: bool, image_count: int = 3):
    """A PDF whose parser hands its figures over decoded, as Marker does."""
    from PIL import Image

    document = Document(filename="figs.pdf", raw_bytes=b"z" * 512, content_type=DocumentType.PDF, partition="tenant-a")
    processed = ProcessedDocument(
        document_id=document.id,
        text_blocks=[TextBlock(text="body")],
        images=[ImageBlock(pil_image=Image.new("RGB", (8, 8), "red"), page_number=i) for i in range(image_count)],
    )
    pipeline = build_indexing_pipeline(
        parser=FakeParser(processed),
        chunker=FakeChunker([Chunk(id="c1", text="body", partition="tenant-a")]),
        embedder=FakeEmbedder([[1.0]]),
        vector_store=FakeVectorStore(),
        vlm=vlm,
        indexation_config=IndexationPipelineConfig(enable_image_captioning=enable_image_captioning),
    )
    return pipeline, document


@pytest.mark.asyncio
async def test_deferred_images_are_never_encoded_when_the_partition_does_not_caption(monkeypatch):
    """PNG-encoding a figure costs up to a quarter of a second of CPU, and only
    the caption stage reads the bytes: a partition without captioning must not
    pay for it, and the decoded figures must not outlive the caption decision."""
    encoded: list[object] = []
    monkeypatch.setattr(caption_module, "pil_to_png_bytes", lambda image: encoded.append(image) or b"png")
    vlm = FakeVLM()
    pipeline, document = _deferred_image_pipeline(vlm, enable_image_captioning=False)

    row = _row(document)
    await pipeline.run(row)

    assert row["stage"] == "stored", "guard: the pipeline must have run to completion"
    assert vlm.calls == [], "guard: the partition does not caption"
    assert encoded == []
    images = row["processed_document"].images
    assert len(images) == 3, "guard: the images must survive the release"
    assert all(image.pil_image is None and image.image_bytes == b"" for image in images)


@pytest.mark.asyncio
async def test_deferred_images_are_encoded_for_the_vlm_and_then_released():
    vlm = FakeVLM()
    pipeline, document = _deferred_image_pipeline(vlm, enable_image_captioning=True)

    row = _row(document)
    await pipeline.run(row)

    assert len(vlm.calls) == 3
    assert all(call.startswith(b"\x89PNG") for call in vlm.calls), "the VLM must receive the encoded figures"
    images = row["processed_document"].images
    assert [image.caption for image in images] == ["caption"] * 3
    assert all(image.pil_image is None and image.image_bytes == b"" for image in images)


class OneFailingVLM:
    def __init__(self) -> None:
        self.calls = 0

    async def caption_image(self, image_bytes: bytes, prompt: str | None = None) -> str:
        self.calls += 1
        if self.calls == 1:
            raise RuntimeError("vlm timeout")
        return "caption"


@pytest.mark.asyncio
async def test_one_failed_image_keeps_the_other_captions():
    """#1293: one failed image used to fail the stage and drop every caption."""
    pipeline, document, chunker = _image_pipeline(vlm=OneFailingVLM())

    observed = []
    tracker = StageTracker("task-caption", deliver=lambda event, summary, tail: observed.append(event) or True)

    row = _row(document)
    await pipeline.run(row, stage_tracker=tracker)

    assert row["stage"] == "stored"
    assert [image.caption for image in row["processed_document"].images].count("caption") == 5
    chunked_texts = [block.text for block in chunker.calls[0][0].text_blocks]
    assert chunked_texts.count(wrap_caption("caption")) == 5
    assert row["degraded_stages"]["caption"].startswith("1/6 image(s) failed captioning")
    failure = next(
        event
        for event in observed
        if event is not None and event.stage_id == "caption" and event.status is StageEventStatus.FAILED
    )
    assert failure.failure_effect is StageFailureEffect.CONTINUED_DEGRADED


@pytest.mark.asyncio
async def test_release_keeps_everything_the_caption_substitution_reads():
    """Only the payload goes.

    The previous version of this test asserted ``page_number`` and ``caption``
    and never ran a substitution, so it did not cover the fields
    ``_release_image_bytes`` actually promises to keep — ``metadata``,
    ``mime_type`` and ``source_url`` — nor the thing they exist to serve.

    Here each image carries a ``markdown_ref`` that ``_replace_markdown_ref``
    must find in the text block and swap for the wrapped caption, so the test
    exercises the substitution its name refers to and fails if the release
    disturbs ``text_blocks``.

    Note the two halves guard different things. The release runs *after*
    ``caption_stage``, so clearing ``metadata`` could not un-substitute text
    that is already written — the text assertions cannot stand in for the field
    assertions. The per-field checks below are what pin a release that clears
    more than the payload.
    """
    refs = [f"![](figure-{i}.png)" for i in range(3)]
    document = Document(filename="figs.pdf", raw_bytes=b"z" * 512, content_type=DocumentType.PDF, partition="tenant-a")
    processed = ProcessedDocument(
        document_id=document.id,
        text_blocks=[TextBlock(text=f"intro {refs[0]} middle {refs[1]} tail {refs[2]} end", page_number=1)],
        images=[
            ImageBlock(
                image_bytes=b"\x89PNG" + b"y" * 4096,
                page_number=i,
                mime_type="image/jpeg",
                source_url=f"https://example.com/figure-{i}.png",
                metadata={"markdown_ref": ref},
            )
            for i, ref in enumerate(refs)
        ],
    )
    vlm = FakeVLM()
    pipeline = build_indexing_pipeline(
        parser=FakeParser(processed),
        chunker=FakeChunker([Chunk(id="c1", text="body", partition="tenant-a")]),
        embedder=FakeEmbedder([[1.0]]),
        vector_store=FakeVectorStore(),
        vlm=vlm,
    )

    row = _row(document)
    await pipeline.run(row)

    images = row["processed_document"].images
    assert len(images) == 3, "guard: the images must survive the release"
    assert all(image.image_bytes == b"" for image in images), "guard: the payload must have been released"

    # The substitution itself — what the surviving metadata is for.
    text = " ".join(block.text for block in row["processed_document"].text_blocks)
    assert text.count(wrap_caption("caption")) == 3, "the captions were not substituted into the text"
    for ref in refs:
        assert ref not in text, f"{ref} survived unsubstituted"

    # Every field the release docstring promises to keep.
    assert [image.page_number for image in images] == [0, 1, 2]
    assert all(image.caption == "caption" for image in images)
    assert all(image.mime_type == "image/jpeg" for image in images)
    assert [image.source_url for image in images] == [f"https://example.com/figure-{i}.png" for i in range(3)]
    assert [image.metadata.get("markdown_ref") for image in images] == refs


@pytest.mark.asyncio
@pytest.mark.parametrize("captioning", ["off", "failed"])
async def test_refs_of_uncaptioned_images_never_reach_the_chunker(captioning):
    """Left in the text, ``![](docling_img_0)`` was chunked, embedded and
    indexed as content, pointing at bytes released after the caption decision."""
    document = Document(filename="figs.pdf", raw_bytes=b"z" * 512, content_type=DocumentType.PDF, partition="tenant-a")
    processed = ProcessedDocument(
        document_id=document.id,
        text_blocks=[TextBlock(text="before ![](docling_img_0) after", page_number=1)],
        images=[ImageBlock(image_bytes=b"\x89PNG", page_number=1, metadata={"markdown_ref": "![](docling_img_0)"})],
    )

    class FailingVLM(FakeVLM):
        async def caption_image(self, image_bytes: bytes, prompt: str | None = None) -> str:
            raise RuntimeError("VLM down")

    chunker = FakeChunker([Chunk(id="c1", text="body", partition="tenant-a")])
    pipeline = build_indexing_pipeline(
        parser=FakeParser(processed),
        chunker=chunker,
        embedder=FakeEmbedder([[1.0]]),
        vector_store=FakeVectorStore(),
        vlm=None if captioning == "off" else FailingVLM(),
    )

    await pipeline.run(_row(document))

    [(chunked, _)] = chunker.calls
    assert [block.text for block in chunked.text_blocks] == ["before  after"]


class ServingEmbedder(FakeEmbedder):
    """An embedder whose endpoint reports its own window; the last value repeats."""

    def __init__(self, vectors: list[list[float]], *served: int | None) -> None:
        super().__init__(vectors)
        self._served = list(served)

    async def served_window(self) -> int | None:
        return self._served.pop(0) if len(self._served) > 1 else self._served[0]


def _served_window_pipeline(
    embedder, *, configured: int, chunks: list[Chunk] | None = None, chunker=None, text: str = "hello"
):
    document = Document(filename="note.txt", text=text, partition="p")
    processed = ProcessedDocument(document_id=document.id, text_blocks=[TextBlock(text=text)])
    chunks = chunks or [Chunk(id="c1", text="hello", partition="p")]
    startup_chunker = chunker or FakeChunker(chunks)
    rebuilt_chunker = FakeChunker(chunks)
    factory_calls: list[tuple[object, int | None]] = []

    def chunker_factory(chunking, window=None):
        factory_calls.append((chunking, window))
        return rebuilt_chunker

    default_chunking = object()
    pipeline = build_indexing_pipeline(
        parser=FakeParser(processed),
        chunker=startup_chunker,
        embedder=embedder,
        vector_store=FakeVectorStore(),
        chunker_factory=chunker_factory,
        default_chunking=default_chunking,
        embedder_window_resolver=lambda name: configured,
    )
    return pipeline, {"document": document, "partition": "p"}, factory_calls, default_chunking, startup_chunker


@pytest.mark.asyncio
async def test_chunks_are_sized_for_a_served_window_below_the_configured_one():
    """An endpoint configured for 8192 against a server started with
    --max-model-len 2048: sized for 8192, a chunk's tail past 2047 tokens would
    never be embedded, so the default chunking is rebuilt for 2048."""
    pipeline, row, factory_calls, default_chunking, startup_chunker = _served_window_pipeline(
        ServingEmbedder([[1.0]], 2048), configured=8192
    )

    await pipeline.run(row)

    assert factory_calls == [(default_chunking, 2048)]
    assert startup_chunker.calls == []


@pytest.mark.asyncio
async def test_a_preset_chunks_for_the_served_window_too():
    pipeline, row, factory_calls, _, _ = _served_window_pipeline(ServingEmbedder([[1.0]], 2048), configured=8192)
    config = IndexationPipelineConfig()
    row["indexation_config"] = config

    await pipeline.run(row)

    assert factory_calls == [(config.chunking, 2048)]


@pytest.mark.asyncio
@pytest.mark.parametrize("served", [None, 2048, 32768])
async def test_the_configured_window_stands_unless_the_server_serves_less(served):
    pipeline, row, factory_calls, _, startup_chunker = _served_window_pipeline(
        ServingEmbedder([[1.0]], served), configured=2047
    )

    await pipeline.run(row)

    assert factory_calls == []
    assert len(startup_chunker.calls) == 1


@pytest.mark.asyncio
async def test_overflow_warning_measures_against_the_served_window():
    from loguru import logger as _logger

    chunk = Chunk(id="c1", text="hello", partition="p", token_count=3000)
    pipeline, row, _, _, _ = _served_window_pipeline(ServingEmbedder([[1.0]], 2048), configured=8192, chunks=[chunk])
    messages, sink_id = _capture_warnings()
    try:
        await pipeline.run(row)
    finally:
        _logger.remove(sink_id)

    assert any("2047-token limit" in m for m in messages)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "served",
    [
        pytest.param((None, 2048), id="unreachable-when-chunked"),
        pytest.param((32768, 2048), id="redeployed-smaller-after-it-was-read"),
    ],
)
async def test_a_window_that_shrinks_during_the_embed_fails_the_file_before_the_store(served):
    """The server reports 2048 only after refusing the configured truncation
    mid-embed, so the chunks were sized for 8192. Stored, a 3000-token chunk
    would be searchable on its first 2047 tokens only: fail the file instead,
    so a retry chunks it for 2048."""
    from core.utils.exceptions import PipelineError

    chunk = Chunk(id="c1", text="hello", partition="p", token_count=3000)
    pipeline, row, factory_calls, _, _ = _served_window_pipeline(
        ServingEmbedder([[1.0]], *served), configured=8192, chunks=[chunk]
    )

    with pytest.raises(PipelineError, match="Retry the file") as exc_info:
        await pipeline.run(row)

    assert exc_info.value.code == "EMBEDDER_WINDOW_SHRANK"
    assert factory_calls == []
    assert pipeline.vector_store.calls == []
    assert "stored_count" not in row


@pytest.mark.asyncio
async def test_a_window_that_shrinks_during_the_embed_keeps_a_file_whose_chunks_all_fit():
    pipeline, row, _, _, _ = _served_window_pipeline(
        ServingEmbedder([[1.0]], None, 2048),
        configured=8192,
        chunks=[Chunk(id="c1", text="hello", partition="p", token_count=500)],
    )

    await pipeline.run(row)

    assert row["stored_count"] == 1


@pytest.mark.asyncio
async def test_the_window_checks_leave_the_event_loop_free(monkeypatch):
    """Re-tokenising a large batch's chunks held the worker's event loop,
    and with it every lease renewal on the actor (#1489). Both checks, the
    overflow warning and the shrink check after the embed, run in a thread."""
    import threading

    from services.workers.pipeline_builder import IndexingPipeline

    loop_thread = threading.get_ident()
    # One (entered, released) gate per check, so each check proves the loop ran during it.
    gates = [(threading.Event(), threading.Event()) for _ in range(2)]
    threads: list[int] = []
    real = IndexingPipeline._chunks_over_window

    def held_until_the_sibling_runs(*args, **kwargs):
        number = len(threads) + 1
        entered, released = gates[number - 1]
        threads.append(threading.get_ident())
        entered.set()
        # On the loop's thread the sibling can never run: fail instead of hanging.
        assert released.wait(timeout=2), f"window check {number} blocked the event loop"
        return real(*args, **kwargs)

    monkeypatch.setattr(IndexingPipeline, "_chunks_over_window", staticmethod(held_until_the_sibling_runs))
    # Unreachable when chunked, 2048 after the embed: both checks run.
    pipeline, row, _, _, _ = _served_window_pipeline(
        ServingEmbedder([[1.0]], None, 2048),
        configured=8192,
        chunks=[Chunk(id="c1", text="hello", partition="p", token_count=500)],
    )

    async def sibling():
        # Each check is released only once it is under way: each release proves the loop ran during it.
        for entered, released in gates:
            while not entered.is_set():
                await asyncio.sleep(0.001)
            released.set()

    ticker = asyncio.create_task(sibling())
    await pipeline.run(row)
    await asyncio.wait_for(ticker, timeout=2)

    assert row["stored_count"] == 1
    assert len(threads) == 2
    assert loop_thread not in threads


@pytest.mark.asyncio
async def test_a_window_that_shrinks_during_the_embed_fails_a_recursive_splitter_file_before_the_store():
    """The real recursive_splitter: its 3000-token chunk is caught like any
    other, because the chunker stores each chunk's token count."""
    from core.chunking.recursive import RecursiveSplitter
    from core.utils.exceptions import PipelineError

    chunker = RecursiveSplitter(chunk_size=4000, chunk_overlap_rate=0.0, length_function=lambda s: len(s.split()))
    pipeline, row, _, _, _ = _served_window_pipeline(
        ServingEmbedder([[1.0]], None, 2048), configured=8192, chunker=chunker, text=" ".join(["w"] * 3000)
    )

    with pytest.raises(PipelineError, match="Retry the file") as exc_info:
        await pipeline.run(row)

    assert exc_info.value.code == "EMBEDDER_WINDOW_SHRANK"
    assert pipeline.vector_store.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("words", "has_counter", "stored"),
    [
        pytest.param(3000, True, False, id="measured-over-the-window"),
        pytest.param(5, True, True, id="measured-within-the-window"),
        pytest.param(5, False, False, id="cannot-be-measured"),
    ],
)
async def test_a_window_that_shrinks_during_the_embed_measures_chunks_with_no_stored_count(words, has_counter, stored):
    """A chunk with no stored token count is measured. With no counter to
    measure it, the file fails rather than risk storing a cut chunk."""
    from core.utils.exceptions import PipelineError

    chunk = Chunk(id="c1", text=" ".join(["w"] * words), partition="p")
    pipeline, row, _, _, startup_chunker = _served_window_pipeline(
        ServingEmbedder([[1.0]], None, 2048), configured=8192, chunks=[chunk]
    )
    if has_counter:
        startup_chunker.length_function = lambda s: len(s.split())

    if stored:
        await pipeline.run(row)
        assert row["stored_count"] == 1
    else:
        with pytest.raises(PipelineError, match="Retry the file") as exc_info:
            await pipeline.run(row)
        assert exc_info.value.code == "EMBEDDER_WINDOW_SHRANK"
        assert pipeline.vector_store.calls == []


# --- Stopping at a stage boundary (a queue job's cancel) ------------------------


class _StopAfter:
    """Answers True once ``calls`` stages have been allowed to start."""

    def __init__(self, calls: int) -> None:
        self.allowed = calls
        self.asked = 0

    def __call__(self) -> bool:
        self.asked += 1
        return self.asked > self.allowed


def _stoppable_pipeline():
    document = Document(filename="note.txt", text="hello", partition="tenant-a")
    processed = ProcessedDocument(document_id=document.id, text_blocks=[TextBlock(text="hello")])
    parser = FakeParser(processed)
    chunker = FakeChunker([Chunk(id="c1", text="hello", partition="tenant-a")])
    embedder = FakeEmbedder([[1.0, 0.0]])
    vector_store = FakeVectorStore()
    pipeline = build_indexing_pipeline(parser=parser, chunker=chunker, embedder=embedder, vector_store=vector_store)
    return pipeline, {"document": document, "partition": "tenant-a"}, parser, embedder, vector_store


@pytest.mark.asyncio
async def test_a_stop_requested_before_the_first_stage_runs_nothing():
    from core.utils.exceptions import IndexingCancelledError

    pipeline, row, parser, embedder, vector_store = _stoppable_pipeline()

    with pytest.raises(IndexingCancelledError, match="before its parse stage"):
        await pipeline.run(row, stop_requested=lambda: True)

    assert parser.calls == [] and embedder.calls == [] and vector_store.calls == []


@pytest.mark.asyncio
async def test_a_stop_requested_mid_run_lets_the_started_stage_finish_and_starts_no_other():
    from core.utils.exceptions import IndexingCancelledError

    pipeline, row, parser, embedder, vector_store = _stoppable_pipeline()
    stop = _StopAfter(calls=2)  # parse and chunk start; embed doesn't

    with pytest.raises(IndexingCancelledError, match="before its embed stage"):
        await pipeline.run(row, stop_requested=stop)

    assert len(parser.calls) == 1
    assert embedder.calls == [] and vector_store.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("vectors", [[], [[]], [[1.0], [1.0]]], ids=["no-vector", "empty-vector", "two-vectors"])
async def test_the_embedder_check_refuses_an_answer_without_one_vector(vectors):
    """A 200 with ``{"data": []}`` is no healthy embedder: the check fails, as a dependency, before any parse
    (#1614 review)."""
    from core.utils.exceptions import EmbeddingAPIError
    from core.utils.failure_kind import classify_failure

    parser = FakeParser(ProcessedDocument(text_blocks=[TextBlock(text="hello")]))
    pipeline = build_indexing_pipeline(
        parser=parser,
        chunker=FakeChunker([Chunk(id="c1", text="hello", partition="tenant-a")]),
        embedder=FakeEmbedder(vectors),
        vector_store=FakeVectorStore(),
    )

    with pytest.raises(EmbeddingAPIError) as raised:
        await pipeline.check_embedder(None)

    assert classify_failure(raised.value).kind == "dependency"
    assert parser.calls == []


@pytest.mark.asyncio
async def test_the_embedder_check_passes_with_one_vector():
    pipeline, _, _, embedder, _ = _stoppable_pipeline()

    await pipeline.check_embedder(None)

    assert embedder.calls == [["health check"]]


class _StopOnceCalled:
    """A component that asks the run to stop once it has run: the next stage's guard sees it."""

    def __init__(self, inner: Any, method: str, stop: list[bool]) -> None:
        self._inner = inner
        self._method = method
        self._stop = stop

    def __getattr__(self, name: str) -> Any:
        attribute = getattr(self._inner, name)
        if name != self._method:
            return attribute

        if not inspect.iscoroutinefunction(attribute):

            def stop_after_sync(*args: Any, **kwargs: Any) -> Any:
                result = attribute(*args, **kwargs)
                self._stop.append(True)
                return result

            return stop_after_sync

        async def stop_after(*args: Any, **kwargs: Any) -> Any:
            result = await attribute(*args, **kwargs)
            self._stop.append(True)
            return result

        return stop_after


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["caption", "contextualize", "topic_tag"])
async def test_a_stop_requested_before_an_enrichment_stage_stops_the_run(tmp_path, stage):
    """The enrichment stages degrade on failure; a stop before one is not a failure (#1614 review).

    Before caption, with ``save_markdown``, a degraded caption went on to write the markdown copy of a stopped file.
    """
    from core.utils.exceptions import IndexingCancelledError

    stop: list[bool] = []
    upload = tmp_path / "note.pdf"
    upload.write_bytes(b"%PDF-1.4")
    document = _stored_document(upload)
    processed = ProcessedDocument(
        document_id=document.id, text_blocks=[TextBlock(text="hello")], images=[ImageBlock(image_bytes=b"png")]
    )
    vlm, contextualizer, tagger = FakeVLM(), FakeContextualizer(), FakeTopicTagger()
    parser = FakeParser(processed)
    chunker = FakeChunker([Chunk(id="c1", text="hello", partition="tenant-a")])
    if stage == "caption":
        parser = _StopOnceCalled(parser, "parse", stop)
    elif stage == "contextualize":
        chunker = _StopOnceCalled(chunker, "chunk", stop)
    else:
        contextualizer = _StopOnceCalled(contextualizer, "contextualize", stop)
    embedder, vector_store = FakeEmbedder([[1.0]]), FakeVectorStore()
    pipeline = build_indexing_pipeline(
        parser=parser,
        chunker=chunker,
        embedder=embedder,
        vector_store=vector_store,
        vlm=vlm,
        contextualizer=contextualizer,
        topic_tagger=tagger,
        save_markdown=True,
        upload_store=FsObjectStore(tmp_path),
    )
    row = {
        "document": document,
        "partition": "tenant-a",
        "filename": "note.pdf",
        "indexation_config": {"enable_contextualization": True, "enable_topic_tagging": True},
    }

    with pytest.raises(IndexingCancelledError, match=f"before its {stage} stage"):
        await pipeline.run(row, stop_requested=lambda: bool(stop))

    assert "degraded_stages" not in row or stage not in row["degraded_stages"]
    assert embedder.calls == [] and vector_store.calls == []
    assert (vlm.calls == []) is (stage == "caption")
    assert not (tmp_path / "note.pdf.md").exists() if stage == "caption" else True
    assert (tagger.calls == []) is True


@pytest.mark.asyncio
async def test_without_a_stop_request_the_run_is_unchanged():
    pipeline, row, _, embedder, vector_store = _stoppable_pipeline()

    await pipeline.run(row, stop_requested=lambda: False)

    assert row["stage"] == "stored" and len(vector_store.calls) == 1 and len(embedder.calls) == 1
