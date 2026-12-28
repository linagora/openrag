"""Covers ``ParserFileSerializer`` — the extractText / ``/extract`` path.

This serializer is the *second* caller of ``_caption_document``. It was left
fanning out unbounded when the per-document cap landed on the indexer path,
which is why ``_caption_document`` now requires ``max_concurrency`` explicitly.
These tests pin the propagation so that regression cannot come back quietly.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from email.message import EmailMessage
from types import SimpleNamespace

import core.config
import pytest
import services.workers.parsers.parser_dispatcher as parser_dispatcher
from core.config import Settings
from core.models.document import Document, ImageBlock, ProcessedDocument, TextBlock
from core.utils.exceptions import PdfLoaderNeedsRayError
from services.workers.parsers.file_serializer import ParserFileSerializer
from services.workers.stages import caption as caption_module


@pytest.fixture(autouse=True)
def _noop_vlm_semaphore(monkeypatch):
    """Stub the cluster-wide VLM semaphore so captioning doesn't boot Ray."""

    @asynccontextmanager
    async def _noop():
        yield

    monkeypatch.setattr(caption_module, "get_vlm_semaphore", _noop)


@pytest.fixture(autouse=True)
def _run_test_file_reads_inline(monkeypatch):
    """Serializer tests check content, not the scheduling of local file reads."""

    async def _inline(function, /, *args, **kwargs):
        return function(*args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", _inline)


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


class FakeDispatcher:
    def __init__(self, processed: ProcessedDocument) -> None:
        self.processed = processed
        self.calls: list[Document] = []

    async def parse(self, document: Document) -> ProcessedDocument:
        self.calls.append(document)
        return self.processed


def _build_serializer(
    monkeypatch, vlm, *, vlm_semaphore: int | None, image_count: int = 20, image_captioning: bool = True
):
    processed = ProcessedDocument(
        document_id="doc-many-images",
        text_blocks=[TextBlock(text="body")],
        images=[ImageBlock(image_bytes=b"png") for _ in range(image_count)],
    )
    cfg = SimpleNamespace(
        loader=SimpleNamespace(image_captioning=image_captioning, indexing_backend="ray"),
        semaphore=SimpleNamespace(vlm_semaphore=vlm_semaphore),
    )
    monkeypatch.setattr(core.config, "load_config", lambda: cfg)
    monkeypatch.setattr(parser_dispatcher, "build_parser_dispatcher", lambda _cfg, **_kw: FakeDispatcher(processed))
    monkeypatch.setattr(parser_dispatcher, "build_caption_vlm", lambda _cfg: vlm)
    monkeypatch.setattr(parser_dispatcher, "load_caption_prompt", lambda _cfg: "DESCRIBE")
    return ParserFileSerializer(), cfg


@pytest.mark.asyncio
async def test_serialize_bounds_caption_fan_out_at_the_configured_vlm_budget(monkeypatch, tmp_path):
    # The serializer must pass config.semaphore.vlm_semaphore down to
    # _caption_document. Pass None (or drop the argument) and 20 callers queue
    # on the shared VLM gate at once instead of 3.
    path = tmp_path / "album.docx"
    path.write_bytes(b"x")
    vlm = PeakTrackingVLM()
    serializer, cfg = _build_serializer(monkeypatch, vlm, vlm_semaphore=3)

    text = await serializer.serialize(str(path), {"filename": "album.docx"})

    assert serializer._caption_concurrency == cfg.semaphore.vlm_semaphore
    assert vlm.calls == 20
    assert vlm.peak <= 3
    # Captions are materialized into the returned text, so a caption stage that
    # silently no-opped could not satisfy this.
    assert text.startswith("body")
    assert text.count("caption") == 20


@pytest.mark.asyncio
async def test_serialize_leaves_caption_fan_out_unbounded_without_a_budget(monkeypatch, tmp_path):
    # Guards the test above against passing because captioning went serial.
    path = tmp_path / "album.docx"
    path.write_bytes(b"x")
    vlm = PeakTrackingVLM()
    serializer, _ = _build_serializer(monkeypatch, vlm, vlm_semaphore=None)

    await serializer.serialize(str(path), {"filename": "album.docx"})

    assert vlm.calls == 20
    assert vlm.peak > 3


@pytest.mark.asyncio
async def test_serialize_carries_the_files_own_path_on_the_document(monkeypatch, tmp_path):
    """#911: the extract path builds its own Document, so it needs the same
    ``source_path`` the indexer sets — otherwise a pooled parser reached through
    ``/extract`` still materialises a node-local temp file."""
    path = tmp_path / "album.docx"
    path.write_bytes(b"x")
    serializer, _ = _build_serializer(monkeypatch, PeakTrackingVLM(), vlm_semaphore=3)

    await serializer.serialize(str(path), {"filename": "album.docx"})

    dispatcher = serializer._dispatcher
    assert len(dispatcher.calls) == 1, "guard: the dispatcher must have been handed a document"
    assert dispatcher.calls[0].source_path == str(path)


@pytest.mark.asyncio
async def test_serialize_hands_a_parser_pool_the_key_of_the_object_it_reads(monkeypatch, tmp_path):
    # extractText's local copy is on the API's node; a pool elsewhere reads the object.
    path = tmp_path / "album.pdf"
    path.write_bytes(b"x")
    serializer, _ = _build_serializer(monkeypatch, PeakTrackingVLM(), vlm_semaphore=3)

    await serializer.serialize(str(path), {"filename": "album.pdf"}, object_key="tmp/abc.pdf")

    (document,) = serializer._dispatcher.calls
    assert document.pooled_file(path).key == "tmp/abc.pdf"


@pytest.mark.asyncio
async def test_serialize_leaves_out_the_refs_of_images_it_did_not_caption(monkeypatch, tmp_path):
    """extractText returned ``![](docling_img_0)`` as if it were the document's text."""
    serializer, _ = _build_serializer(monkeypatch, None, vlm_semaphore=None)
    serializer._dispatcher = FakeDispatcher(
        ProcessedDocument(
            document_id="doc",
            text_blocks=[TextBlock(text="before ![](docling_img_0) after")],
            images=[ImageBlock(image_bytes=b"png", metadata={"markdown_ref": "![](docling_img_0)"})],
        )
    )
    path = tmp_path / "doc.pdf"
    path.write_bytes(b"%PDF")

    assert await serializer.serialize(str(path), {}) == "before  after"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("image_captioning", "with_vlm", "expected"),
    [(False, True, False), (True, False, False), (True, True, True)],
)
async def test_serialize_tells_the_parser_whether_images_are_wanted(
    monkeypatch, tmp_path, image_captioning, with_vlm, expected
):
    """#1533: the extract path, too, asks no parser for images it won't caption."""
    path = tmp_path / "report.pdf"
    path.write_bytes(b"x")
    serializer, _ = _build_serializer(
        monkeypatch,
        PeakTrackingVLM() if with_vlm else None,
        vlm_semaphore=3,
        image_captioning=image_captioning,
    )

    await serializer.serialize(str(path), {"filename": "report.pdf"})

    assert [document.extract_images for document in serializer._dispatcher.calls] == [expected]


def _pdf(text: str) -> bytes:
    import pymupdf

    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((72, 72), text)
        return pdf.tobytes()


def _email(*attachments: tuple[str, bytes]) -> bytes:
    message = EmailMessage()
    message["Subject"] = "minutes"
    message.set_content("see attached")
    for filename, content in attachments:
        message.add_attachment(content, maintype="application", subtype="octet-stream", filename=filename)
    return message.as_bytes()


def _real_serializer(monkeypatch, *, backend: str, pdf_loader: str) -> ParserFileSerializer:
    """The serializer on its real dispatcher, in a process where any use of Ray fails the test."""
    import ray

    def no_ray(*_args, **_kwargs):
        pytest.fail("extractText reached Ray")

    for name in ("init", "get_actor", "remote"):
        monkeypatch.setattr(ray, name, no_ray)
    settings = Settings.model_validate(
        {
            "loader": {
                "indexing_backend": backend,
                "file_loaders": {"pdf": pdf_loader},
                "image_captioning": False,
            }
        }
    )
    monkeypatch.setattr(core.config, "load_config", lambda: settings)
    return ParserFileSerializer()


@pytest.mark.asyncio
@pytest.mark.parametrize("loader", ["MarkerLoader", "DoclingLoader"])
@pytest.mark.parametrize("name", ["report.pdf", "minutes.eml", "forwarded.eml"])
async def test_without_ray_a_pdf_that_needs_its_pools_is_refused(monkeypatch, tmp_path, loader, name):
    """Alone, attached to an email, or in an email attached to another. The email
    parser skips an attachment it can't read: here every PDF would lose its text
    with a 200."""
    pdf = _pdf("budget")
    minutes = _email(("report.pdf", pdf))
    contents = {"report.pdf": pdf, "minutes.eml": minutes, "forwarded.eml": _email(("minutes.eml", minutes))}
    path = tmp_path / name
    path.write_bytes(contents[name])
    serializer = _real_serializer(monkeypatch, backend="queue", pdf_loader=loader)

    with pytest.raises(PdfLoaderNeedsRayError, match=loader):
        await serializer.serialize(str(path), {})


@pytest.mark.asyncio
async def test_without_ray_every_other_file_is_still_extracted(monkeypatch, tmp_path):
    serializer = _real_serializer(monkeypatch, backend="queue", pdf_loader="MarkerLoader")
    note = tmp_path / "note.txt"
    note.write_text("budget")
    mail = tmp_path / "mail.eml"
    mail.write_bytes(_email(("note.txt", b"budget")))

    assert await serializer.serialize(str(note), {}) == "budget"
    extracted = await serializer.serialize(str(mail), {})
    assert "see attached" in extracted and "budget" in extracted


@pytest.mark.asyncio
async def test_without_ray_a_pdf_read_by_pymupdf_is_extracted(monkeypatch, tmp_path):
    serializer = _real_serializer(monkeypatch, backend="queue", pdf_loader="PyMuPDFLoader")
    path = tmp_path / "report.pdf"
    path.write_bytes(_pdf("budget"))

    assert "budget" in await serializer.serialize(str(path), {})


@pytest.mark.parametrize(("backend", "engines"), [("ray", "ray"), ("queue", "none")])
def test_the_backend_decides_where_extract_text_converts(monkeypatch, backend, engines):
    serializer = _real_serializer(monkeypatch, backend=backend, pdf_loader="MarkerLoader")

    assert serializer._dispatcher._pdf_engines == engines
