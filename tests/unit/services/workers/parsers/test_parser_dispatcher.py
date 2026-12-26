"""Unit tests for the content-type → parser dispatch."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from core.config.indexation_pipeline import IndexationPipelineConfig
from core.models.document import Document, DocumentType, ProcessedDocument, TextBlock
from core.utils.exceptions import PdfLoaderNeedsRayError
from services.workers.parsers.parser_dispatcher import (
    ParserDispatcher,
    build_caption_vlm,
    lane_for,
)


def _config(
    *,
    pdf="MarkerLoader",
    audio="LocalWhisperLoader",
    image_captioning=True,
    vlm_base_url="",
    vlm_enable_thinking=None,
    openai_loader_enable_thinking=None,
    whisper_lang_detector=False,
    indexing_backend="ray",
) -> SimpleNamespace:
    file_loaders = SimpleNamespace(
        pdf=pdf,
        mp3=audio,
        wav=audio,
        flac=audio,
        mp4=audio,
    )
    openai = SimpleNamespace(
        base_url="http://openai:8000/v1",
        model="dotsocr-model",
        api_key="k",
        timeout=60,
        concurrency_limit=20,
        enable_thinking=openai_loader_enable_thinking,
    )
    transcriber = SimpleNamespace(
        base_url="http://transcriber:8000/v1",
        api_key="k",
        model_name="asr-model",
        timeout=60,
        direct_upload_suffixes={".mp3", ".wav"},
        use_whisper_lang_detector=whisper_lang_detector,
        max_concurrent_chunks=1,
    )
    loader = SimpleNamespace(
        file_loaders=file_loaders,
        image_captioning=image_captioning,
        openai=openai,
        transcriber=transcriber,
        indexing_backend=indexing_backend,
        xlsx_batch_size=512,
        xlsx_limits={"max_batch_bytes": 1024},
        xlsx_charts="without_hidden_data",
    )
    vlm = SimpleNamespace(
        base_url=vlm_base_url,
        model="m",
        api_key="k",
        timeout=60,
        enable_thinking=vlm_enable_thinking,
    )
    return SimpleNamespace(loader=loader, vlm=vlm)


class _FakeParser:
    def __init__(self) -> None:
        self.seen: Document | None = None

    def supported_types(self) -> list[str]:
        return []

    async def parse(self, document: Document) -> ProcessedDocument:
        self.seen = document
        return ProcessedDocument(document_id=document.id, text_blocks=[TextBlock(text="ok")])


@pytest.mark.parametrize(
    ("filename", "content_type", "expected_backend"),
    [
        ("a.txt", DocumentType.TEXT, "text"),
        ("a.md", DocumentType.MARKDOWN, "markdown"),
        ("a.html", DocumentType.HTML, "html"),
        ("a.docx", DocumentType.DOCX, "docx"),
        ("a.doc", DocumentType.DOC, "doc"),
        ("a.pptx", DocumentType.PPTX, "pptx"),
        ("a.xlsx", DocumentType.XLSX, "xlsx"),
        ("a.xlsm", DocumentType.XLSX, "xlsx"),
        ("a.eml", DocumentType.EML, "eml"),
        ("a.png", DocumentType.IMAGE, "image"),
        ("a.svg", DocumentType.IMAGE, "image"),
        ("a.gif", DocumentType.IMAGE, "image"),
        ("a.webp", DocumentType.IMAGE, "image"),
        ("a.bmp", DocumentType.IMAGE, "image"),
        ("a.pdf", DocumentType.PDF, "marker"),
        ("a.mp3", DocumentType.AUDIO, "local_whisper"),
        ("a.mp4", DocumentType.VIDEO, "local_whisper"),
    ],
)
def test_resolve_backend(filename: str, content_type: DocumentType, expected_backend: str) -> None:
    disp = ParserDispatcher(_config())
    assert disp._resolve_backend(content_type, Document.type_extension(filename)) == expected_backend


def test_resolve_pdf_backend_variants() -> None:
    assert ParserDispatcher(_config(pdf="DoclingLoader"))._resolve_pdf_backend() == "docling"
    assert ParserDispatcher(_config(pdf="PyMuPDFLoader"))._resolve_pdf_backend() == "pymupdf"
    assert ParserDispatcher(_config(pdf="DotsOCRLoader"))._resolve_pdf_backend() == "pdf_client"


def test_resolve_audio_backend_openai() -> None:
    disp = ParserDispatcher(_config(audio="OpenAIAudioLoader"))
    assert disp._resolve_audio_backend("mp3") == "audio_client"


def test_xlsx_builder_passes_streaming_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    import services.workers.parsers.parser_dispatcher as dispatcher

    monkeypatch.setattr(dispatcher, "_create", lambda module, name, **kwargs: (module, name, kwargs))

    module, name, kwargs = ParserDispatcher(_config())._build("xlsx")

    assert module == "core.indexing.parsers.tabular.xlsx_parser"
    assert name == "xlsx"
    assert kwargs == {
        "batch_size": 512,
        "limits": {"max_batch_bytes": 1024},
        "charts": "without_hidden_data",
    }


def test_audio_client_receives_live_transcription_prompt_resolver(monkeypatch: pytest.MonkeyPatch) -> None:
    import services.workers.parsers.parser_dispatcher as dispatcher

    async def resolver() -> str | None:
        return "Keep speaker labels."

    monkeypatch.setattr(dispatcher, "_create", lambda _module, _name, **kwargs: kwargs["client"])

    client = ParserDispatcher(
        _config(audio="OpenAIAudioLoader"),
        transcription_prompt_resolver=resolver,
    )._build_audio_client()

    assert client._transcription_prompt_resolver is resolver


def test_audio_client_receives_live_stt_endpoint_resolver(monkeypatch: pytest.MonkeyPatch) -> None:
    import services.workers.parsers.parser_dispatcher as dispatcher
    from core.config.model_endpoints import ModelEndpointConfig

    endpoint = ModelEndpointConfig(endpoint="http://moss:8000/v1", model_name="moss-transcribe-diarize")

    def resolver() -> ModelEndpointConfig:
        return endpoint

    monkeypatch.setattr(dispatcher, "_create", lambda _module, _name, **kwargs: kwargs["client"])

    client = ParserDispatcher(
        _config(audio="OpenAIAudioLoader"),
        transcription_endpoint_resolver=resolver,
    )._build_audio_client()

    assert client._transcription_endpoint_resolver is resolver


@pytest.mark.parametrize(
    ("backend", "engines", "detects"),
    [("ray", "ray", True), ("queue", "ray", False), ("ray", "local", False)],
    ids=["ray api", "queue api", "queue worker with a ray environment"],
)
def test_the_whisper_language_detector_runs_only_on_ray(
    monkeypatch: pytest.MonkeyPatch, backend: str, engines: str, detects: bool
) -> None:
    """It is a Ray actor: without Ray the speech-to-text endpoint's language, or its own detection, applies."""
    import services.workers.parsers.parser_dispatcher as dispatcher

    monkeypatch.setattr(dispatcher, "_create", lambda _module, _name, **kwargs: kwargs["client"])

    client = ParserDispatcher(
        _config(audio="OpenAIAudioLoader", whisper_lang_detector=True, indexing_backend=backend),
        pdf_engines=engines,
    )._build_audio_client()

    assert (client._language_detector is not None) is detects


def test_unsupported_pdf_config_raises() -> None:
    with pytest.raises(ValueError, match="Unsupported PDF loader"):
        ParserDispatcher(_config(pdf="NopeLoader"))._resolve_pdf_backend()


@pytest.mark.asyncio
async def test_parse_dispatches_to_cached_backend() -> None:
    disp = ParserDispatcher(_config())
    fake = _FakeParser()
    disp._by_name["marker"] = fake  # pre-seed so no real backend is built

    document = Document(filename="report.pdf", content_type=DocumentType.PDF, raw_bytes=b"%PDF-1.4")
    result = await disp.parse(document)

    assert fake.seen is document
    assert result.text_blocks[0].text == "ok"


@pytest.mark.asyncio
async def test_for_pdf_strategy_overrides_pdf_backend_and_shares_cache() -> None:
    """A preset's ``parsing_strategy`` must override the global PDF backend for
    PDFs while non-PDF types still dispatch normally — reusing the dispatcher's
    cached backends (no duplicate pools)."""
    disp = ParserDispatcher(_config(pdf="MarkerLoader"))  # global default = marker
    marker, pymupdf, text = _FakeParser(), _FakeParser(), _FakeParser()
    disp._by_name.update({"marker": marker, "pymupdf": pymupdf, "text": text})

    pdf_parser = disp.for_pdf_strategy("pymupdf")

    pdf = Document(filename="a.pdf", content_type=DocumentType.PDF, raw_bytes=b"%PDF-1.4")
    await pdf_parser.parse(pdf)
    assert pymupdf.seen is pdf  # routed to the preset strategy, not the global marker
    assert marker.seen is None

    txt = Document(filename="a.txt", content_type=DocumentType.TEXT, raw_bytes=b"hi")
    await pdf_parser.parse(txt)
    assert text.seen is txt  # non-PDF content still dispatches by content type


def test_for_pdf_strategy_rejects_unknown_strategy() -> None:
    with pytest.raises(ValueError, match="Unsupported PDF parsing strategy"):
        ParserDispatcher(_config()).for_pdf_strategy("nope")


def test_pymupdf_backend_builds_in_markdown_mode_without_images() -> None:
    """The lightweight pymupdf backend builds in markdown mode — structured text
    for the markdown-aware chunker — but with embed_images=False so it never
    inlines base64 images into chunk text (which bloats chunks / breaks Milvus
    inserts). Images are marker/docling's job."""
    parser = ParserDispatcher(_config(pdf="PyMuPDFLoader"))._get("pymupdf")
    assert getattr(parser, "_mode", None) == "markdown"

    # The "without images" contract: build a PDF that actually contains an image
    # and confirm the markdown extractor produces NO ImageBlocks and inlines no
    # base64 data URIs. Catches a regression that re-enables embed_images.
    import io

    import pymupdf
    from core.indexing.parsers.pdf.pymupdf import _extract_markdown
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (8, 8), "red").save(buf, format="PNG")
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 72), "Hello world.")
    page.insert_image(pymupdf.Rect(0, 0, 8, 8), stream=buf.getvalue())
    raw = doc.tobytes()
    doc.close()

    pages, images = _extract_markdown(raw, "doc.pdf")
    assert images == []  # pymupdf must not extract/inline images
    assert not any("data:image" in p for p in pages)


def test_build_caption_vlm_requires_endpoint() -> None:
    # No VLM endpoint configured -> unavailable, regardless of the captioning flag.
    assert build_caption_vlm(_config(image_captioning=True, vlm_base_url="")) is None
    assert build_caption_vlm(_config(image_captioning=False, vlm_base_url="")) is None


def test_build_caption_vlm_available_when_endpoint_set_even_if_globally_off() -> None:
    # Availability is decoupled from the captioning policy: an endpoint is enough
    # to build the VLM. Standalone-image captioning relies on this (the policy
    # gate lives in the pipeline, not here).
    assert build_caption_vlm(_config(image_captioning=False, vlm_base_url="http://vlm:8000/v1")) is not None


def test_build_caption_vlm_preserves_enable_thinking() -> None:
    vlm = build_caption_vlm(
        _config(
            image_captioning=False,
            vlm_base_url="http://vlm:8000/v1",
            vlm_enable_thinking=False,
        )
    )

    assert vlm._enable_thinking is False


def test_build_pdf_client_preserves_openai_loader_enable_thinking(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakePdfClient:
        def __init__(self, vlm, concurrency_limit):
            self.vlm = vlm
            self.concurrency_limit = concurrency_limit

    import services.inference.parsers.dotsocr as dotsocr
    import services.workers.parsers.parser_dispatcher as dispatcher

    monkeypatch.setattr(dotsocr, "DotsOCRPdfClient", FakePdfClient)
    monkeypatch.setattr(dispatcher, "_create", lambda _module, _name, **kwargs: kwargs["client"])

    parser = ParserDispatcher(_config(pdf="DotsOCRLoader", openai_loader_enable_thinking=False))._build_pdf_client()

    assert parser.vlm._enable_thinking is False


def test_build_eml_wires_nested_email_parser_with_depth_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    disp = ParserDispatcher(_config())
    fallback_parser = _FakeParser()
    monkeypatch.setattr(disp, "_get", lambda name: fallback_parser)

    parser = disp._build_eml()

    assert parser._attachment_parsers["txt"] is fallback_parser
    assert "eml" in parser._attachment_parsers
    nested_1 = parser._attachment_parsers["eml"]
    nested_2 = nested_1._attachment_parsers["eml"]
    nested_3 = nested_2._attachment_parsers["eml"]
    assert "eml" not in nested_3._attachment_parsers


# ---------------------------------------------------------------------------
# The progress watchdog stamp (openrag_ingest_last_parse_completion_timestamp_seconds)
# ---------------------------------------------------------------------------


class _StubParser:
    """Minimal backend: returns a document, or raises."""

    def __init__(self, error: Exception | None = None) -> None:
        self.error = error

    async def parse(self, document: Document) -> ProcessedDocument:
        if self.error is not None:
            raise self.error
        return ProcessedDocument(document_id=document.id, text_blocks=[TextBlock(text="x")])

    def supported_types(self) -> list[str]:
        return [doc_type.value for doc_type in DocumentType]


def _text_document() -> Document:
    return Document(filename="note.txt", raw_bytes=b"x", content_type=DocumentType.TEXT)


@pytest.mark.asyncio
async def test_successful_parse_stamps_the_watchdog(monkeypatch: pytest.MonkeyPatch) -> None:
    """``_parse_with`` is the single point where a parse has both a backend and a
    completion. Drop the stamp and ``openrag_ingest_last_parse_completion_timestamp_seconds``
    is never written; the gauge is then absent, and ``OpenRagIngestStalled`` — which
    reads ``time() - max(<gauge>)`` — silently cannot fire. An alert that cannot fire
    is indistinguishable from a healthy system, so the call site is pinned here and
    not only the recorder it calls.
    """
    import services.workers.parsers.parser_dispatcher as module

    stamped: list[str] = []
    monkeypatch.setattr(module, "record_parse_completion", lambda pool: stamped.append(pool))

    disp = ParserDispatcher(_config())
    monkeypatch.setattr(disp, "_get", lambda _name: _StubParser())

    await disp.parse(_text_document())

    assert stamped == ["text"]


@pytest.mark.asyncio
async def test_failed_parse_stamps_only_the_first_use_seed(monkeypatch: pytest.MonkeyPatch) -> None:
    """A failed parse must not stamp a completion — a pool whose workers are
    wedged must stop updating it, which is what lets the watchdog's
    ``time() - <stamp>`` climb. The one stamp it leaves is the first-use seed.
    Also guards the success test above against passing for the wrong reason: a
    completion stamp placed before the parse would satisfy it too.
    """
    import core.observability.ray_metrics as rm
    import services.workers.parsers.parser_dispatcher as module

    stamped: list[str] = []
    seeded: list[str] = []
    monkeypatch.setattr(module, "record_parse_completion", lambda pool: stamped.append(pool))
    monkeypatch.setattr(rm, "_WATCHDOG_SEEDED", set())
    monkeypatch.setattr(rm, "record_parse_completion", lambda pool, **_: seeded.append(pool) or True)

    disp = ParserDispatcher(_config())
    monkeypatch.setattr(disp, "_get", lambda _name: _StubParser(error=RuntimeError("backend wedged")))

    with pytest.raises(RuntimeError, match="backend wedged"):
        await disp.parse(_text_document())

    assert stamped == []
    assert seeded == ["text"]


@pytest.mark.asyncio
async def test_a_preset_pdf_strategy_stamps_the_pool_that_parsed(monkeypatch: pytest.MonkeyPatch) -> None:
    """``_PdfStrategyParser`` picks the backend itself, bypassing ``parse``. A
    PDF indexed under a preset's ``parsing_strategy`` must still stamp its
    pool, or the watchdog goes blind for the GPU parsers it exists for."""
    import services.workers.parsers.parser_dispatcher as module

    stamped: list[str] = []
    monkeypatch.setattr(module, "record_parse_completion", lambda pool: stamped.append(pool))

    disp = ParserDispatcher(_config(pdf="MarkerLoader"))
    disp._by_name.update({"marker": _FakeParser(), "pymupdf": _FakeParser()})
    pdf = Document(filename="a.pdf", content_type=DocumentType.PDF, raw_bytes=b"%PDF-1.4")

    await disp.for_pdf_strategy("pymupdf").parse(pdf)
    await disp.parse(pdf)

    assert stamped == ["pymupdf", "marker"]


@pytest.mark.asyncio
async def test_a_pool_that_never_completes_still_seeds_the_watchdog_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stamped on success only, a pool that fails from its first parse never
    produced the series, and ``time() - max(<stamp>)`` had nothing to age: the
    stall that starts at boot was invisible. Its first use is seeded, once per
    backend per process."""
    import core.observability.ray_metrics as rm

    stamped: list[str] = []
    monkeypatch.setattr(rm, "_WATCHDOG_SEEDED", set())
    monkeypatch.setattr(rm, "record_parse_completion", lambda pool, **_: stamped.append(pool) or True)

    disp = ParserDispatcher(_config())
    monkeypatch.setattr(disp, "_get", lambda _name: _StubParser(error=RuntimeError("backend wedged")))

    for _ in range(3):
        with pytest.raises(RuntimeError, match="backend wedged"):
            await disp.parse(_text_document())

    assert stamped == ["text"]


def test_building_the_dispatcher_leaves_pymupdf_on_its_thread():
    """The API replicas build this dispatcher for the direct-extract path. Only
    the indexer worker gives PyMuPDF its process pool (``configure_pymupdf_pool``),
    so building a dispatcher — and the PyMuPDF parser in it — must not."""
    from core.indexing.parsers.pdf import pymupdf as pymupdf_mod
    from services.workers.parsers.parser_dispatcher import build_parser_dispatcher

    # A config that asks for a pool, so pushing it from here would show.
    config = _config()
    config.loader.pymupdf_pool_size = 2
    config.loader.pymupdf_parse_memory_limit_mb = 512
    config.loader.pymupdf_max_tasks_per_child = 7
    pymupdf_mod.configure_pool(pymupdf_mod.PyMuPDFPoolSettings())
    disp = build_parser_dispatcher(config)
    disp._get("pymupdf")

    assert pymupdf_mod._POOL_SETTINGS == pymupdf_mod.PyMuPDFPoolSettings()
    assert pymupdf_mod._get_pool().uses_processes is False


def test_configure_pymupdf_pool_pushes_the_loader_settings():
    from core.indexing.parsers.pdf import pymupdf as pymupdf_mod
    from services.workers.parsers.parser_dispatcher import configure_pymupdf_pool

    loader = SimpleNamespace(pymupdf_pool_size=3, pymupdf_parse_memory_limit_mb=512, pymupdf_max_tasks_per_child=7)
    try:
        configure_pymupdf_pool(SimpleNamespace(loader=loader))
        assert pymupdf_mod._POOL_SETTINGS == pymupdf_mod.PyMuPDFPoolSettings(
            max_workers=3, memory_limit_mb=512, max_tasks_per_child=7
        )
    finally:
        pymupdf_mod.configure_pool(pymupdf_mod.PyMuPDFPoolSettings())


@pytest.mark.parametrize(
    ("filename", "mimetype", "pdf_loader", "strategy", "expected", "audio_loader"),
    [
        ("report.pdf", None, "MarkerLoader", None, "gpu-marker", "LocalWhisperLoader"),
        ("report.pdf", None, "DoclingLoader", None, "gpu-docling", "LocalWhisperLoader"),
        ("report.pdf", None, "PyMuPDFLoader", "docling", "gpu-docling", "LocalWhisperLoader"),
        ("report.pdf", None, "MarkerLoader", "pymupdf", "cpu", "LocalWhisperLoader"),
        ("report.pdf", None, "DotsOCRLoader", None, "cpu", "LocalWhisperLoader"),
        ("report", "application/pdf", "OpenAILoader", "marker", "gpu-marker", "LocalWhisperLoader"),
        ("mail.eml", None, "DoclingLoader", "pymupdf", "gpu-docling", "LocalWhisperLoader"),
        ("mail.eml", None, "PyMuPDFLoader", "marker", "cpu", "LocalWhisperLoader"),
        ("recording.mp3", None, "MarkerLoader", None, "cpu", "OtherAudioLoader"),
        ("recording.mp3", None, "MarkerLoader", None, "cpu", "LocalWhisperLoader"),
        ("recording.mp3", None, "MarkerLoader", None, "cpu", "OpenAIAudioLoader"),
    ],
)
def test_lane_for_matches_parser_routing(filename, mimetype, pdf_loader, strategy, expected, audio_loader):
    preset = IndexationPipelineConfig(parsing_strategy=strategy)
    from core.models.catalog import QUEUE_LANES

    lane = lane_for(filename, mimetype, preset, _config(pdf=pdf_loader, audio=audio_loader))
    assert lane == expected
    assert lane in QUEUE_LANES


@pytest.mark.parametrize(("pdf_engines", "fails"), [("local", True), ("ray", False)])
def test_only_the_queue_worker_fails_an_email_whose_attachment_met_an_outage(pdf_engines, fails) -> None:
    """The queue retries such an email; on Ray nothing would, so it keeps completing without the attachment."""
    dispatcher = ParserDispatcher(_config(pdf="PyMuPDFLoader", audio="OpenAIAudioLoader"), pdf_engines=pdf_engines)
    dispatcher._get = lambda name: SimpleNamespace(name=name)

    email_parser = dispatcher._build_eml()
    nested = email_parser._attachment_parsers["eml"]

    assert (email_parser._outage_fails_the_email, nested._outage_fails_the_email) == (fails, fails)


@pytest.mark.asyncio
@pytest.mark.parametrize("loader", ["MarkerLoader", "DoclingLoader"])
async def test_a_process_with_no_engine_refuses_the_pdfs_that_need_one(monkeypatch, loader) -> None:
    """Nothing converts, and the refused loader doesn't start the parse watchdog's series:
    it would never move again."""
    import core.observability.ray_metrics as rm

    stamped: list[str] = []
    monkeypatch.setattr(rm, "_WATCHDOG_SEEDED", set())
    monkeypatch.setattr(rm, "record_parse_completion", lambda pool, **_: stamped.append(pool) or True)
    disp = ParserDispatcher(_config(pdf=loader), pdf_engines="none")

    with pytest.raises(PdfLoaderNeedsRayError, match=loader) as refused:
        await disp.parse(Document(filename="a.pdf", content_type=DocumentType.PDF, raw_bytes=b"%PDF-1.4"))

    assert (refused.value.status_code, refused.value.code) == (409, "PDF_LOADER_NEEDS_RAY")
    assert stamped == []


@pytest.mark.asyncio
async def test_a_process_with_no_engine_still_parses_the_rest() -> None:
    disp = ParserDispatcher(_config(pdf="MarkerLoader"), pdf_engines="none")

    processed = await disp.parse(_text_document())

    assert [block.text for block in processed.text_blocks] == ["x"]
