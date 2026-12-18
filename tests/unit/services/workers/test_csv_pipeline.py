"""Exercise the real CSV parse/chunk/embed/store path without external services."""

import asyncio
import threading
from contextlib import closing
from dataclasses import replace
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from core.chunking.structured_section import StructuredSectionChunker
from core.config.indexation import LoaderConfig
from core.indexing.parsers.tabular.base import TabularBatchParser
from core.indexing.parsers.tabular.csv_parser import CsvParser
from core.indexing.topic_tags import TopicTagger
from core.models.document import Document, DocumentType, TextBlock
from core.models.stage_progress import StageEventStatus, StageFailureEffect
from services.inference import runtime as runtime_module
from services.storage.fs_object_store import FsObjectStore
from services.workers.indexer_actor import _load_document
from services.workers.parsers.parser_dispatcher import ParserDispatcher
from services.workers.pipeline_builder import IndexingPipeline, PipelineTimeouts
from services.workers.stage_tracker import StageTracker
from services.workers.stages.store import INDEXING_ATTEMPT_METADATA_KEY, INDEXING_TASK_ID_METADATA_KEY


@pytest.fixture(autouse=True)
def _stub_language_detector(monkeypatch):
    """Keep these tests off the real language detector and its model download."""
    monkeypatch.setattr(runtime_module, "detect_language", lambda _text, **_kwargs: "en")


class RecordingParser(CsvParser):
    def __init__(self, events):
        super().__init__(batch_size=2)
        self.events = events
        self.closed = False

    async def parse(self, document):
        raise AssertionError("CSV indexing must consume batches, not collect the whole file")

    def iter_batches(self, document):
        try:
            for batch in super().iter_batches(document):
                self.events.append("parse")
                yield batch
        finally:
            self.closed = True


class RecordingXlsxParser(TabularBatchParser):
    tabular_format = "xlsx"

    def supported_types(self):
        return ["xlsx"]

    async def parse(self, document):
        raise AssertionError("XLSX indexing must consume batches")

    def iter_batches(self, document):
        yield TextBlock(
            text="| name |\n| --- |\n| Alice |",
            block_type="table",
            metadata={
                "tabular_format": "xlsx",
                "sheet_name": "People",
                "table_id": "sheet:0",
                "table_columns": ["name"],
                "table_row_start": 2,
                "table_row_end": 2,
                "table_row_numbers": [2],
                "csv_columns": ["name"],
                "csv_row_start": 2,
                "csv_row_end": 2,
                "csv_row_numbers": [2],
            },
        )


class FakeEmbedder:
    dimension = 2

    def __init__(self, events):
        self.events = events

    async def embed(self, texts):
        self.events.append("embed")
        return [[1.0, 0.0] for _ in texts]


class FakeStore:
    def __init__(self, events):
        self.events = events
        self.calls = []
        self.deleted_filters = []
        self.deleted_ids = []
        self.lookups = 0
        self.fail_at = None

    async def ensure_collection(self, *args, **kwargs):
        pass

    async def upsert(self, chunks, *, indexed_at, vector_field=None, protected_metadata=None):
        self.events.append("store")
        # Only tests retain chunks so we can inspect them after the run.
        self.calls.append((list(chunks), indexed_at))
        if len(self.calls) == self.fail_at:
            raise RuntimeError("store unavailable")
        return len(chunks)

    async def collection_exists(self, collection):
        return True

    async def query_ids_by_filter(self, collection, filters):
        self.lookups += 1
        return ["old-chunk"]

    async def delete(self, ids, collection):
        self.deleted_ids.extend(ids)
        return len(ids)

    async def delete_by_filter(self, filters):
        self.deleted_filters.append(filters)
        return 1


def _use_workbook(pipeline, row):
    from io import BytesIO

    from core.indexing.parsers.tabular.xlsx_parser import XlsxParser
    from openpyxl import Workbook

    class RecordingWorkbookParser(XlsxParser):
        closed = False

        async def parse(self, document):
            raise AssertionError("Workbook ingestion must not collect all batches")

        def iter_batches(self, document):
            try:
                with closing(super().iter_batches(document)) as batches:
                    yield from batches
            finally:
                self.closed = True

    workbook = Workbook()
    workbook.active.append(["id", "name"])
    for index in range(5):
        workbook.active.append([index, f"Person {index}"])
    output = BytesIO()
    workbook.save(output)
    workbook.close()
    row["document"] = row["document"].model_copy(
        update={
            "filename": "people.xlsx",
            "content_type": DocumentType.XLSX,
            "raw_bytes": output.getvalue(),
            "source_path": None,
        }
    )
    return replace(pipeline, parser=RecordingWorkbookParser(batch_size=2))


@pytest.fixture
def setup_pipeline():
    events = []
    parser = RecordingParser(events)
    store = FakeStore(events)
    chunker = StructuredSectionChunker(
        chunk_size=50,
        min_tokens=0,
        max_tokens=100,
        inline_threshold=0,
        length_function=lambda text: len(text.split()),
    )
    pipeline = IndexingPipeline(parser, chunker, FakeEmbedder(events), store)
    document = Document(
        id="csv-file",
        filename="people.csv",
        content_type=DocumentType.CSV,
        partition="customers",
        text="id,name\n1,Alice\n2,Bob\n3,Cam\n4,Dan\n5,Eve\n",
        metadata={"source": "people.csv"},
    )
    row = {"document": document, "partition": "customers", "task_id": "current-attempt"}
    return pipeline, row, events


async def test_batches_are_stored_before_reading_the_next_batch(setup_pipeline):
    pipeline, row, events = setup_pipeline
    observed = []
    tracker = StageTracker(row["task_id"], deliver=lambda event, summary, tail: observed.append(event) or True)
    result = await pipeline.run(row, stage_tracker=tracker)
    assert events == ["parse", "embed", "store"] * 3
    parse_events = [event for event in observed if event is not None and event.stage_id == "parse"]
    assert [event.status for event in parse_events] == [
        StageEventStatus.STARTED,
        StageEventStatus.COMPLETED,
    ] * 4
    assert result is row
    assert result["stage"] == "stored"
    assert result["batch_count"] == 3
    chunks = [chunk for group, _ in pipeline.vector_store.calls for chunk in group]
    assert result["stored_count"] == result["chunk_count"] == len(chunks)
    assert [chunk.chunk_index for chunk in chunks] == list(range(len(chunks)))
    assert len({timestamp for _, timestamp in pipeline.vector_store.calls}) == 1
    assert row["indexed_at"] == pipeline.vector_store.calls[0][1]
    for batch_number, (group, _) in enumerate(pipeline.vector_store.calls, 1):
        for chunk in group:
            assert chunk.document_id == "csv-file"
            assert chunk.partition == "customers"
            assert chunk.metadata["source"] == "people.csv"
            assert chunk.metadata["csv_batch_index"] == batch_number
            assert chunk.metadata["csv_columns"] == ["id", "name"]
            assert chunk.metadata["csv_row_start"] == (batch_number - 1) * 2 + 2
            assert chunk.metadata["csv_row_end"] == min(batch_number * 2 + 1, 6)
            assert chunk.metadata[INDEXING_TASK_ID_METADATA_KEY] == "current-attempt"
            assert chunk.embedding == [1.0, 0.0]
    for number, name in enumerate(["Alice", "Bob", "Cam", "Dan", "Eve"], 1):
        assert any(f"| {number} | {name} |" in chunk.text for chunk in chunks)
    assert "chunks" not in row and "processed_document" not in row
    assert pipeline.parser.closed


@pytest.mark.parametrize("chunker_name", ["structured_section", "recursive_splitter"])
async def test_xls_streaming_pipeline_preserves_worksheet_context(setup_pipeline, chunker_name):
    from pathlib import Path

    from core.chunking.recursive import RecursiveSplitter
    from core.indexing.parsers.tabular.xls_parser import XlsParser

    class StreamingOnlyXlsParser(XlsParser):
        async def parse(self, document):
            raise AssertionError("XLS ingestion must use the batch iterator")

    pipeline, row, _ = setup_pipeline
    chunker = pipeline.chunker
    if chunker_name == "recursive_splitter":
        chunker = RecursiveSplitter(chunk_size=200, chunk_overlap_rate=0.0, length_function=lambda t: len(t.split()))
    pipeline = replace(pipeline, parser=StreamingOnlyXlsParser(batch_size=2), chunker=chunker)
    fixture = Path(__file__).resolve().parents[3] / "resources" / "legacy_workbook.xls"
    document = await _load_document(str(fixture), {"file_id": "xls-file", "filename": "workbook.xls"}, "customers")
    assert document.content_type is DocumentType.XLS
    assert document.raw_bytes is None
    row["document"] = document

    result = await pipeline.run(row)

    assert result["stage"] == "stored"
    chunks = [chunk for batch, _ in pipeline.vector_store.calls for chunk in batch]
    assert all(chunk.metadata["tabular_format"] == "xls" for chunk in chunks)
    sales = [chunk for chunk in chunks if chunk.metadata["sheet_name"] == "Quarter's sales"]
    assert {row for chunk in sales for row in chunk.metadata["table_row_numbers"]} == {4, 6, 8}
    assert {chunk.metadata["xls_batch_index"] for chunk in sales} == {1, 2}
    assert all("Worksheet: Quarter" in chunk.text for chunk in sales)
    assert any(chunk.metadata["sheet_name"] == "Single row" for chunk in chunks)
    assert all("SECRET" not in chunk.text for chunk in chunks)


async def test_xlsx_uses_the_same_streaming_pipeline_with_sheet_metadata(setup_pipeline):
    pipeline, row, _ = setup_pipeline
    pipeline = replace(pipeline, parser=RecordingXlsxParser())
    row["document"] = Document(
        id="xlsx-file",
        filename="people.xlsx",
        content_type=DocumentType.XLSX,
        partition="customers",
        raw_bytes=b"unused by fake parser",
    )

    result = await pipeline.run(row)

    assert result["stage"] == "stored"
    (([chunk], _indexed_at),) = pipeline.vector_store.calls
    assert chunk.metadata["xlsx_batch_index"] == 1
    assert chunk.metadata["tabular_batch_index"] == 1
    assert chunk.metadata["sheet_name"] == "People"
    assert chunk.metadata["table_id"] == "sheet:0"


@pytest.mark.parametrize("chunker_name", ["structured_section", "recursive_splitter"])
async def test_xlsx_cells_outside_tables_are_chunked_as_text(setup_pipeline, chunker_name):
    from core.chunking.recursive import RecursiveSplitter
    from core.indexing.parsers.tabular.xlsx_parser import XlsxParser
    from core.models.chunk import ChunkType
    from openpyxl import Workbook

    pipeline, row, _ = setup_pipeline
    if chunker_name == "recursive_splitter":
        pipeline = replace(
            pipeline,
            chunker=RecursiveSplitter(chunk_size=50, chunk_overlap_rate=0.0, length_function=lambda t: len(t.split())),
        )
    workbook = Workbook()
    workbook.active["A1"] = "Contrat 2026-114"
    workbook.active["A3"] = "Client"
    workbook.active["B3"] = "ACME"
    output = BytesIO()
    workbook.save(output)
    workbook.close()
    row["document"] = Document(
        id="form-file",
        filename="form.xlsx",
        content_type=DocumentType.XLSX,
        partition="customers",
        raw_bytes=output.getvalue(),
    )

    result = await replace(pipeline, parser=XlsxParser()).run(row)

    assert result["stage"] == "stored"
    [chunk] = [chunk for group, _ in pipeline.vector_store.calls for chunk in group]
    assert chunk.chunk_type is ChunkType.TEXT
    assert "Contrat 2026-114" in chunk.text
    assert "A3:B3: Client | ACME" in chunk.text
    assert "Worksheet: Sheet" in chunk.text
    assert chunk.metadata["sheet_name"] == "Sheet"
    assert chunk.metadata["cell_ranges"] == ["'Sheet'!A1", "'Sheet'!A3:B3"]


@pytest.mark.parametrize("chunker_name", ["structured_section", "recursive_splitter"])
async def test_xlsx_charts_go_through_the_pipeline_as_their_own_chunks(setup_pipeline, chunker_name):
    from core.chunking.recursive import RecursiveSplitter
    from core.indexing.parsers.tabular.xlsx_parser import XlsxParser
    from openpyxl import Workbook
    from openpyxl.chart import BarChart, Reference

    pipeline, row, _ = setup_pipeline
    if chunker_name == "recursive_splitter":
        pipeline = replace(
            pipeline,
            chunker=RecursiveSplitter(chunk_size=200, chunk_overlap_rate=0.0, length_function=lambda t: len(t.split())),
        )
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Sales"
    for values in (["Month", "2025", "2026"], ["Jan", 100, 200], ["Feb", 110, 210]):
        sheet.append(values)
    chart = BarChart()
    chart.title = "Monthly revenue"
    chart.add_data(Reference(sheet, min_col=2, min_row=1, max_col=3, max_row=3), titles_from_data=True)
    chart.set_categories(Reference(sheet, min_col=1, min_row=2, max_row=3))
    sheet.add_chart(chart, "E2")
    output = BytesIO()
    workbook.save(output)
    workbook.close()
    row["document"] = Document(
        id="charts-file",
        filename="sales.xlsx",
        content_type=DocumentType.XLSX,
        partition="customers",
        raw_bytes=output.getvalue(),
    )

    result = await replace(pipeline, parser=XlsxParser()).run(row)

    assert result["stage"] == "stored"
    chunks = [chunk for group, _ in pipeline.vector_store.calls for chunk in group]
    charts = [chunk for chunk in chunks if chunk.metadata.get("xlsx_content_kind") == "chart"]
    assert len(charts) == 1
    assert "Chart: Monthly revenue" in charts[0].text
    assert "| Jan | 100 | 200 |" in charts[0].text
    assert charts[0].metadata["chart_id"] == "sheet:0:chart:1"
    assert charts[0].metadata["chart_source_table_ids"] == ["sheet:0:table:0"]
    assert charts[0].metadata["sheet_name"] == "Sales"
    assert any(chunk.metadata.get("xlsx_content_kind") == "table" for chunk in chunks)


async def test_batches_reuse_per_file_pipeline_setup(setup_pipeline):
    pipeline, row, _ = setup_pipeline
    resolved = []

    def resolve_window(name):
        resolved.append(name)
        return 8_192

    pipeline = replace(pipeline, embedder_window_resolver=resolve_window)

    await pipeline.run(row)

    assert row["batch_count"] == 3
    assert resolved == ["default"]


async def test_csv_detects_language_once_after_all_batches(setup_pipeline, monkeypatch):
    pipeline, row, _ = setup_pipeline
    detected_samples = []

    def detect_language(text, *, min_confidence=0.0):
        detected_samples.append(text)
        return "fr"

    monkeypatch.setattr(runtime_module, "detect_language", detect_language)

    async def tag_after_storing(messages):
        assert len(pipeline.vector_store.calls) == 3
        return '["Customers"]'

    llm = SimpleNamespace(chat=AsyncMock(side_effect=tag_after_storing))
    pipeline = replace(pipeline, topic_tagger=TopicTagger(llm, "topic prompt"))
    row.update(filename="people.csv", indexation_config={"enable_topic_tagging": True})

    await pipeline.run(row)

    assert len(detected_samples) == 1
    assert "Alice" in detected_samples[0] and "Eve" in detected_samples[0]
    assert "Source" not in detected_samples[0]
    assert row["language"] == "fr"
    llm.chat.assert_awaited_once()


async def test_csv_batches_do_not_overwrite_a_markdown_sidecar(setup_pipeline, tmp_path):
    pipeline, row, _ = setup_pipeline
    upload = tmp_path / "people.csv"
    upload.write_text(row["document"].text, encoding="utf-8")
    row["document"].source_path = str(upload)
    row["document"].metadata["source"] = str(upload)
    pipeline = replace(pipeline, save_markdown=True, upload_store=FsObjectStore(tmp_path))

    await pipeline.run(row)

    assert not (tmp_path / "people.csv.md").exists()


async def test_long_csv_cell_is_stored_as_labelled_continuations(setup_pipeline):
    pipeline, row, _ = setup_pipeline
    note = " ".join(f"word{number}" for number in range(160))
    row["document"].text = f"id,name,note\n024,Theo,{note}\n"

    result = await pipeline.run(row)

    chunks = [chunk for group, _ in pipeline.vector_store.calls for chunk in group]
    assert result["stored_count"] == len(chunks) > 1
    recovered_parts = []
    for number, chunk in enumerate(chunks, start=1):
        assert chunk.metadata["source"] == "people.csv"
        assert chunk.metadata["csv_row_start"] == chunk.metadata["csv_row_end"] == 2
        assert chunk.metadata["csv_row_number"] == 2
        assert chunk.metadata["csv_column"] == "note"
        assert chunk.metadata["csv_part"] == number
        assert chunk.metadata["csv_parts_total"] == len(chunks)
        assert "| id | name | note |" in chunk.text
        assert "| 024 | Theo |" in chunk.text
        recovered_parts.append(chunk.text.split("] ", 1)[1].rsplit(" |", 1)[0])
    assert "".join(recovered_parts) == note


@pytest.mark.parametrize("defer", [False, True])
@pytest.mark.parametrize("file_format", ["csv", "xlsx"])
async def test_replacement_snapshots_once_and_keeps_old_ids_until_success(setup_pipeline, defer, file_format):
    pipeline, row, _ = setup_pipeline
    if file_format == "xlsx":
        pipeline = _use_workbook(pipeline, row)
    pipeline = replace(pipeline, defer_replace_cleanup=defer)
    row["replace"] = True
    await pipeline.run(row)
    store = pipeline.vector_store
    assert store.lookups == 1
    assert len(store.calls) == 3
    assert store.deleted_filters == []
    if defer:
        assert row["_replace_old_chunk_ids"] == ["old-chunk"]
        assert store.deleted_ids == []
    else:
        assert store.deleted_ids == ["old-chunk"]


@pytest.mark.parametrize("failure", ["parse", "chunk", "embed", "store"])
@pytest.mark.parametrize("file_format", ["csv", "xlsx"])
async def test_later_failure_cleans_only_current_attempt(setup_pipeline, failure, file_format):
    pipeline, row, _ = setup_pipeline
    if file_format == "xlsx":
        pipeline = _use_workbook(pipeline, row)
    row["replace"] = True
    if failure == "parse":
        original = pipeline.parser.iter_batches

        def fail_after_first_batch(document):
            with closing(original(document)) as batches:
                yield next(batches)
                raise OSError("CSV read failed")

        pipeline.parser.iter_batches = fail_after_first_batch
        error, message = OSError, "CSV read failed"
    elif failure == "store":
        pipeline.vector_store.fail_at = 2
        error, message = RuntimeError, "store unavailable"
    elif failure == "embed":
        original = pipeline.embedder.embed

        async def fail_second_embed(texts):
            if pipeline.vector_store.calls:
                raise RuntimeError("embed unavailable")
            return await original(texts)

        pipeline.embedder.embed = fail_second_embed
        error, message = RuntimeError, "embed unavailable"
    else:
        original = pipeline.chunker.chunk

        def fail_second_chunk(document, partition):
            if pipeline.vector_store.calls:
                raise RuntimeError("chunk unavailable")
            return original(document, partition=partition)

        pipeline.chunker.chunk = fail_second_chunk
        error, message = RuntimeError, "chunk unavailable"
    with pytest.raises(error, match=message):
        await pipeline.run(row)
    store = pipeline.vector_store
    assert store.deleted_ids == []
    assert store.deleted_filters == [
        {
            "partition": "customers",
            "file_id": "csv-file",
            INDEXING_TASK_ID_METADATA_KEY: "current-attempt",
        }
    ]
    assert "_replace_old_chunk_ids" not in row
    assert "chunks" not in row and "processed_document" not in row
    assert pipeline.parser.closed


@pytest.mark.parametrize("file_format", ["csv", "xlsx"])
async def test_a_queue_attempt_tags_its_chunks_and_cleans_only_its_own(setup_pipeline, file_format):
    """Section 4 on the tabular path: each chunk carries the attempt, and a failure removes that attempt's only."""
    pipeline, row, _ = setup_pipeline
    if file_format == "xlsx":
        pipeline = _use_workbook(pipeline, row)
    row["attempt"] = 3
    pipeline.vector_store.fail_at = 2

    with pytest.raises(RuntimeError, match="store unavailable"):
        await pipeline.run(row)

    store = pipeline.vector_store
    stored = [chunk for group, _ in store.calls for chunk in group]
    assert stored
    assert all(chunk.metadata[INDEXING_ATTEMPT_METADATA_KEY] == 3 for chunk in stored)
    assert store.deleted_filters == [
        {
            "partition": "customers",
            "file_id": "csv-file",
            INDEXING_TASK_ID_METADATA_KEY: "current-attempt",
            INDEXING_ATTEMPT_METADATA_KEY: 3,
        }
    ]


async def test_empty_csv_does_not_delete_existing_index(setup_pipeline):
    pipeline, row, _ = setup_pipeline
    row["replace"] = True
    row["document"].text = ""
    await pipeline.run(row)
    assert row["stored_count"] == row["batch_count"] == row["chunk_count"] == 0
    assert pipeline.vector_store.calls == pipeline.vector_store.deleted_ids == []


@pytest.mark.parametrize("wrapped", [False, True])
async def test_dispatcher_uses_csv_settings_even_with_pdf_preset(setup_pipeline, wrapped):
    pipeline, row, _ = setup_pipeline
    config = SimpleNamespace(loader=LoaderConfig(csv_batch_size=2, csv_delimiter=";"))
    dispatcher = ParserDispatcher(config)
    parser = dispatcher.for_pdf_strategy("pymupdf") if wrapped else dispatcher
    pipeline = replace(pipeline, parser=parser)
    row["document"].text = row["document"].text.replace(",", ";")
    await pipeline.run(row)
    assert row["batch_count"] == 3
    assert "| 1 | Alice |" in pipeline.vector_store.calls[0][0][0].text


async def test_worker_keeps_csv_on_disk(tmp_path, monkeypatch):
    path = tmp_path / "upload-without-extension"
    path.write_text("id,name\n1,Alice\n")

    def reject_full_read(*args, **kwargs):
        raise AssertionError("CSV must not be read into raw_bytes")

    monkeypatch.setattr(type(path), "read_bytes", reject_full_read)
    document = await _load_document(str(path), {"file_id": "csv-file", "filename": "people.csv"}, "customers")
    assert document.content_type is DocumentType.CSV
    assert document.raw_bytes is None
    assert document.source_path == str(path)
    assert LoaderConfig().mimetypes.to_dict()["text/csv"] == ".csv"


async def test_contextualization_is_skipped_and_recorded_as_degraded(setup_pipeline):
    pipeline, row, events = setup_pipeline
    factory_calls = []

    def contextualizer_factory(name):
        factory_calls.append(name)
        return object()

    pipeline = replace(pipeline, contextualizer_factory=contextualizer_factory)
    row["indexation_config"] = {"enable_contextualization": True}
    result = await pipeline.run(row)

    assert result["stage"] == "stored"
    assert result["degraded_stages"]["contextualize"] == "CSV streaming skips chunk contextualization"
    assert factory_calls == ["default"]
    assert events == ["parse", "embed", "store"] * 3


async def test_csv_tags_once_after_all_batches_with_preset_and_prompt(setup_pipeline):
    pipeline, row, events = setup_pipeline
    observed = []
    tracker = StageTracker(row["task_id"], deliver=lambda event, summary, tail: observed.append(event) or True)

    async def tag_after_storing(messages):
        assert len(pipeline.vector_store.calls) == 3
        return '["Customers", "Contacts", "Other"]'

    llm = SimpleNamespace(chat=AsyncMock(side_effect=tag_after_storing))
    tagger = TopicTagger(llm, "default prompt")
    pipeline = replace(pipeline, topic_tagger=tagger)
    row.update(
        filename="people.csv",
        language="fr",
        topic_tagger_prompt="custom prompt",
        indexation_config={"enable_topic_tagging": True, "max_topic_tags": 2},
    )
    await pipeline.run(row, stage_tracker=tracker)
    llm.chat.assert_awaited_once()
    messages = llm.chat.call_args.args[0]
    assert messages[0]["content"] == "custom prompt"
    assert "Language: fr" in messages[1]["content"]
    assert "people.csv" in messages[1]["content"]
    assert "Alice" in messages[1]["content"] and "Eve" in messages[1]["content"]
    assert row["topic_tags"] == ["Customers", "Contacts"]
    assert events == ["parse", "embed", "store"] * 3
    topic_events = [event for event in observed if event is not None and event.stage_id == "topic_tag"]
    assert [event.status for event in topic_events] == [StageEventStatus.STARTED, StageEventStatus.COMPLETED]
    assert row["stage"] == "stored"
    assert "chunks" not in row


@pytest.mark.parametrize("failed_csv", [True, False])
async def test_csv_does_not_tag_failed_or_empty_file(setup_pipeline, failed_csv):
    pipeline, row, _ = setup_pipeline
    tagger = SimpleNamespace(tag=AsyncMock(return_value=[]))
    pipeline = replace(pipeline, topic_tagger=tagger)
    if failed_csv:
        observed = []
        tracker = StageTracker(row["task_id"], deliver=lambda event, summary, tail: observed.append(event) or True)

        def fail_to_read(_document):
            raise OSError("CSV read failed")
            yield  # pragma: no cover

        pipeline.parser.iter_batches = fail_to_read
        with pytest.raises(OSError, match="CSV read failed"):
            await pipeline.run(row, stage_tracker=tracker)
        tagger.tag.assert_not_awaited()
        parse_events = [event for event in observed if event is not None and event.stage_id == "parse"]
        assert [event.status for event in parse_events] == [StageEventStatus.STARTED, StageEventStatus.FAILED]
        assert parse_events[-1].failure_effect is StageFailureEffect.TASK_FAILED
    else:
        # The real tagger returns immediately without calling the LLM for no chunks.
        llm = SimpleNamespace(chat=AsyncMock())
        pipeline = replace(pipeline, topic_tagger=TopicTagger(llm, "topics"))
        row["document"].text = ""
        await pipeline.run(row)
        llm.chat.assert_not_awaited()
        assert row["topic_tags"] == []


@pytest.mark.parametrize("failure", ["bad_response", "stage_error", "timeout"])
async def test_csv_tag_failure_preserves_successful_indexing(setup_pipeline, failure):
    pipeline, row, _ = setup_pipeline
    observed = []
    tracker = StageTracker(row["task_id"], deliver=lambda event, summary, tail: observed.append(event) or True)
    if failure == "bad_response":
        llm = SimpleNamespace(chat=AsyncMock(return_value="not JSON"))
        tagger = TopicTagger(llm, "topics")
    else:
        tagger = SimpleNamespace(tag=AsyncMock(side_effect=RuntimeError("LLM unavailable")))
    pipeline = replace(pipeline, topic_tagger=tagger)
    if failure == "timeout":
        pipeline = replace(pipeline, timeouts=PipelineTimeouts(topic_tag=0))
    await pipeline.run(row, stage_tracker=tracker)
    assert row["stage"] == "stored"
    assert row["stored_count"] > 0
    assert row["topic_tags"] == []
    assert "topic_tag" in row["degraded_stages"]
    assert pipeline.vector_store.deleted_filters == []
    topic_events = [event for event in observed if event is not None and event.stage_id == "topic_tag"]
    assert [event.status for event in topic_events] == [StageEventStatus.STARTED, StageEventStatus.FAILED]
    assert topic_events[-1].failure_effect is StageFailureEffect.CONTINUED_DEGRADED


async def test_disabled_csv_tagging_never_calls_tagger(setup_pipeline):
    pipeline, row, _ = setup_pipeline
    tagger = SimpleNamespace(tag=AsyncMock())
    pipeline = replace(pipeline, topic_tagger=tagger)
    row["indexation_config"] = {"enable_topic_tagging": False}
    await pipeline.run(row)
    tagger.tag.assert_not_awaited()


async def test_cancellation_during_tagging_cleans_stored_batches(setup_pipeline):
    pipeline, row, _ = setup_pipeline
    observed = []
    tracker = StageTracker(row["task_id"], deliver=lambda event, summary, tail: observed.append(event) or True)
    started = asyncio.Event()

    async def wait_forever(*args, **kwargs):
        started.set()
        await asyncio.Event().wait()

    pipeline = replace(pipeline, topic_tagger=SimpleNamespace(tag=wait_forever))
    task = asyncio.create_task(pipeline.run(row, stage_tracker=tracker))
    await asyncio.wait_for(started.wait(), 5)
    assert len(pipeline.vector_store.calls) == 3
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(pipeline.vector_store.deleted_filters) == 1
    assert "topic_tags" not in row and "chunks" not in row
    topic_events = [event for event in observed if event is not None and event.stage_id == "topic_tag"]
    assert [event.status for event in topic_events] == [StageEventStatus.STARTED, StageEventStatus.CANCELLED]


@pytest.mark.parametrize("file_format", ["csv", "xlsx"])
async def test_cancel_during_read_returns_promptly_and_defers_generator_close(setup_pipeline, file_format):
    pipeline, row, _ = setup_pipeline
    observed = []
    tracker = StageTracker(row["task_id"], deliver=lambda event, summary, tail: observed.append(event) or True)
    if file_format == "xlsx":
        pipeline = _use_workbook(pipeline, row)
    started, release = threading.Event(), threading.Event()
    original = pipeline.parser.iter_batches

    def blocking_batches(document):
        started.set()
        release.wait(timeout=5)
        yield from original(document)

    pipeline.parser.iter_batches = blocking_batches
    task = asyncio.create_task(pipeline.run(row, stage_tracker=tracker))
    try:
        assert await asyncio.to_thread(started.wait, 5)
        task.cancel()
        await asyncio.sleep(0)
        assert task.done()
        assert not pipeline.parser.closed
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    for _ in range(100):
        if pipeline.parser.closed:
            break
        await asyncio.sleep(0.01)
    assert pipeline.parser.closed
    assert pipeline.vector_store.calls == []
    parse_events = [event for event in observed if event is not None and event.stage_id == "parse"]
    assert [event.status for event in parse_events] == [StageEventStatus.STARTED, StageEventStatus.CANCELLED]


async def test_parse_timeout_returns_promptly_and_defers_generator_close(setup_pipeline):
    pipeline, row, _ = setup_pipeline
    started, release = threading.Event(), threading.Event()
    original = pipeline.parser.iter_batches

    def blocking_batches(document):
        try:
            started.set()
            release.wait(timeout=5)
            yield from original(document)
        finally:
            pipeline.parser.closed = True

    pipeline.parser.iter_batches = blocking_batches
    pipeline = replace(pipeline, timeouts=PipelineTimeouts(parse=0.01))

    try:
        with pytest.raises(TimeoutError):
            await pipeline.run(row)
        assert await asyncio.to_thread(started.wait, 5)
        assert not pipeline.parser.closed
    finally:
        release.set()
    for _ in range(100):
        if pipeline.parser.closed:
            break
        await asyncio.sleep(0.01)
    assert pipeline.parser.closed


async def test_exhausted_parse_budget_stops_before_reading(setup_pipeline):
    pipeline, row, events = setup_pipeline
    observed = []
    tracker = StageTracker(row["task_id"], deliver=lambda event, summary, tail: observed.append(event) or True)
    pipeline = replace(pipeline, timeouts=PipelineTimeouts(parse=-1))
    with pytest.raises(TimeoutError, match="parse time budget"):
        await pipeline.run(row, stage_tracker=tracker)
    assert events == []
    parse_events = [event for event in observed if event is not None and event.stage_id == "parse"]
    assert [event.status for event in parse_events] == [StageEventStatus.STARTED, StageEventStatus.FAILED]


@pytest.mark.parametrize("file_format", ["csv", "xlsx"])
async def test_a_stop_requested_between_batches_removes_the_attempts_chunks(setup_pipeline, file_format):
    """A queue job's cancel stops a tabular file before its next batch, and its stored batches go."""
    from core.utils.exceptions import IndexingCancelledError

    pipeline, row, _ = setup_pipeline
    if file_format == "xlsx":
        pipeline = _use_workbook(pipeline, row)
    row["attempt"] = 2
    store = pipeline.vector_store

    with pytest.raises(IndexingCancelledError):
        await pipeline.run(row, stop_requested=lambda: bool(store.calls))

    assert len(store.calls) == 1
    assert store.deleted_filters == [
        {
            "partition": "customers",
            "file_id": "csv-file",
            INDEXING_TASK_ID_METADATA_KEY: "current-attempt",
            INDEXING_ATTEMPT_METADATA_KEY: 2,
        }
    ]
