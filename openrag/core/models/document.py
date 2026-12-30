"""Document — the input to the indexing pipeline."""

from __future__ import annotations

import asyncio
import base64
import functools
import os
import tempfile
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from typing import Any

from core.utils.object_keys import storable_suffix
from pydantic import BaseModel, Field, PrivateAttr


class DocumentType(str, Enum):
    PDF = "pdf"
    TEXT = "text"
    CSV = "csv"
    XLS = "xls"
    XLSX = "xlsx"
    HTML = "html"
    MARKDOWN = "markdown"
    IMAGE = "image"
    AUDIO = "audio"
    VIDEO = "video"
    DOCX = "docx"
    PPTX = "pptx"
    ODT = "odt"
    ODP = "odp"
    DOC = "doc"
    EML = "eml"


#: The extensions OpenRag recognises, and the type each one is parsed as.
_EXTENSION_TYPES: dict[str, DocumentType] = {
    "pdf": DocumentType.PDF,
    "txt": DocumentType.TEXT,
    "csv": DocumentType.CSV,
    "xls": DocumentType.XLS,
    "xlsx": DocumentType.XLSX,
    # Macro-enabled OOXML workbooks use the same safe, read-only tabular
    # parser.  The parser never retains or executes VBA.
    "xlsm": DocumentType.XLSX,
    "md": DocumentType.MARKDOWN,
    "html": DocumentType.HTML,
    "htm": DocumentType.HTML,
    "png": DocumentType.IMAGE,
    "jpg": DocumentType.IMAGE,
    "jpeg": DocumentType.IMAGE,
    "svg": DocumentType.IMAGE,
    "gif": DocumentType.IMAGE,
    "webp": DocumentType.IMAGE,
    "bmp": DocumentType.IMAGE,
    "mp3": DocumentType.AUDIO,
    "wav": DocumentType.AUDIO,
    "flac": DocumentType.AUDIO,
    "ogg": DocumentType.AUDIO,
    "aac": DocumentType.AUDIO,
    "wma": DocumentType.AUDIO,
    "mp4": DocumentType.VIDEO,
    "flv": DocumentType.VIDEO,
    "docx": DocumentType.DOCX,
    "pptx": DocumentType.PPTX,
    "odt": DocumentType.ODT,
    "odp": DocumentType.ODP,
    "doc": DocumentType.DOC,
    "eml": DocumentType.EML,
}


class TextBlock(BaseModel):
    """A block of text extracted from a document."""

    text: str
    page_number: int | None = None
    block_type: str = "paragraph"
    metadata: dict[str, Any] = Field(default_factory=dict)


class ImageBlock(BaseModel):
    """An image extracted from a document.

    Parser→caption contract:
    - Parsers emit ``ImageBlock`` with ``caption=None``. A downstream
      caption stage fills it in via a VLM.
    - When the source text contains a placeholder for the image
      (``![alt](data:image/...)``, ``![](pptx-image-3)``, ``![](marker-key-7)``,
      …), the parser stores the exact placeholder string in
      ``metadata["markdown_ref"]``. The caption stage substitutes the
      wrapped caption back into the corresponding ``TextBlock`` via
      ``str.replace`` on that ref.
    - When there is no in-text placeholder (standalone image uploads,
      EML image attachments), ``metadata["markdown_ref"]`` is omitted;
      the caption stage produces a free-standing captioned ``TextBlock``
      instead.
    - An image left uncaptioned (captioning off, or failed on it) has its
      ref taken out of the text before chunking and extractText
      (``drop_uncaptioned_image_refs``), its ``metadata["alt"]`` kept. A
      remote image keeps its link.

    Bytes vs. URL:
    - Locally-extracted images set ``image_bytes`` (raw PNG / JPEG bytes)
      and leave ``source_url`` as ``None``.
    - Remote images parsed from a markdown ``![](http://…)`` ref leave
      ``image_bytes`` empty and set ``source_url`` to the URL. Nothing
      fetches it: the caption stage skips an image without bytes, so it
      stays uncaptioned and its ref stays in the text.
    - The :attr:`image_url` property is the unified VLM-friendly form:
      a ``data:`` URI built from the bytes when present, otherwise the
      ``source_url`` as-is.

    Deferred encoding:
    - A parser that holds a decoded PIL image may set ``pil_image`` and leave
      ``image_bytes`` empty. PNG-encoding a large figure costs up to a quarter
      of a second of CPU, and the caption stage is the only reader of the
      bytes, so it encodes ``pil_image`` into ``image_bytes`` only when it
      captions the document.

    Lifetime of ``image_bytes`` and ``pil_image`` during indexing:
    - ``IndexingPipeline`` clears both (``_release_image_bytes``) as soon as the
      caption decision resolves — whether captioning ran, was skipped or
      failed — because the payloads outlast the file itself and survived embed
      and store. A stage added after that point reads ``b""`` and ``None``, not
      the image. Everything else on this block survives: ``caption``,
      ``page_number``, ``mime_type``, ``source_url`` and ``metadata``.
    """

    image_bytes: bytes = Field(default=b"", exclude=True, repr=False)
    pil_image: Any = Field(default=None, exclude=True, repr=False)
    source_url: str | None = None
    page_number: int | None = None
    caption: str | None = None
    mime_type: str = "image/png"
    metadata: dict[str, Any] = Field(default_factory=dict)

    @property
    def image_url(self) -> str:
        """A VLM-friendly URL for this image.

        - Bytes present → ``data:{mime_type};base64,{...}`` URI.
        - Otherwise → ``source_url`` if set, else empty string.
        - On any encoding failure → falls back to ``source_url`` (or "").
        """
        if self.image_bytes:
            try:
                b64 = base64.b64encode(self.image_bytes).decode()
                return f"data:{self.mime_type};base64,{b64}"
            except Exception:
                pass
        return self.source_url or ""


@dataclass(frozen=True, slots=True)
class PooledFile:
    """A file handed to a parser pool (Marker, Docling, Whisper), which may run on another node.

    ``key`` is the upload's key in the store when ``path`` holds the upload's
    bytes: the pool reads the object on its own node
    (``services.workers.parsers.pooled_input.local_path``), into a file that
    ends with ``suffix`` when the parser needs another than the key's own (a
    ``legacy/…_scan.PDF`` parsed as ``.pdf``). Without a key, ``path`` is read
    where it is: a document derived from the upload (a converted ``.doc``, an
    attachment) has no object. ``os.fspath`` gives the path, for callers that
    only name the file.
    """

    path: str
    key: str | None = None
    suffix: str | None = None

    def __fspath__(self) -> str:
        return self.path

    def __str__(self) -> str:
        return self.key or self.path


class Document(BaseModel):
    """A document before or during indexing."""

    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    filename: str = ""
    content_type: DocumentType = DocumentType.TEXT
    text: str | None = None
    raw_bytes: bytes | None = Field(None, exclude=True)
    source_path: str | None = Field(None, exclude=True)
    # The upload's key in the store, when ``source_path`` is its local copy.
    object_key: str | None = Field(None, exclude=True)
    # The files ``as_temporary_file`` wrote the upload's bytes to, under the
    # suffix a parser needs, while they exist: still the object, for a pool.
    _upload_copies: set[str] = PrivateAttr(default_factory=set)
    partition: str = "default"
    tags: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    # A hint for parsers: whether anything will read this document's images.
    # The pipeline sets it to False when they won't be captioned, so a parser
    # that pays to extract images (Marker, #1533) can skip them; their refs then
    # never reach the text, where an uncaptioned ref is dropped anyway. A parser
    # may ignore it. True, today's behavior, unless a caller knows better.
    extract_images: bool = Field(True, exclude=True)

    @staticmethod
    def type_extension(filename: str, mimetype: str | None = None) -> str:
        """The extension that decides how a file is parsed, lowercased, without the dot.

        The filename's own extension when OpenRag recognises it. A *mimetype*
        listed in ``loader.mimetypes`` stands in, through the extension that
        config maps it to, only for an extension that is unknown or missing
        (``minutes.cozy-note`` or ``report`` sent as ``text/markdown``). It
        never overrides a recognised one: clients send generic mimetypes such
        as ``text/plain`` whatever the file is, and ``text/plain`` has no
        signature the content sniff could check, so ``report.pdf`` would be
        indexed as text.
        """
        ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
        if ext in _EXTENSION_TYPES or not mimetype:
            return ext
        mapped = _configured_mimetypes().get(mimetype, "")
        return mapped.lstrip(".").lower() if mapped else ext

    @staticmethod
    def type_suffix(filename: str, mimetype: str | None = None) -> str:
        """The suffix, dot included, a path holding this file needs to be read as its type.

        The path-based parsers (Marker, Docling, Whisper, MarkItDown, …)
        dispatch on the suffix, so it follows ``type_extension``: the
        filename's own suffix, case kept, when that is what decides, else the
        mimetype's (``.mp3`` for ``memo`` sent as ``audio/mpeg``). Empty when
        neither gives one.
        """
        ext = Document.type_extension(filename, mimetype)
        own = Path(filename).suffix
        if own.lstrip(".").lower() == ext:
            return own
        return f".{ext}" if ext else ""

    @staticmethod
    def detect_content_type(filename: str, mimetype: str | None = None) -> DocumentType:
        """Detect DocumentType from the extension ``type_extension`` resolves, else plain text."""
        return _EXTENSION_TYPES.get(Document.type_extension(filename, mimetype), DocumentType.TEXT)

    @classmethod
    def from_langchain(cls, doc: Any) -> Document:
        """Convert a LangChain Document to a domain Document."""
        metadata = dict(doc.metadata) if doc.metadata else {}
        return cls(
            filename=metadata.pop("source", ""),
            text=doc.page_content,
            partition=metadata.pop("partition", "default"),
            metadata=metadata,
        )

    def to_langchain(self) -> Any:
        """Convert back to a LangChain Document."""
        from langchain_core.documents.base import Document as LCDocument

        metadata = {
            **self.metadata,
            "source": self.filename,
            "partition": self.partition,
        }
        return LCDocument(page_content=self.text or "", metadata=metadata)

    def pooled_file(self, path: str | os.PathLike[str]) -> PooledFile:
        """``path``, as a parser pool on another node reads it.

        Carries :attr:`object_key` when ``path`` holds the upload's bytes: it
        is :attr:`source_path`, the upload's local copy, or the file
        :meth:`as_temporary_file` wrote them to under the suffix the parser
        needs, which goes along so the pool's own copy takes it too. Any other
        file, one converted from the upload among them, is not the object.
        """
        path = os.fspath(path)
        if self.object_key is None or self.source_path is None:
            return PooledFile(path)
        if path == self.source_path:
            return PooledFile(path, self.object_key)
        suffix = Path(path).suffix
        if path in self._upload_copies and storable_suffix(suffix) == suffix:
            return PooledFile(path, self.object_key, suffix)
        return PooledFile(path)

    @asynccontextmanager
    async def as_temporary_file(self, *, suffix: str | None = None) -> AsyncIterator[Path]:
        """Yield a filesystem path for this document's content.

        Parsers wrapping a sync library that requires a path on disk
        (Marker, Whisper, MarkItDown, python-pptx, Spire.Doc, …) use this
        helper instead of rolling their own ``NamedTemporaryFile`` dance.

        When :attr:`source_path` is set, that path is yielded **as-is** and
        nothing is written or deleted: the document already has a file. A pool
        on another node (``MarkerPool``/``DoclingPool``/``WhisperPool``) can't
        read that path, nor a ``NamedTemporaryFile`` written here: hand it
        :meth:`pooled_file`, which carries the upload's key when the path is
        its local copy.

        Otherwise ``raw_bytes`` is materialized to a temporary file, which *is*
        removed on context exit even if the body raises. That is the path for
        **derived** documents — the ``.docx`` that ``DocParser`` converts a
        legacy ``.doc`` into, EML attachments — which have no file of their own.

        ``suffix`` defaults to :meth:`type_suffix` of ``filename`` and the
        ``mimetype`` metadata, falling back to a content-type-appropriate
        default. A ``source_path`` is only yielded when its own extension
        matches, since the sync libraries below dispatch on it; a mismatch
        falls back to writing the bytes out under the requested suffix. The
        upload routes save under that same suffix, so an upload typed by its
        mimetype is not copied to a node-local file here.
        """
        if suffix is None:
            # The suffix of the type the name and mimetype resolve to, so
            # ``memo`` sent as ``audio/mpeg`` is written out as the .mp3 it is.
            # A document typed against its name takes its type's default.
            mimetype = self.metadata.get("mimetype")
            suffix = Document.type_suffix(self.filename, mimetype)
            if not suffix or Document.detect_content_type(self.filename, mimetype) is not self.content_type:
                suffix = _DEFAULT_TEMPFILE_SUFFIX.get(self.content_type, suffix)

        if self.source_path is not None and Path(self.source_path).suffix == suffix:
            # Never unlinked: this is the caller's file, not ours. The upload is
            # purged by ``indexer_pool`` after indexing settles, if configured.
            yield Path(self.source_path)
            return

        if self.raw_bytes is None:
            raise ValueError("Document.as_temporary_file requires raw_bytes or source_path")

        raw = self.raw_bytes

        def _write_temp() -> str:
            # Close before yielding so sync callers (Marker/Whisper/MarkItDown/
            # python-pptx/Spire.Doc) can reopen the path on Windows, where
            # NamedTemporaryFile(delete=True) holds an exclusive handle.
            tf = tempfile.NamedTemporaryFile(suffix=suffix, delete=False)
            try:
                tf.write(raw)
            finally:
                tf.close()
            return tf.name

        path = await asyncio.to_thread(_write_temp)
        if self.object_key is not None and self.source_path is not None:
            # The upload's own bytes, under another suffix: ``pooled_file``.
            self._upload_copies.add(path)
        try:
            yield Path(path)
        finally:
            self._upload_copies.discard(path)
            await asyncio.to_thread(_safe_unlink, path)


def _safe_unlink(path: str) -> None:
    """``os.unlink`` that swallows missing-file errors (sync callers may have already removed it)."""
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


@functools.cache
def _configured_mimetypes() -> dict[str, str]:
    """``loader.mimetypes`` as ``{mimetype: extension}``, read once per process."""
    from core.config import load_config

    return load_config().loader.mimetypes.to_dict()


_DEFAULT_TEMPFILE_SUFFIX: dict[DocumentType, str] = {
    DocumentType.PDF: ".pdf",
    DocumentType.DOCX: ".docx",
    DocumentType.PPTX: ".pptx",
    DocumentType.XLS: ".xls",
    DocumentType.XLSX: ".xlsx",
    DocumentType.ODT: ".odt",
    DocumentType.ODP: ".odp",
    DocumentType.DOC: ".doc",
    DocumentType.AUDIO: ".wav",
    DocumentType.VIDEO: ".mp4",
    DocumentType.EML: ".eml",
    DocumentType.IMAGE: ".png",
    DocumentType.HTML: ".html",
    DocumentType.MARKDOWN: ".md",
    DocumentType.TEXT: ".txt",
}


class ProcessedDocument(BaseModel):
    """Document after parsing/extraction — contains text blocks and images."""

    document_id: str = ""
    text_blocks: list[TextBlock] = Field(default_factory=list)
    images: list[ImageBlock] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)
    page_count: int = 0
    #: Enrichment stages the parser already degraded, with the reason, such as
    #: ``{"caption": "..."}`` for images it dropped uncaptioned. ``parse_stage``
    #: records them on the row like the stage's own degradation.
    degraded_stages: dict[str, str] = Field(default_factory=dict)
