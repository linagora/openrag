"""Content-type → parser dispatch over the ``core/indexing/parsers`` stack.

``ParserDispatcher`` is the single ``DocumentParser`` the indexing pipeline
and the extract path use. It routes each ``Document`` to the right concrete
parser by ``Document.content_type`` (``DocumentType``), resolving the PDF and
audio backends from the existing ``config.loader.file_loaders`` map so behavior
matches the GPU pools ``bootstrap.py`` provisions.

This replaces the transitional ``DocSerializerBridgeParser`` (which delegated
to the legacy ``BaseLoader`` registry). Backends are built lazily on first use
and cached, so importing this module is cheap and a deploy never needs a
pool/library for a backend it doesn't exercise.
"""

from __future__ import annotations

import asyncio
import importlib
from collections.abc import Awaitable, Callable, Iterable
from typing import TYPE_CHECKING, Any, Literal, get_args

from core.config.indexing_backend import uses_ray
from core.config.model_endpoints import ModelEndpointConfig
from core.indexing.parsers.document_parser import DocumentParser
from core.indexing.parsers.progress import report_parser_substage
from core.models.document import Document, DocumentType, ProcessedDocument
from core.observability.inference_metrics import DEFAULT_PROVIDER, set_provider_name
from core.observability.ray_metrics import record_parse_completion, seed_parse_watchdog
from core.utils.exceptions import ConfigError, PdfLoaderNeedsRayError
from core.utils.logging import get_logger
from services.workers.parsers.routing import _BACKEND_LANES, _PDF_BACKENDS, _configured_pdf_backend
from services.workers.parsers.routing import lane_for as lane_for

if TYPE_CHECKING:
    from services.workers.parsers.pdf_engine import LocalPdfEngine

logger = get_logger()

TranscriptionPromptResolver = Callable[[], Awaitable[str | None]]
TranscriptionEndpointResolver = Callable[[], ModelEndpointConfig | None | Awaitable[ModelEndpointConfig | None]]
PdfEngines = Literal["ray", "local", "none"]
_PDF_ENGINES: frozenset[str] = frozenset(get_args(PdfEngines))
#: The backends that convert on a :class:`LocalPdfEngine` with ``pdf_engines="local"``.
LOCAL_ENGINE_BACKENDS: frozenset[str] = frozenset({"marker", "docling"})

# The PDF backends that need an engine (``PdfEngines``), with the loader that selects each.
_ENGINE_BACKENDS: dict[str, str] = {"marker": "MarkerLoader", "docling": "DoclingLoader"}

_AUDIO_BACKENDS: dict[str, str] = {
    "LocalWhisperLoader": "local_whisper",
    "OpenAIAudioLoader": "audio_client",
}

# Backend names a preset ``parsing_strategy`` may select for PDFs (the values of
# _PDF_BACKENDS). Used to validate a strategy before routing a PDF to it.
_PDF_BACKEND_NAMES: frozenset[str] = frozenset(_PDF_BACKENDS.values())

# Attachment ext (lowercased, no dot) → DocumentType, used to wire the EML
# parser's per-attachment sub-parsers.
_MAX_EML_ATTACHMENT_DEPTH = 3
_EML_ATTACHMENT_TYPES: dict[str, DocumentType] = {
    "txt": DocumentType.TEXT,
    "md": DocumentType.MARKDOWN,
    "html": DocumentType.HTML,
    "htm": DocumentType.HTML,
    "eml": DocumentType.EML,
    "docx": DocumentType.DOCX,
    "xls": DocumentType.XLS,
    "xlsx": DocumentType.XLSX,
    "xlsm": DocumentType.XLSX,
    "doc": DocumentType.DOC,
    "pptx": DocumentType.PPTX,
    "odt": DocumentType.ODT,
    "odp": DocumentType.ODP,
    "pdf": DocumentType.PDF,
    "png": DocumentType.IMAGE,
    "jpg": DocumentType.IMAGE,
    "jpeg": DocumentType.IMAGE,
    "gif": DocumentType.IMAGE,
    "webp": DocumentType.IMAGE,
    "bmp": DocumentType.IMAGE,
    "svg": DocumentType.IMAGE,
}


def _create(module_path: str, name: str, **kwargs: Any) -> DocumentParser:
    """Import a parser module (triggering registration) then build it by name."""
    importlib.import_module(module_path)
    from core.indexing.parsers.registry import parser_registry

    return parser_registry.create(name, **kwargs)


class ParserDispatcher(DocumentParser):
    """Route a document to the configured concrete parser by content type."""

    def __init__(
        self,
        config: Any,
        *,
        transcription_prompt_resolver: TranscriptionPromptResolver | None = None,
        transcription_endpoint_resolver: TranscriptionEndpointResolver | None = None,
        pdf_engines: PdfEngines = "ray",
    ) -> None:
        if pdf_engines not in _PDF_ENGINES:
            raise ValueError(f"Unknown pdf_engines {pdf_engines!r}; expected one of {sorted(_PDF_ENGINES)}")
        self._config = config
        self._transcription_prompt_resolver = transcription_prompt_resolver
        self._transcription_endpoint_resolver = transcription_endpoint_resolver
        self._by_name: dict[str, DocumentParser] = {}
        self._pdf_engines = pdf_engines
        # The local engines built so far, by backend: what start_engines,
        # engine_slots and close_engines reach. One per backend, as the
        # parsers are cached.
        self._local_engines: dict[str, LocalPdfEngine] = {}
        # The backends this process may build a local engine for, once a
        # worker says which lanes it serves; None: any (allow_local_engines).
        self._allowed_local_engines: frozenset[str] | None = None

    def supported_types(self) -> list[str]:
        return [doc_type.value for doc_type in DocumentType]

    def allow_local_engines(self, backends: Iterable[str]) -> None:
        """Build a local engine for *backends* only: a file that needs another fails instead of loading it.

        A queue worker serves some lanes; a GPU parser runs only on its own
        lane, so a CPU-lane worker that meets a Marker or Docling file anyway
        fails that file with the mismatch named, and never loads the models.
        """
        names = frozenset(backends)
        _check_local_engine_backends(names)
        self._allowed_local_engines = names

    async def start_engines(self, backends: Iterable[str]) -> None:
        """Build the parsers of *backends* and start their local engines, one after the other.

        Marker and Docling load their models here, before a worker claims a
        job, instead of on the first PDF. With ``pdf_engines="ray"`` nothing
        starts: the Ray pools load their own models.
        """
        names = list(dict.fromkeys(backends))
        _check_local_engine_backends(names)
        if self._pdf_engines != "local":
            return
        for name in names:
            self._get(name)
            await self._local_engines[name].start()

    def engine_slots(self, backend: str) -> int | None:
        """How many chunks *backend*'s local engine converts at once; ``None`` with ``pdf_engines="ray"``."""
        _check_local_engine_backends([backend])
        if self._pdf_engines != "local":
            return None
        self._get(backend)
        return self._local_engines[backend].slots

    async def close_engines(self, grace: float) -> None:
        """Close every local engine built so far, at the same time.

        Each waits up to *grace* seconds for its running chunks, then kills its
        children. A close that fails is logged: the rest of a shutdown goes on.
        """
        engines = list(self._local_engines.items())
        results = await asyncio.gather(*(engine.close(grace) for _, engine in engines), return_exceptions=True)
        for (name, _), result in zip(engines, results, strict=True):
            if isinstance(result, Exception):
                logger.opt(exception=result).error(f"Closing the {name} engine failed")
            elif isinstance(result, BaseException):
                raise result

    async def parse(self, document: Document) -> ProcessedDocument:
        ext = Document.type_extension(document.filename, document.metadata.get("mimetype"))
        backend = self._resolve_backend(document.content_type, ext)
        return await self._parse_with(backend, document)

    async def _parse_with(self, backend: str, document: Document) -> ProcessedDocument:
        """Run *document* through *backend*, stamping the progress watchdog.

        The single point where a parse is known to have both a backend and a
        completion, so every route to a parser goes through here — including
        ``_PdfStrategyParser``, which selects the backend itself.

        Stamped on success only: a pool whose workers are wedged stops updating
        it, which is what lets the watchdog alert's ``time() - <stamp>`` climb.
        A pool that fails promptly is a different condition, covered by
        ``openrag_ingest_documents_total{status="failed"}``. The backend's first
        use in this process is seeded once beforehand, so a pool that never
        completes a parse still has a stamp to age from.
        """
        if not self._has_no_engine(backend):
            seed_parse_watchdog(backend)
        labels = {
            "pymupdf": "Reading PDF with PyMuPDF",
            "pdf_client": "Parsing PDF with the configured service",
            "local_whisper": "Transcribing audio locally",
            "audio_client": "Transcribing audio with the configured service",
        }
        report_parser_substage("parse.backend", labels.get(backend, f"Parsing with {backend}"))
        processed = await self._get(backend).parse(document)
        record_parse_completion(backend)
        return processed

    def for_pdf_strategy(self, strategy: str) -> DocumentParser:
        """Return a parser that forces ``strategy`` (a PDF backend name such as
        ``"pymupdf"`` or ``"docling"``) for PDF documents while dispatching every
        other content type exactly as this dispatcher does.

        Backends come from this dispatcher's shared cache, so honoring a
        per-preset ``parsing_strategy`` never spins up a duplicate marker/docling
        pool.
        """
        if strategy not in _PDF_BACKEND_NAMES:
            raise ValueError(
                f"Unsupported PDF parsing strategy {strategy!r}; expected one of {sorted(_PDF_BACKEND_NAMES)}"
            )
        return _PdfStrategyParser(self, strategy)

    def resolve(self, document: Document) -> DocumentParser:
        """Return the concrete parser (does not require parsing the document)."""
        ext = Document.type_extension(document.filename, document.metadata.get("mimetype"))
        backend = self._resolve_backend(document.content_type, ext)
        return self._get(backend)

    # ----- backend resolution -----

    def _resolve_backend(self, content_type: DocumentType, ext: str) -> str:
        if content_type is DocumentType.PDF:
            return self._resolve_pdf_backend()
        if content_type in (DocumentType.AUDIO, DocumentType.VIDEO):
            return self._resolve_audio_backend(ext)
        # Every other type maps 1:1 to a registered parser whose name is the
        # type value (TEXT->"text", DOCX->"docx", EML->"eml", ...).
        return content_type.value

    def _resolve_pdf_backend(self) -> str:
        return _configured_pdf_backend(self._config)

    def _resolve_audio_backend(self, ext: str) -> str:
        configured = _configured_audio_loader(self._config, ext)
        backend = _AUDIO_BACKENDS.get(configured)
        if backend is None:
            raise ValueError(
                f"Unsupported audio loader configuration {configured!r}; expected one of {sorted(_AUDIO_BACKENDS)}"
            )
        return backend

    # ----- lazy backend construction -----

    def _get(self, name: str) -> DocumentParser:
        parser = self._by_name.get(name)
        if parser is None:
            parser = self._build(name)
            self._by_name[name] = parser
        return parser

    def _has_no_engine(self, name: str) -> bool:
        return self._pdf_engines == "none" and name in _ENGINE_BACKENDS

    def _build(self, name: str) -> DocumentParser:
        if self._has_no_engine(name):
            return _NoEngineParser(_ENGINE_BACKENDS[name])
        logger.debug(f"Building parser backend: {name}")
        builder = _BUILDERS.get(name)
        if builder is not None:
            return builder(self)
        # Convention for simple, dependency-free parsers: registry name ``X``
        # lives in ``core.indexing.parsers.X_parser`` and registers as ``X``.
        return _create(f"core.indexing.parsers.{name}_parser", name)

    # ----- backend builders (lazy heavy imports live inside these) -----

    def _build_eml(self, attachment_depth: int = 0) -> DocumentParser:
        attachment_parsers: dict[str, DocumentParser] = {}
        for ext, dtype in _EML_ATTACHMENT_TYPES.items():
            try:
                if dtype is DocumentType.EML:
                    if attachment_depth >= _MAX_EML_ATTACHMENT_DEPTH:
                        continue
                    attachment_parsers[ext] = self._build_eml(attachment_depth + 1)
                    continue
                attachment_parsers[ext] = self._get(self._resolve_backend(dtype, ext))
            except Exception as exc:  # a missing backend must not break .eml parsing
                logger.warning(f"EML attachment parser for '.{ext}' unavailable: {exc}")
        # Only the queue worker (``pdf_engines="local"``) retries an email whose
        # attachment met an outage: on Ray it would be lost, so it completes
        # without that attachment, as before.
        return _create(
            "core.indexing.parsers.eml_parser",
            "eml",
            attachment_parsers=attachment_parsers,
            outage_fails_the_email=self._pdf_engines == "local",
        )

    def _build_marker(self) -> DocumentParser:
        from services.workers.parsers.marker_workers import MarkerLoader, RayMarkerConversion

        if self._pdf_engines == "local":
            from services.workers.parsers.marker_engine import local_marker_engine

            self._check_local_engine_allowed("marker")
            conversion = local_marker_engine(self._config)
            self._local_engines["marker"] = conversion
        else:
            conversion = RayMarkerConversion()
        return _create("core.indexing.parsers.pdf.marker", "marker", pool=MarkerLoader(conversion))

    def _build_docling(self) -> DocumentParser:
        from services.workers.parsers.docling_workers import DoclingLoader, RayDoclingConversion

        if self._pdf_engines == "local":
            from services.workers.parsers.docling_engine import local_docling_engine

            self._check_local_engine_allowed("docling")
            conversion = local_docling_engine(self._config)
            self._local_engines["docling"] = conversion
        else:
            conversion = RayDoclingConversion()
        loader = DoclingLoader(conversion, memory_limit_mb=self._config.loader.docling_parse_memory_limit_mb)
        return _create("core.indexing.parsers.pdf.docling", "docling", pool=loader)

    def _check_local_engine_allowed(self, backend: str) -> None:
        allowed = self._allowed_local_engines
        if allowed is not None and backend not in allowed:
            served = sorted(_BACKEND_LANES[name] for name in allowed) or ["no GPU lane"]
            raise ConfigError(
                f"This file needs {backend}, which runs on the {_BACKEND_LANES[backend]} lane; "
                f"this worker serves {', '.join(served)}. Its lane and its parsing strategy disagree."
            )

    def _build_local_whisper(self) -> DocumentParser:
        from services.workers.parsers.whisper_workers import LocalWhisperLoader

        return _create("core.indexing.parsers.audio.local_whisper", "local_whisper", pool=LocalWhisperLoader())

    def _build_pdf_client(self) -> DocumentParser:
        from services.inference.parsers.dotsocr import DotsOCRPdfClient

        ocfg = self._config.loader.openai
        vlm = _build_vlm(
            ocfg.base_url,
            ocfg.model,
            ocfg.api_key,
            ocfg.timeout,
            ocfg.enable_thinking,
        )
        client = DotsOCRPdfClient(vlm, concurrency_limit=ocfg.concurrency_limit)
        return _create("core.indexing.parsers.pdf.client_based", "pdf_client", client=client)

    def _build_audio_client(self) -> DocumentParser:
        from services.inference.parsers.openai_audio import OpenAIAudioClient

        tcfg = self._config.loader.transcriber
        language_detector = None
        # The detector is a Ray actor. Without Ray, the language is the one set
        # on the speech-to-text endpoint, or the endpoint detects it. A queue
        # worker builds its parsers with local engines: it has no Ray, whatever
        # INDEXING_BACKEND its environment says.
        if tcfg.use_whisper_lang_detector and uses_ray(self._config) and self._pdf_engines == "ray":
            from services.workers.parsers.whisper_workers import detect_language_via_actor

            async def language_detector(path):  # noqa: E731 - small adapter to the (path) -> str|None contract
                return await detect_language_via_actor(path)

        client = OpenAIAudioClient(
            base_url=tcfg.base_url,
            api_key=tcfg.api_key,
            model=tcfg.model_name,
            timeout=tcfg.timeout,
            direct_upload_suffixes=tcfg.direct_upload_suffixes,
            language_detector=language_detector,
            transcription_prompt_resolver=self._transcription_prompt_resolver,
            transcription_endpoint_resolver=self._transcription_endpoint_resolver,
            concurrency_limit=tcfg.max_concurrent_chunks,
        )
        return _create("core.indexing.parsers.audio.client_based", "audio_client", client=client)


def configure_pymupdf_pool(config) -> None:
    """Give PyMuPDF its configured process pool in *this* process.

    Called by the indexer worker only. The API replicas build the same
    dispatcher for the direct-extract path and keep the one dedicated thread:
    there a spawned child would start on the loop that serves ``/health_check``.
    ``core`` never reads config, so the numbers are pushed in. Idempotent:
    identical settings leave a running pool alone.
    """
    from core.indexing.parsers.pdf.pymupdf import PyMuPDFPoolSettings, configure_pool

    loader = config.loader
    configure_pool(
        PyMuPDFPoolSettings(
            max_workers=loader.pymupdf_pool_size,
            memory_limit_mb=loader.pymupdf_parse_memory_limit_mb,
            max_tasks_per_child=loader.pymupdf_max_tasks_per_child,
        )
    )


class _NoEngineParser(DocumentParser):
    """Stands for Marker or Docling in a process with no engine to convert on.

    Refuses when it is asked to parse, not when it is built: an email's
    attachment parsers are built before anyone knows if it holds a PDF.
    """

    def __init__(self, loader: str) -> None:
        self._loader = loader

    def supported_types(self) -> list[str]:
        return [DocumentType.PDF.value]

    async def parse(self, document: Document) -> ProcessedDocument:
        raise PdfLoaderNeedsRayError(self._loader)


class _PdfStrategyParser(DocumentParser):
    """Force a specific PDF backend (a preset's ``parsing_strategy``) for PDF
    documents, delegating every other content type to the shared dispatcher so
    the per-preset choice never duplicates a backend or its pool."""

    def __init__(self, dispatcher: ParserDispatcher, pdf_backend: str) -> None:
        self._dispatcher = dispatcher
        self._pdf_backend = pdf_backend

    def supported_types(self) -> list[str]:
        return self._dispatcher.supported_types()

    def resolve(self, document: Document) -> DocumentParser:
        if document.content_type is DocumentType.PDF:
            return self._dispatcher._get(self._pdf_backend)
        return self._dispatcher.resolve(document)

    async def parse(self, document: Document) -> ProcessedDocument:
        if document.content_type is DocumentType.PDF:
            return await self._dispatcher._parse_with(self._pdf_backend, document)
        return await self._dispatcher.parse(document)


def _check_local_engine_backends(names: Iterable[str]) -> None:
    unknown = sorted(set(names) - LOCAL_ENGINE_BACKENDS)
    if unknown:
        raise ValueError(f"No local engine for {unknown}; expected some of {sorted(LOCAL_ENGINE_BACKENDS)}")


# Only backends that need a non-conventional module path (``pymupdf`` lives
# under ``pdf/``) or injected dependencies (pooled/client/eml). Everything else
# is built by convention in ``ParserDispatcher._build``.
_BUILDERS: dict[str, Any] = {
    # pymupdf is the lightweight, fast PDF backend. It builds in markdown mode
    # (the default): pymupdf4llm preserves structure (headings/tables) for the
    # markdown-aware chunker, with embed_images=False so no base64 bloats chunks
    # and no image rendering happens. Images/captioning are marker/docling's job.
    "pymupdf": lambda d: _create("core.indexing.parsers.pdf.pymupdf", "pymupdf"),
    "eml": lambda d: d._build_eml(),
    "marker": lambda d: d._build_marker(),
    "docling": lambda d: d._build_docling(),
    "local_whisper": lambda d: d._build_local_whisper(),
    "pdf_client": lambda d: d._build_pdf_client(),
    "audio_client": lambda d: d._build_audio_client(),
    "csv": lambda d: _create(
        "core.indexing.parsers.tabular.csv_parser",
        "csv",
        batch_size=d._config.loader.csv_batch_size,
        delimiter=d._config.loader.csv_delimiter,
    ),
    "xls": lambda d: _create("core.indexing.parsers.tabular.xls_parser", "xls"),
    "xlsx": lambda d: _create(
        "core.indexing.parsers.tabular.xlsx_parser",
        "xlsx",
        batch_size=d._config.loader.xlsx_batch_size,
        limits=d._config.loader.xlsx_limits,
        charts=d._config.loader.xlsx_charts,
    ),
}


def _configured_audio_loader(config: Any, ext: str) -> str | None:
    """Return the loader class name the dispatcher will use for an audio suffix."""
    file_loaders = config.loader.file_loaders
    return getattr(file_loaders, ext, None) or getattr(file_loaders, "mp3", None) or getattr(file_loaders, "wav", None)


def routes_to_openai_audio_loader(config: Any, filename: str, mimetype: str | None = None) -> bool:
    """Whether indexing ``filename`` can invoke the managed STT resolver."""
    content_type = Document.detect_content_type(filename, mimetype)
    if content_type not in {DocumentType.AUDIO, DocumentType.VIDEO}:
        return False
    return _configured_audio_loader(config, Document.type_extension(filename, mimetype)) == "OpenAIAudioLoader"


def _build_vlm(base_url: str, model: str, api_key: str, timeout: float, enable_thinking: bool | None = None) -> Any:
    """Construct a vLLM-backed VLM client for VLM-OCR / captioning."""
    import services.inference.vllm_client  # noqa: F401 - registers "vllm"
    from core.vlm import vlm_registry

    return vlm_registry.create(
        "vllm",
        endpoint=base_url,
        model_name=model,
        api_key=api_key,
        timeout=timeout,
        enable_thinking=enable_thinking,
    )


def build_parser_dispatcher(
    config: Any,
    *,
    transcription_prompt_resolver: TranscriptionPromptResolver | None = None,
    transcription_endpoint_resolver: TranscriptionEndpointResolver | None = None,
    pdf_engines: PdfEngines = "ray",
) -> ParserDispatcher:
    """Build the content-type dispatcher over the new parser stack.

    ``pdf_engines`` is where Marker and Docling convert: on the Ray pools
    (``"ray"``), in this process (``"local"``), or nowhere (``"none"``: a PDF
    they would read is refused). The process decides, not a setting: an indexer
    actor converts on the pools, a queue worker in this process.
    """
    return ParserDispatcher(
        config,
        transcription_prompt_resolver=transcription_prompt_resolver,
        transcription_endpoint_resolver=transcription_endpoint_resolver,
        pdf_engines=pdf_engines,
    )


def build_caption_vlm(config: Any) -> Any | None:
    """Build the captioning VLM, or ``None`` when no VLM endpoint is configured.

    This only decides VLM *availability* (an endpoint must be set), not the
    captioning *policy*, which is applied downstream:

    - Standalone image files are always captioned when a VLM is available —
      their caption is the only text content (legacy ``ImageLoader`` parity,
      which never consulted ``image_captioning``).
    - Images embedded in other documents are gated by the global
      ``config.loader.image_captioning`` flag and the per-partition
      ``enable_image_captioning`` setting (see ``IndexingPipeline``).
    """
    vlm_cfg = config.vlm
    if not getattr(vlm_cfg, "base_url", ""):
        return None
    return set_provider_name(
        _build_vlm(
            vlm_cfg.base_url,
            vlm_cfg.model,
            vlm_cfg.api_key,
            vlm_cfg.timeout,
            vlm_cfg.enable_thinking,
        ),
        DEFAULT_PROVIDER,
    )


def load_caption_prompt(config: Any) -> str | None:
    """Load the configured image-captioning template (``prompts.image_describer``).

    Returns the template text, or ``None`` if it can't be resolved — in which
    case captioning falls back to the VLM client's built-in default rather than
    failing indexing. Mirrors how the contextualizer/topic-tagger prompts are
    loaded (``load_template_by_key``).

    FORWARD-COMPAT: the config key is ``image_describer`` but the corresponding
    ``PromptType`` in the planned prompt-management work is ``image_captioning``
    — the two will be unified there. This disk-template load is that design's
    tier-3 (ultimate) fallback; a future ``PromptService`` will front it with
    per-partition and global-default tiers.
    """
    from core.prompts import load_template_by_key

    try:
        return load_template_by_key(config.paths.prompts_dir, config.prompts, "image_describer")
    except (ValueError, FileNotFoundError, AttributeError) as exc:
        # Missing template / partial config must never break indexing — captioning
        # degrades to the VLM client's built-in default prompt.
        logger.warning(f"Could not load image-captioning prompt (image_describer); using VLM default: {exc}")
        return None


__all__ = ["ParserDispatcher", "build_parser_dispatcher", "build_caption_vlm", "load_caption_prompt"]
