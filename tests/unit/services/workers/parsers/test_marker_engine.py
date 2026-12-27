"""MarkerBackend: Marker's settings, chunks and results on the local PDF engine."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from loguru import logger
from services.workers.parsers import marker_runtime
from services.workers.parsers.marker_engine import MarkerBackend, local_marker_engine
from services.workers.parsers.marker_workers import MarkerLoader, RayMarkerConversion
from services.workers.parsers.parser_dispatcher import ParserDispatcher
from services.workers.parsers.pdf_engine import LocalPdfEngine


def _config(**loader) -> SimpleNamespace:
    settings = {
        "marker_max_processes": 3,
        "marker_chunk_size": 10,
        "marker_child_timeout": 27.0,
        "marker_timeout": 30,
        "marker_max_task_retry": 2,
        "marker_retry_base_delay": 0.5,
        "marker_parse_memory_limit_mb": 4096,
        "marker_max_tasks_per_child": 20,
        "marker_pdftext_workers": 1,
        "marker_max_page_megapixels": 16.0,
        "marker_max_image_mb_per_document": 512,
        "file_loaders": SimpleNamespace(pdf="MarkerLoader"),
    }
    settings.update(loader)
    return SimpleNamespace(loader=SimpleNamespace(**settings), verbose=SimpleNamespace(format="text"))


def test_the_engine_runs_on_the_marker_settings():
    settings = MarkerBackend(_config()).settings

    assert (settings.slots, settings.chunk_size, settings.child_timeout, settings.file_timeout) == (3, 10, 27.0, 30)
    assert (settings.max_retries, settings.retry_base_delay) == (2, 0.5)
    assert (settings.memory_limit_mb, settings.max_tasks_per_child) == (4096, 20)


def test_the_children_run_the_ray_pool_functions():
    assert MarkerBackend.child_init is marker_runtime.init_child
    assert MarkerBackend.child_convert is marker_runtime.convert_in_child


def test_a_chunk_converts_with_the_converter_settings_and_its_pages():
    backend = MarkerBackend(_config())

    whole, cap = backend.chunk_args(None)
    chunk, _ = backend.chunk_args([10, 11, 12])

    assert whole == {**marker_runtime.converter_config(_config()), "extract_images": True}
    assert chunk == {**whole, "page_range": [10, 11, 12]}
    assert "page_range" not in backend.chunk_args(None)[0], "a chunk's pages leaked into the shared settings"
    assert cap == 16.0, "the child gets MARKER_MAX_PAGE_MEGAPIXELS, as on the Ray pool"


@pytest.mark.parametrize("extract_images", [True, False])
def test_a_chunk_extracts_images_only_when_the_file_is_captioned(extract_images):
    """#1533: Marker crops, encodes and sends back no image nothing will caption."""
    config, _ = MarkerBackend(_config()).chunk_args([0], extract_images=extract_images)

    assert config["extract_images"] is extract_images


def test_chunks_join_into_markdown_and_images():
    # The children send back (markdown, {key: PNG bytes}), as the Ray pool's do.
    chunks = [("first", {"a": b"png-a"}), ("second", {"b": b"png-b"})]

    joiner = MarkerBackend(_config()).joiner("doc.pdf")

    assert joiner.join([joiner.admit(chunk) for chunk in chunks]) == (
        "first\n\nsecond",
        {"a": b"png-a", "b": b"png-b"},
        0,
    )


def test_chunks_join_under_the_image_budget_setting():
    # 1 MiB: the second chunk's images would go over it, so it keeps its markdown only, without their refs.
    joiner = MarkerBackend(_config(marker_max_image_mb_per_document=1)).joiner("doc.pdf")
    first = ("first", {"_page_0_Picture_0.png": b"x" * (1024 * 1024)})
    second = ("second ![](_page_1_Picture_0.png)", {"_page_1_Picture_0.png": b"y"})

    assert joiner.join([joiner.admit(first), joiner.admit(second)]) == ("first\n\nsecond ", first[1], 1)


def test_the_models_are_loaded_by_the_backend(monkeypatch):
    monkeypatch.setattr(marker_runtime, "load_models", lambda: {"layout": "model"})

    assert MarkerBackend(_config()).prepare() == {"layout": "model"}


@pytest.mark.parametrize(("pdftext_workers", "warned"), [(1, False), (4, True)])
def test_a_pdftext_worker_count_above_one_is_reported_as_ignored(pdftext_workers, warned):
    messages: list[str] = []
    sink = logger.add(lambda message: messages.append(message.record["message"]), level="WARNING")
    try:
        MarkerBackend(_config(marker_pdftext_workers=pdftext_workers)).log_start()
    finally:
        logger.remove(sink)

    assert any("MARKER_PDFTEXT_WORKERS=4 is ignored" in message for message in messages) is warned


def test_the_local_marker_engine_runs_the_marker_backend():
    engine = local_marker_engine(_config())

    assert isinstance(engine, LocalPdfEngine)
    assert isinstance(engine._backend, MarkerBackend)


# ── The switch ───────────────────────────────────────────────────────


def test_a_process_converting_locally_builds_marker_on_the_local_engine():
    loader = ParserDispatcher(_config(), pdf_engines="local")._build_marker()._pool

    assert isinstance(loader, MarkerLoader)
    assert isinstance(loader._conversion, LocalPdfEngine)
    assert isinstance(loader._conversion._backend, MarkerBackend)


def test_marker_stays_on_the_ray_pool_by_default():
    loader = ParserDispatcher(_config())._build_marker()._pool

    assert isinstance(loader._conversion, RayMarkerConversion)


def test_an_unknown_engine_is_refused():
    with pytest.raises(ValueError, match="Unknown pdf_engines"):
        ParserDispatcher(_config(), pdf_engines="threads")


async def test_the_loader_hands_the_engine_its_image_hint(monkeypatch):
    """The engine is the loader's MarkerConversion: extract_images reaches every chunk."""
    from core.models.document import Document, DocumentType

    engine = local_marker_engine(_config())
    seen = []

    async def convert(file_path, **options):
        seen.append(options)
        return "[PAGE_SEP]text{1}[PAGE_SEP]", {}, 0

    monkeypatch.setattr(engine, "convert", convert)
    loader = MarkerLoader(engine)

    await loader.parse(
        Document(filename="a.pdf", content_type=DocumentType.PDF, raw_bytes=b"%PDF-1.7", extract_images=False)
    )

    assert seen == [{"extract_images": False}]
