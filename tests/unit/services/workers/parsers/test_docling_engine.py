"""DoclingBackend: Docling on the local PDF engine, in child processes like Marker.

The engine itself (slots, recycling, close) is covered by ``test_pdf_engine``;
here, what Docling gives it, what its child does, and how the loader reads the
chunks it sends back.
"""

from __future__ import annotations

import itertools
import multiprocessing
import os
import pickle
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import torch
from core.config.indexation import LoaderConfig
from core.models.document import Document, DocumentType
from core.utils.exceptions import ChunkTimeoutError
from docling.datamodel.settings import DEFAULT_PAGE_RANGE
from docling_core.types.doc.base import BoundingBox, Size
from docling_core.types.doc.document import DoclingDocument, ImageRef, ProvenanceItem
from docling_core.types.doc.labels import DocItemLabel
from PIL import Image
from services.workers.parsers import docling_runtime, docling_workers
from services.workers.parsers.docling_engine import DoclingBackend, local_docling_engine
from services.workers.parsers.docling_runtime import DoclingPages
from services.workers.parsers.docling_workers import DoclingLoader, RayDoclingConversion
from services.workers.parsers.parser_dispatcher import ParserDispatcher
from services.workers.parsers.pdf_engine import LocalPdfEngine


def _config(**loader) -> SimpleNamespace:
    settings = {
        "docling_max_tasks_per_worker": 2,
        "docling_chunk_size": 0,
        "docling_child_timeout": 57.0,
        "docling_document_timeout": 54.0,
        "docling_timeout": 60,
        "docling_max_task_retry": 3,
        "docling_retry_base_delay": 2.0,
        "docling_parse_memory_limit_mb": 0,
        "docling_max_tasks_per_child": 20,
        "file_loaders": SimpleNamespace(pdf="DoclingLoader"),
    }
    settings.update(loader)
    return SimpleNamespace(loader=SimpleNamespace(**settings))


def _document(first_page: int, last_page: int) -> DoclingDocument:
    """Pages *first_page*..*last_page*, each with one line of text and one picture."""
    document = DoclingDocument(name="report")
    for page_no in range(first_page, last_page + 1):
        document.add_page(page_no=page_no, size=Size(width=100, height=100))
        prov = ProvenanceItem(page_no=page_no, bbox=BoundingBox(l=0, t=0, r=10, b=10), charspan=(0, 0))
        document.add_text(label=DocItemLabel.TEXT, text=f"text of page {page_no}", prov=prov)
        image = ImageRef.from_pil(Image.new("RGB", (2, 2)), dpi=72)
        document.add_picture(image=image, prov=prov)
    return document


def _chunk(first_page: int, last_page: int) -> DoclingPages:
    return DoclingPages(document=_document(first_page, last_page), pages=list(range(first_page - 1, last_page)))


# ── The backend ──────────────────────────────────────────────────────


def test_the_engine_runs_on_the_docling_settings():
    settings = DoclingBackend(_config(docling_parse_memory_limit_mb=4096)).settings

    assert (settings.slots, settings.chunk_size, settings.child_timeout, settings.file_timeout) == (2, 0, 57.0, 60)
    assert (settings.max_retries, settings.retry_base_delay) == (3, 2.0)
    assert (settings.memory_limit_mb, settings.max_tasks_per_child) == (4096, 20)


def test_by_default_docling_converts_a_whole_pdf_in_one_child_with_no_ceiling():
    """Chunking can cut a table at a chunk boundary: it stays opt-in."""
    loader = LoaderConfig()

    assert (loader.docling_chunk_size, loader.docling_parse_memory_limit_mb) == (0, 0)


@pytest.mark.parametrize(
    "loader",
    [
        LoaderConfig(),
        LoaderConfig(docling_timeout=900, parse_timeout=3600, docling_document_timeout_ratio=0.5),
        LoaderConfig(docling_timeout=3600, parse_timeout=60, docling_document_timeout_ratio=0.99),
    ],
    ids=["defaults", "docling_timeout shortest", "parse_timeout shortest"],
)
def test_a_child_is_killed_after_docling_stops_itself_and_before_the_file_s_bound(loader):
    """Docling stops after the page batch that goes over its bound: the child gets half the headroom more."""
    shortest = min(loader.docling_timeout, loader.parse_timeout)

    assert loader.docling_document_timeout < loader.docling_child_timeout < shortest
    assert loader.docling_child_timeout == pytest.approx((loader.docling_document_timeout + shortest) / 2)


def test_each_child_loads_its_own_converter_and_converts_its_chunk():
    backend = DoclingBackend(_config())

    # What each child's initializer gets: the bound its converter stops at.
    assert backend.prepare() == 54.0
    assert DoclingBackend.child_init is docling_runtime.init_child
    assert DoclingBackend.child_convert is docling_runtime.convert_in_child
    assert backend.chunk_args([3, 4]) == ([3, 4],)
    assert backend.chunk_args(None) == (None,)


def test_the_chunks_go_to_the_loader_in_page_order():
    chunks = [_chunk(1, 2), _chunk(3, 4)]

    joiner = DoclingBackend(_config()).joiner("doc.pdf")

    assert joiner.join([joiner.admit(chunk) for chunk in chunks]) == chunks


def test_the_local_docling_engine_runs_the_docling_backend():
    engine = local_docling_engine(_config())

    assert isinstance(engine, LocalPdfEngine)
    assert isinstance(engine._backend, DoclingBackend)


# ── The child ────────────────────────────────────────────────────────


class _Converter:
    """A converter of a ``page_count``-page PDF; ``kept`` are the 0-based pages it converts, every page asked if None."""

    def __init__(
        self,
        error: Exception | None = None,
        *,
        page_count: int = 2,
        kept: list[int] | None = None,
        seconds: float = 0,
    ) -> None:
        self.calls: list[tuple[str, tuple[int, int]]] = []
        self.grad_enabled: list[bool] = []
        self._error = error
        self._page_count = page_count
        self._kept = kept
        self._seconds = seconds

    def convert(self, path: str, *, page_range: tuple[int, int]):
        self.calls.append((path, page_range))
        self.grad_enabled.append(torch.is_grad_enabled())
        if self._error is not None:
            raise self._error
        time.sleep(self._seconds)
        first, last = page_range[0], min(page_range[1], self._page_count)
        kept = list(range(first - 1, last)) if self._kept is None else self._kept
        return SimpleNamespace(
            input=SimpleNamespace(page_count=self._page_count),
            document=_document(first, last),
            pages=[SimpleNamespace(page_no=index) for index in kept],
        )


@pytest.mark.parametrize(
    ("page_range", "page_count", "asked", "pages"),
    [(None, 2, DEFAULT_PAGE_RANGE, [0, 1]), ([10, 11, 12], 20, (11, 13), [10, 11, 12])],
)
def test_a_child_converts_its_pages_and_sends_back_their_document(monkeypatch, page_range, page_count, asked, pages):
    """The engine's page ranges count from 0; Docling's, from 1."""
    converter = _Converter(page_count=page_count)
    monkeypatch.setattr(docling_runtime, "_converter", converter)

    chunk = docling_runtime.convert_in_child("/tmp/doc.pdf", page_range)

    assert converter.calls == [("/tmp/doc.pdf", asked)]
    assert chunk.pages == pages
    assert isinstance(chunk.document, DoclingDocument)
    assert converter.grad_enabled == [False]
    assert torch.is_grad_enabled()


def test_a_child_over_its_memory_ceiling_raises_memory_error(monkeypatch):
    allocator_failure = RuntimeError("[enforce fail] DefaultCPUAllocator: can't allocate memory: 1 bytes")
    monkeypatch.setattr(docling_runtime, "_converter", _Converter(error=allocator_failure))

    with pytest.raises(MemoryError):
        docling_runtime.convert_in_child("/tmp/doc.pdf", None)


def test_a_child_failure_that_is_not_memory_keeps_its_type(monkeypatch):
    monkeypatch.setattr(docling_runtime, "_converter", _Converter(error=ValueError("not a PDF")))

    with pytest.raises(ValueError, match="not a PDF"):
        docling_runtime.convert_in_child("/tmp/doc.pdf", None)


def test_a_child_that_docling_stopped_before_its_last_page_fails_instead_of_sending_a_truncated_document(
    monkeypatch,
):
    """As on the Ray pool: Docling drops the pages past its bound without an error."""
    monkeypatch.setattr(docling_runtime, "_converter", _Converter(page_count=10, kept=[0, 1, 2], seconds=0.05))
    monkeypatch.setattr(docling_runtime, "_document_timeout", 0.01)

    with pytest.raises(docling_runtime.DoclingDocumentTimeout, match=r"doc\.pdf.*\(3 pages done\)"):
        docling_runtime.convert_in_child("/tmp/doc.pdf", None)


def test_a_child_inside_its_document_bound_sends_back_every_page(monkeypatch):
    monkeypatch.setattr(docling_runtime, "_converter", _Converter(page_count=10))
    monkeypatch.setattr(docling_runtime, "_document_timeout", 60.0)

    assert docling_runtime.convert_in_child("/tmp/doc.pdf", None).pages == list(range(10))


def test_a_document_timeout_reaches_the_engine_whole_and_is_not_retried():
    """Pickled back from the child; a ChunkTimeoutError, which the engine never retries."""
    stopped = pickle.loads(pickle.dumps(docling_runtime.DoclingDocumentTimeout("Docling stopped converting a.pdf")))

    assert isinstance(stopped, docling_runtime.DoclingDocumentTimeout)
    assert isinstance(stopped, ChunkTimeoutError)
    assert stopped.message == "Docling stopped converting a.pdf"
    assert docling_workers.DoclingDocumentTimeout is docling_runtime.DoclingDocumentTimeout


class _Pipelines:
    """A converter whose PDF pipeline build is recorded, in *order* and, with times, in *record*."""

    def __init__(self, order: list[str] | None = None, record: Path | None = None, seconds: float = 0) -> None:
        self._order = order
        self._record = record
        self._seconds = seconds

    def initialize_pipeline(self, input_format) -> None:
        if self._order is not None:
            self._order.append(f"models {input_format.value}")
        started = time.monotonic()
        time.sleep(self._seconds)
        if self._record is not None:
            with self._record.open("a") as out:
                out.write(f"{started} {time.monotonic()}\n")


def test_a_child_ties_itself_to_its_parent_then_loads_the_models_then_takes_its_ceiling(monkeypatch, tmp_path):
    order: list[str] = []
    converter = _Pipelines(order)
    monkeypatch.setenv("EASYOCR_MODULE_PATH", str(tmp_path))
    monkeypatch.setattr(docling_runtime, "tie_to_parent", lambda pid: order.append(f"tie {pid}"))
    monkeypatch.setattr(
        docling_runtime,
        "build_converter",
        lambda document_timeout: order.append(f"converter {document_timeout}") or converter,
    )
    # Restored after the test: init_child sets them for the child's lifetime.
    monkeypatch.setattr(docling_runtime, "_converter", None)
    monkeypatch.setattr(docling_runtime, "_document_timeout", None)

    def ceiling(limit_mb, *, process, setting, min_headroom_mb):
        order.append(f"ceiling {limit_mb} {setting}")

    monkeypatch.setattr(docling_runtime, "apply_parse_memory_limit", ceiling)

    docling_runtime.init_child(30.0, 2048, 42)

    # The models load before the ceiling, so they are part of its baseline.
    assert order == ["tie 42", "converter 30.0", "models pdf", "ceiling 2048 DOCLING_PARSE_MEMORY_LIMIT_MB"]
    assert docling_runtime._converter is converter
    assert docling_runtime._document_timeout == 30.0


def _load_in_a_child(record: Path) -> None:
    docling_runtime.load_models(_Pipelines(record=record, seconds=0.5))


def test_children_starting_together_load_their_models_one_at_a_time(monkeypatch, tmp_path):
    """Two children downloading EasyOCR's models at once write the same file:
    one read it half-written on the L4 (BadZipFile)."""
    monkeypatch.setenv("EASYOCR_MODULE_PATH", str(tmp_path))
    record = tmp_path / "loads"
    context = multiprocessing.get_context("fork")
    children = [context.Process(target=_load_in_a_child, args=(record,)) for _ in range(3)]
    for child in children:
        child.start()
    for child in children:
        child.join(timeout=30)
    assert [child.exitcode for child in children] == [0, 0, 0]

    _assert_one_at_a_time(record, 3)


def _assert_one_at_a_time(record: Path, count: int) -> None:
    loads = sorted(tuple(map(float, line.split())) for line in record.read_text().splitlines())
    assert len(loads) == count
    for (_, first_end), (second_start, _) in itertools.pairwise(loads):
        assert second_start >= first_end


def _load_in_a_container(record: Path, own_tmp: Path) -> None:
    # Each container has a /tmp of its own; only the model volume is shared.
    tempfile.tempdir = str(own_tmp)
    docling_runtime.load_models(_Pipelines(record=record, seconds=0.5))


def test_containers_sharing_the_model_volume_load_their_models_one_at_a_time(monkeypatch, tmp_path):
    """EasyOCR's models are in the mounted volume (#1611): the containers mounting it take turns too."""
    volume = tmp_path / "model_weights" / "easyocr"
    monkeypatch.setenv("EASYOCR_MODULE_PATH", str(volume))
    _load_in_containers(tmp_path, 3)


def test_the_models_lock_sits_beside_easyocr_s_models(monkeypatch, tmp_path):
    volume = tmp_path / "model_weights" / "easyocr"
    monkeypatch.setenv("EASYOCR_MODULE_PATH", str(volume))

    lock = docling_runtime._models_lock()

    # Created on first use: on a fresh volume the directory doesn't exist yet.
    assert lock == volume / ".openrag-docling-models.lock"
    assert volume.is_dir()


def test_without_an_easyocr_directory_the_models_lock_is_in_the_temporary_directory(monkeypatch):
    monkeypatch.delenv("EASYOCR_MODULE_PATH", raising=False)

    assert docling_runtime._models_lock() == Path(tempfile.gettempdir()) / "openrag-docling-models.lock"


_AS_ROOT = pytest.mark.skipif(os.geteuid() == 0, reason="root opens a file whatever its mode")


@_AS_ROOT
def test_a_models_lock_this_user_cant_write_still_makes_them_take_turns(monkeypatch, tmp_path):
    """Another user created it, or the volume is read-only: ``flock`` needs no write access."""
    volume = tmp_path / "easyocr"
    volume.mkdir()
    lock = volume / ".openrag-docling-models.lock"
    lock.touch()
    lock.chmod(0o444)
    monkeypatch.setenv("EASYOCR_MODULE_PATH", str(volume))
    _load_in_containers(tmp_path, 3)


def _load_in_containers(tmp_path: Path, count: int) -> None:
    """*count* processes with a temporary directory each, as containers have, loading at once."""
    record = tmp_path / "loads"
    context = multiprocessing.get_context("fork")
    children = []
    for index in range(count):
        own_tmp = tmp_path / f"tmp-{index}"
        own_tmp.mkdir()
        children.append(context.Process(target=_load_in_a_container, args=(record, own_tmp)))
    for child in children:
        child.start()
    for child in children:
        child.join(timeout=30)
    assert [child.exitcode for child in children] == [0] * count
    _assert_one_at_a_time(record, count)


@_AS_ROOT
def test_a_models_directory_that_cant_be_created_leaves_the_lock_in_the_temporary_directory(monkeypatch, tmp_path):
    read_only = tmp_path / "model_weights"
    read_only.mkdir()
    own_tmp = tmp_path / "tmp"
    own_tmp.mkdir()
    monkeypatch.setenv("EASYOCR_MODULE_PATH", str(read_only / "easyocr"))
    monkeypatch.setattr(tempfile, "tempdir", str(own_tmp))
    order: list[str] = []
    read_only.chmod(0o555)
    try:
        docling_runtime.load_models(_Pipelines(order))
    finally:
        read_only.chmod(0o755)

    assert order == ["models pdf"]
    assert (own_tmp / "openrag-docling-models.lock").exists()


@_AS_ROOT
def test_a_models_directory_that_cant_hold_the_lock_leaves_it_in_the_temporary_directory(monkeypatch, tmp_path):
    volume = tmp_path / "easyocr"
    volume.mkdir()
    own_tmp = tmp_path / "tmp"
    own_tmp.mkdir()
    monkeypatch.setenv("EASYOCR_MODULE_PATH", str(volume))
    monkeypatch.setattr(tempfile, "tempdir", str(own_tmp))
    order: list[str] = []
    volume.chmod(0o555)
    try:
        docling_runtime.load_models(_Pipelines(order))
    finally:
        volume.chmod(0o755)

    assert order == ["models pdf"]
    assert (own_tmp / "openrag-docling-models.lock").exists()
    assert not (volume / ".openrag-docling-models.lock").exists()


def test_a_chunk_crosses_the_process_boundary_with_its_pictures():
    chunk = _chunk(1, 2)

    received = pickle.loads(pickle.dumps(chunk))

    assert received.pages == [0, 1]
    assert received.document.export_to_dict() == chunk.document.export_to_dict()
    assert received.document.pictures[0].image.pil_image.size == (2, 2)


# ── The loader ───────────────────────────────────────────────────────


class _Conversion:
    def __init__(self, chunks=None, error: Exception | None = None) -> None:
        self._chunks = chunks
        self._error = error

    async def convert(self, file_path: str):
        if self._error is not None:
            raise self._error
        return self._chunks


def _pdf() -> Document:
    return Document(id="d", filename="f.pdf", content_type=DocumentType.PDF, raw_bytes=b"%PDF")


async def test_the_loader_reads_every_chunk_in_page_order_with_unique_picture_refs():
    loader = DoclingLoader(_Conversion(chunks=[_chunk(1, 2), _chunk(3, 4)]), memory_limit_mb=0)

    processed = await loader.parse(_pdf())

    assert [block.page_number for block in processed.text_blocks] == [1, 2, 3, 4]
    assert all(f"text of page {n}" in block.text for n, block in enumerate(processed.text_blocks, start=1))
    refs = [image.metadata["markdown_ref"] for image in processed.images]
    assert refs == [f"![](docling_img_{n})" for n in range(4)]
    assert [image.page_number for image in processed.images] == [1, 2, 3, 4]
    # Each page prints its own picture, by the ref of its block.
    assert all(ref in block.text for ref, block in zip(refs, processed.text_blocks, strict=True))
    assert processed.page_count == 4


async def test_one_chunk_reads_as_the_ray_pool_result_did():
    whole = SimpleNamespace(document=_document(1, 2), pages=[None, None])
    one_chunk = await DoclingLoader(_Conversion(chunks=[_chunk(1, 2)]), memory_limit_mb=0).parse(_pdf())

    from_ray = await DoclingLoader(_Conversion(chunks=[whole]), memory_limit_mb=0).parse(_pdf())

    assert one_chunk.text_blocks == from_ray.text_blocks
    assert [image.metadata for image in one_chunk.images] == [image.metadata for image in from_ray.images]
    assert one_chunk.page_count == from_ray.page_count == 2


@pytest.mark.parametrize(("limit_mb", "named"), [(0, False), (2048, True)])
async def test_a_conversion_out_of_memory_names_the_docling_ceiling(monkeypatch, limit_mb, named):
    # The dispatcher's configuration, the one its conversion runs under, not the process-wide one.
    elsewhere = SimpleNamespace(loader=SimpleNamespace(docling_parse_memory_limit_mb=4096))
    monkeypatch.setattr(docling_workers, "load_config", lambda: elsewhere)
    dispatcher = ParserDispatcher(_config(docling_parse_memory_limit_mb=limit_mb), pdf_engines="local")
    loader = dispatcher._build_docling()._pool
    loader._conversion = _Conversion(error=MemoryError("Docling parse of (2p) ran out of memory"))

    with pytest.raises(MemoryError) as raised:
        await loader.parse(_pdf())

    assert str(raised.value).startswith("Docling ran out of memory parsing this PDF")
    assert ("DOCLING_PARSE_MEMORY_LIMIT_MB is 2048 MiB" in str(raised.value)) is named
    assert isinstance(raised.value.__cause__, MemoryError)


# ── The switch ───────────────────────────────────────────────────────


def _dispatcher(pdf_engines: str) -> ParserDispatcher:
    return ParserDispatcher(_config(), pdf_engines=pdf_engines)


def test_a_process_converting_locally_builds_docling_on_the_local_engine():
    loader = _dispatcher("local")._build_docling()._pool

    assert isinstance(loader, DoclingLoader)
    assert isinstance(loader._conversion, LocalPdfEngine)
    assert isinstance(loader._conversion._backend, DoclingBackend)


def test_build_parser_dispatcher_passes_the_engine_choice_on():
    from services.workers.parsers.parser_dispatcher import build_parser_dispatcher

    loader = build_parser_dispatcher(_config(), pdf_engines="local")._build_docling()._pool

    assert isinstance(loader._conversion._backend, DoclingBackend)


def test_the_ray_pools_stay_the_default():
    loader = ParserDispatcher(_config())._build_docling()._pool

    assert isinstance(loader._conversion, RayDoclingConversion)
