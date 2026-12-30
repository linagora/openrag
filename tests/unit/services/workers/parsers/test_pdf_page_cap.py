"""Every PDF parser converts the same pages of a PDF: its first ``MAX_PDF_PAGES`` (#1519).

Docling, PyMuPDF and the OCR client had no cap: a PDF with a very high page
count held a worker's CPU and memory for every page, where Marker stops at 2,000.
"""

from __future__ import annotations

import asyncio
import json
import logging
import pickle
import time
from types import SimpleNamespace

import pymupdf
import pytest
from core.indexing import pdf_page_cap as page_cap_module
from core.indexing.parsers.pdf import pymupdf as pymupdf_parser
from core.indexing.pdf_integrity import pdfium_page_count
from core.indexing.pdf_page_cap import pdf_page_cap
from core.models.document import Document, DocumentType
from core.utils.failure_kind import Failure, classify_failure
from docling.backend.pdf_backend import PdfDocumentBackend
from docling.backend.pypdfium2_backend import PyPdfiumDocumentBackend
from docling.datamodel.base_models import ConversionStatus, InputFormat
from docling.datamodel.pipeline_options import PdfPipelineOptions
from docling.datamodel.settings import settings
from docling.document_converter import DocumentConverter, PdfFormatOption
from docling.pipeline.base_pipeline import PaginatedPipeline
from ray.exceptions import RayTaskError
from services.inference.parsers import _base_openai_parser
from services.inference.parsers.dotsocr import DotsOCRPdfClient
from services.workers.parsers import docling_workers, marker_workers, pdf_runtime
from services.workers.stages.parse import _parse_with_timeout

CAP = 3


@pytest.fixture(autouse=True)
def _small_cap(monkeypatch):
    monkeypatch.setattr(page_cap_module, "MAX_PDF_PAGES", CAP)


def _pdf(tmp_path, pages: int) -> str:
    path = tmp_path / f"{pages}p.pdf"
    with pymupdf.open() as doc:
        for number in range(1, pages + 1):
            doc.new_page().insert_text((72, 72), f"page {number}")
        doc.save(path)
    return str(path)


class _Logger:
    def __init__(self):
        self.warnings: list[str] = []

    def bind(self, **_k):
        return self

    def info(self, *_a, **_k):
        pass

    def warning(self, message, *_a, **_k):
        self.warnings.append(message)


@pytest.mark.parametrize("limit", [0, -1])
def test_zero_or_a_negative_limit_disables_the_cap(monkeypatch, limit):
    monkeypatch.setattr(page_cap_module, "MAX_PDF_PAGES", limit)

    assert pdf_page_cap() is None


def test_every_pdf_parser_reads_the_one_shared_cap():
    """One constant, not a copy each parser could let drift."""
    assert pdf_runtime.pdf_page_cap is pdf_page_cap, "Marker reads the cap through pdf_runtime"
    assert docling_workers.pdf_page_cap is pdf_page_cap
    assert pymupdf_parser.pdf_page_cap is pdf_page_cap
    assert _base_openai_parser.pdf_page_cap is pdf_page_cap


# ---------------------------------------------------------------------------
# Docling
# ---------------------------------------------------------------------------


class _PagesOnlyPipeline(PaginatedPipeline):
    """Docling's own PDF page loop with no model in it: what it converts is
    exactly the pages it selected, and the test needs no model weights."""

    def __init__(self, pipeline_options):
        super().__init__(pipeline_options)
        self.build_pipe = []

    def initialize_page(self, conv_res, page):
        page._backend = conv_res.input._backend.load_page(page.page_no)
        page.size = page._backend.get_size()
        return page

    def _determine_status(self, conv_res):
        return ConversionStatus.SUCCESS

    @classmethod
    def get_default_options(cls):
        return PdfPipelineOptions()

    @classmethod
    def is_backend_supported(cls, backend):
        return isinstance(backend, PdfDocumentBackend)


def _docling_worker():
    worker_class = docling_workers.DoclingWorker.__ray_metadata__.modified_class
    worker = worker_class.__new__(worker_class)
    worker.document_timeout = None
    worker.converter = DocumentConverter(
        format_options={
            InputFormat.PDF: PdfFormatOption(pipeline_cls=_PagesOnlyPipeline, backend=PyPdfiumDocumentBackend)
        }
    )
    return worker


def _docling_pool(worker):
    pool_class = docling_workers.DoclingPool.__ray_metadata__.modified_class
    pool = pool_class.__new__(pool_class)
    pool.logger = _Logger()
    pool.config = SimpleNamespace(
        loader=SimpleNamespace(docling_timeout=30, docling_max_task_retry=0, docling_retry_base_delay=0.01)
    )
    pool._queue = asyncio.Queue()
    pool._queue.put_nowait(
        SimpleNamespace(convert=SimpleNamespace(remote=lambda path, page_range=None: worker.convert(path, page_range)))
    )
    return pool


async def _passthrough(future, **_kwargs):
    return await future


@pytest.mark.parametrize(("pages", "converted"), [(CAP + 2, CAP), (CAP, CAP), (CAP - 1, CAP - 1)])
async def test_docling_converts_only_the_first_pages_of_a_pdf_over_the_cap(monkeypatch, tmp_path, pages, converted):
    monkeypatch.setattr(docling_workers, "call_ray_actor_with_timeout", _passthrough)
    pool = _docling_pool(_docling_worker())

    result = await pool.process_pdf(_pdf(tmp_path, pages))

    assert [page.page_no for page in result.pages] == list(range(converted))
    if pages > CAP:
        assert pool.logger.warnings == [f"PDF has {pages} pages; processing only the first {CAP} (max page cap)"]
    else:
        assert pool.logger.warnings == []


async def test_docling_converts_every_page_when_the_cap_is_disabled(monkeypatch, tmp_path):
    monkeypatch.setattr(page_cap_module, "MAX_PDF_PAGES", 0)
    monkeypatch.setattr(docling_workers, "call_ray_actor_with_timeout", _passthrough)
    pool = _docling_pool(_docling_worker())

    result = await pool.process_pdf(_pdf(tmp_path, CAP + 2))

    assert len(result.pages) == CAP + 2
    assert pool.logger.warnings == []


async def test_docling_still_caps_a_pdf_whose_page_count_it_could_not_read(monkeypatch, tmp_path):
    """The pre-check failing for a reason that is not the file's leaves the
    conversion to go ahead; it must not go ahead uncapped."""

    def unreadable(_path):
        raise OSError("transient")

    monkeypatch.setattr(docling_workers, "pdfium_page_count", unreadable)
    monkeypatch.setattr(docling_workers, "call_ray_actor_with_timeout", _passthrough)
    pool = _docling_pool(_docling_worker())

    result = await pool.process_pdf(_pdf(tmp_path, CAP + 2))

    assert len(result.pages) == CAP


async def test_a_docling_worker_called_without_a_range_converts_every_page(tmp_path):
    """What a pool from the previous release calls during a rolling deploy."""
    result = await _docling_worker().convert(_pdf(tmp_path, CAP + 2))

    assert len(result.pages) == CAP + 2


# ---------------------------------------------------------------------------
# Marker
# ---------------------------------------------------------------------------


def _marker_pool(chunk_size: int):
    pool_class = marker_workers.MarkerPool.__ray_metadata__.modified_class
    pool = pool_class.__new__(pool_class)
    pool.logger = _Logger()
    pool.config = SimpleNamespace(
        loader=SimpleNamespace(marker_chunk_size=chunk_size, marker_max_image_mb_per_document=0)
    )
    pool.converted: list[int] = []

    async def process_chunk(file_path, page_range, label, owner=None, extract_images=True):
        pool.converted.extend(page_range if page_range is not None else range(pdfium_page_count(file_path)))
        return "", {}

    pool._process_chunk = process_chunk
    return pool


@pytest.mark.parametrize("chunk_size", [0, 2, 100], ids=["unchunked", "chunked", "one-chunk"])
@pytest.mark.parametrize(("pages", "converted"), [(CAP + 2, CAP), (CAP - 1, CAP - 1)])
async def test_marker_converts_only_the_first_pages_of_a_pdf_over_the_cap(tmp_path, chunk_size, pages, converted):
    pool = _marker_pool(chunk_size)

    await pool.process_pdf(_pdf(tmp_path, pages))

    assert sorted(pool.converted) == list(range(converted))
    if pages > CAP:
        assert pool.logger.warnings == [f"PDF has {pages} pages; processing only the first {CAP} (max page cap)"]
    else:
        assert pool.logger.warnings == []


# ---------------------------------------------------------------------------
# PyMuPDF
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "extract", [pymupdf_parser._extract_text, pymupdf_parser._extract_markdown], ids=["text", "markdown"]
)
@pytest.mark.parametrize(("pages", "converted"), [(CAP + 2, CAP), (CAP, CAP), (CAP - 1, CAP - 1)])
def test_pymupdf_converts_only_the_first_pages_of_a_pdf_over_the_cap(monkeypatch, tmp_path, extract, pages, converted):
    logger = _Logger()
    monkeypatch.setattr(pymupdf_parser, "logger", logger)

    texts, _ = extract(_pdf(tmp_path, pages), "f.pdf")

    assert texts == [f"page {number}" for number in range(1, converted + 1)]
    if pages > CAP:
        assert logger.warnings == [f"PDF has {pages} pages; processing only the first {CAP} (max page cap)"]
    else:
        assert logger.warnings == []


def test_pymupdf_converts_every_page_when_the_cap_is_disabled(monkeypatch, tmp_path):
    monkeypatch.setattr(page_cap_module, "MAX_PDF_PAGES", 0)

    texts, _ = pymupdf_parser._extract_markdown(_pdf(tmp_path, CAP + 2), "f.pdf")

    assert len(texts) == CAP + 2


def test_pymupdf_retries_on_a_cleaned_copy_of_the_first_pages_only(monkeypatch, tmp_path):
    """The cleaned copy is written from the capped document, so the retry
    after a MuPDF error converts no more pages than the first attempt."""
    to_markdown = pymupdf_parser._to_markdown
    seen: list[int] = []

    def fails_once(doc):
        seen.append(doc.page_count)
        if len(seen) == 1:
            raise RuntimeError("code=4: no font file for digest")
        return to_markdown(doc)

    monkeypatch.setattr(pymupdf_parser, "_to_markdown", fails_once)
    monkeypatch.setattr(pymupdf_parser, "logger", _Logger())

    texts, _ = pymupdf_parser._extract_markdown(_pdf(tmp_path, CAP + 2), "f.pdf")

    assert seen == [CAP, CAP]
    assert texts == [f"page {number}" for number in range(1, CAP + 1)]


# ---------------------------------------------------------------------------
# OCR client (DotsOCRLoader, OpenAILoader)
# ---------------------------------------------------------------------------


class _VLM:
    def __init__(self):
        self.calls = 0

    async def caption_image(self, _png, prompt=None):
        self.calls += 1
        return json.dumps([{"bbox": [0, 0, 10, 10], "category": "Text", "text": f"page {self.calls}"}])


def _pdf_document(tmp_path, pages: int) -> Document:
    with open(_pdf(tmp_path, pages), "rb") as file:
        return Document(filename="f.pdf", content_type=DocumentType.PDF, raw_bytes=file.read())


@pytest.mark.parametrize(("pages", "converted"), [(CAP + 2, CAP), (CAP, CAP), (CAP - 1, CAP - 1)])
async def test_the_ocr_client_renders_only_the_first_pages_of_a_pdf_over_the_cap(caplog, tmp_path, pages, converted):
    vlm = _VLM()

    with caplog.at_level(logging.WARNING, logger=_base_openai_parser.__name__):
        result = await DotsOCRPdfClient(vlm, scale=0.1).parse(_pdf_document(tmp_path, pages))

    assert result.page_count == converted
    assert vlm.calls == converted
    warnings = [record.getMessage() for record in caplog.records if record.name == _base_openai_parser.__name__]
    if pages > CAP:
        assert warnings == [f"PDF has {pages} pages; processing only the first {CAP} (max page cap)"]
    else:
        assert warnings == []


async def test_the_ocr_client_renders_every_page_when_the_cap_is_disabled(monkeypatch, tmp_path):
    monkeypatch.setattr(page_cap_module, "MAX_PDF_PAGES", 0)
    vlm = _VLM()

    result = await DotsOCRPdfClient(vlm, scale=0.1).parse(_pdf_document(tmp_path, CAP + 2))

    assert result.page_count == CAP + 2
    assert vlm.calls == CAP + 2


async def _across_ray(call):
    """Await ``call`` as a Ray actor's method: its error arrives pickled, without its
    ``__cause__``, under Ray's own wrapper."""
    try:
        return await call
    except Exception as exc:
        raise RayTaskError(
            "method", "remote traceback", pickle.loads(pickle.dumps(exc))
        ).as_instanceof_cause() from None


async def test_a_conversion_stopped_at_its_bound_runs_once_and_settles_as_a_parse_timeout(monkeypatch, tmp_path):
    """Worker, pool, loader and parse stage. Run once: the same file stops at the same
    bound, and a late retry would outlive the bounds around it."""
    stopped = "Docling stopped converting report.pdf after its 54s document bound"
    calls = []

    async def convert(path, page_range=None):
        calls.append(path)
        raise docling_workers.DoclingDocumentTimeout(stopped)

    pool = _docling_pool(None)
    pool.config.loader.docling_max_task_retry = 3
    pool._queue = asyncio.Queue()
    pool._queue.put_nowait(
        SimpleNamespace(
            convert=SimpleNamespace(remote=lambda *args: asyncio.ensure_future(_across_ray(convert(*args))))
        )
    )
    conversion = docling_workers.RayDoclingConversion.__new__(docling_workers.RayDoclingConversion)
    conversion.config = pool.config
    process_pdf = SimpleNamespace(remote=lambda file: asyncio.ensure_future(_across_ray(pool.process_pdf(file))))
    monkeypatch.setattr(conversion, "_pool", lambda: SimpleNamespace(process_pdf=process_pdf))
    document = _pdf_document(tmp_path, 2)

    with pytest.raises(docling_workers.DoclingDocumentTimeout) as raised:
        await _parse_with_timeout(docling_workers.DoclingLoader(conversion, memory_limit_mb=0), document, timeout=60)

    assert len(calls) == 1
    assert str(raised.value) == stopped
    assert classify_failure(raised.value) == Failure("fatal", "parse_timeout", retryable=False)


async def test_docling_stopping_at_its_own_bound_fails_the_conversion(monkeypatch, tmp_path):
    """Docling's own page loop and status: it drops the pages it has not reached and reports a success."""
    results = []

    class _SlowPipeline(_PagesOnlyPipeline):
        _determine_status = PaginatedPipeline._determine_status

        def initialize_page(self, conv_res, page):
            time.sleep(0.02)
            results.append(conv_res)
            return super().initialize_page(conv_res, page)

    worker = _docling_worker()
    worker.document_timeout = 0.01
    worker.converter = DocumentConverter(
        format_options={
            InputFormat.PDF: PdfFormatOption(
                pipeline_cls=_SlowPipeline,
                pipeline_options=PdfPipelineOptions(document_timeout=worker.document_timeout),
                backend=PyPdfiumDocumentBackend,
            )
        }
    )
    pages = settings.perf.page_batch_size + 2

    with pytest.raises(docling_workers.DoclingDocumentTimeout, match=rf"{pages}p\.pdf"):
        await worker.convert(_pdf(tmp_path, pages))
    assert results[0].status == ConversionStatus.SUCCESS
    assert len(results[0].pages) == settings.perf.page_batch_size
