"""Indexation pipeline configuration — loaders, parsers, transcribers."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import Field, field_validator, model_validator

from .base import ConfigMixin

# ---------------------------------------------------------------------------
# Transcriber (nested under loader)
# ---------------------------------------------------------------------------

# Audio formats the transcription endpoint accepts as-is — uploads of these
# extensions skip the WAV-conversion pre-step. Configurable via env var
# `TRANSCRIBER_DIRECT_UPLOAD_SUFFIXES` (pipe-delimited string).
_DEFAULT_DIRECT_UPLOAD_SUFFIXES = frozenset(
    {".wav", ".flac", ".ogg", ".mp3", ".mp4", ".m4a", ".webm", ".mpeg", ".mpga"}
)


def _normalize_suffix(s: str) -> str:
    s = s.strip().lower()
    if not s:
        return ""
    return s if s.startswith(".") else f".{s}"


class TranscriberConfig(ConfigMixin):
    base_url: str = "http://transcriber:8000/v1"
    api_key: str = Field(default="EMPTY", repr=False)
    model_name: str = "openai/whisper-large-v3-turbo"
    timeout: int = 3600
    max_concurrent_chunks: int = 20
    use_whisper_lang_detector: bool = True
    direct_upload_suffixes: set[str] = Field(default_factory=lambda: set(_DEFAULT_DIRECT_UPLOAD_SUFFIXES))

    @field_validator("direct_upload_suffixes", mode="before")
    @classmethod
    def _split_suffixes(cls, v: Any) -> Any:
        if isinstance(v, str):
            return {n for raw in v.split("|") if (n := _normalize_suffix(raw))}
        return v


# ---------------------------------------------------------------------------
# OpenAI Loader (nested under loader)
# ---------------------------------------------------------------------------


class OpenAILoaderConfig(ConfigMixin):
    base_url: str = "http://openai:8000/v1"
    api_key: str = Field(default="EMPTY", repr=False)
    model: str = "dotsocr-model"
    temperature: float = 0.2
    timeout: int = 180
    max_retries: int = 2
    top_p: float = 0.9
    concurrency_limit: int = 20
    enable_thinking: bool | None = None


# ---------------------------------------------------------------------------
# Local Whisper (nested under loader)
# ---------------------------------------------------------------------------


class LocalWhisperConfig(ConfigMixin):
    model: str = "base"
    whisper_n_workers: int = 2
    whisper_num_gpus: float = 0.01
    whisper_concurrency_per_worker: int = 2
    whisper_timeout: int = 1800
    whisper_max_task_retry: int = 1
    whisper_retry_base_delay: float = 2.0


# ---------------------------------------------------------------------------
# File loaders mapping (nested under loader)
# ---------------------------------------------------------------------------


class FileLoadersConfig(ConfigMixin):
    txt: str = "TextLoader"
    pdf: str = "PyMuPDFLoader"
    eml: str = "EmlLoader"
    docx: str = "DocxLoader"
    pptx: str = "PPTXLoader"
    xls: str = "XlsParser"
    xlsx: str = "XlsxParser"
    xlsm: str = "XlsxParser"
    odt: str = "OdtLoader"
    odp: str = "OdpLoader"
    doc: str = "DocLoader"
    png: str = "ImageLoader"
    jpeg: str = "ImageLoader"
    jpg: str = "ImageLoader"
    svg: str = "ImageLoader"
    wav: str = "LocalWhisperLoader"
    mp3: str = "LocalWhisperLoader"
    flac: str = "LocalWhisperLoader"
    ogg: str = "LocalWhisperLoader"
    aac: str = "LocalWhisperLoader"
    flv: str = "LocalWhisperLoader"
    wma: str = "LocalWhisperLoader"
    mp4: str = "LocalWhisperLoader"
    md: str = "MarkdownLoader"


# ---------------------------------------------------------------------------
# Mimetypes mapping (nested under loader)
# ---------------------------------------------------------------------------


class MimetypesConfig(ConfigMixin):
    """Maps MIME type strings to file extensions.

    Access via .to_dict() for {mime_type: extension} mapping.
    """

    text_plain: str = Field(default=".txt", alias="text/plain")
    text_csv: str = Field(default=".csv", alias="text/csv")
    text_markdown: str = Field(default=".md", alias="text/markdown")
    application_pdf: str = Field(default=".pdf", alias="application/pdf")
    message_rfc822: str = Field(default=".eml", alias="message/rfc822")
    application_docx: str = Field(
        default=".docx",
        alias="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    )
    application_pptx: str = Field(
        default=".pptx",
        alias="application/vnd.openxmlformats-officedocument.presentationml.presentation",
    )
    application_xls: str = Field(default=".xls", alias="application/vnd.ms-excel")
    application_xlsx: str = Field(
        default=".xlsx",
        alias="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    application_xlsm: str = Field(
        default=".xlsm",
        alias="application/vnd.ms-excel.sheet.macroEnabled.12",
    )
    application_odt: str = Field(default=".odt", alias="application/vnd.oasis.opendocument.text")
    application_odp: str = Field(default=".odp", alias="application/vnd.oasis.opendocument.presentation")
    application_msword: str = Field(default=".doc", alias="application/msword")
    image_png: str = Field(default=".png", alias="image/png")
    image_jpeg: str = Field(default=".jpeg", alias="image/jpeg")
    audio_wav: str = Field(default=".wav", alias="audio/wav")
    audio_mpeg: str = Field(default=".mp3", alias="audio/mpeg")
    audio_flac: str = Field(default=".flac", alias="audio/flac")
    audio_ogg: str = Field(default=".ogg", alias="audio/ogg")
    audio_aac: str = Field(default=".aac", alias="audio/aac")
    video_x_flv: str = Field(default=".flv", alias="video/x-flv")
    audio_x_ms_wma: str = Field(default=".wma", alias="audio/x-ms-wma")
    video_mp4: str = Field(default=".mp4", alias="video/mp4")

    model_config = {"frozen": True, "extra": "allow", "populate_by_name": True}

    def to_dict(self) -> dict[str, str]:
        """Return {mime_type: extension} mapping using aliases as keys."""
        result = {}
        for field_name, field_info in type(self).model_fields.items():
            alias = field_info.alias or field_name
            result[alias] = getattr(self, field_name)
        if self.__pydantic_extra__:
            result.update(self.__pydantic_extra__)
        return result


# ---------------------------------------------------------------------------
# Loader (top-level indexation config)
# ---------------------------------------------------------------------------


class LoaderConfig(ConfigMixin):
    csv_batch_size: int = Field(default=10_000, gt=0, strict=True)
    csv_delimiter: str | None = Field(default=None, min_length=1, max_length=1)
    xlsx_batch_size: int = Field(default=10_000, gt=0, strict=True)
    xlsx_limits: dict[str, Annotated[int, Field(gt=0, strict=True)]] = Field(default_factory=dict)
    # Charts in workbooks: "full" (with all their data, hidden sources
    # included), "without_hidden_data" (data read from hidden worksheets, rows
    # or columns left out) or "off".
    xlsx_charts: Literal["full", "without_hidden_data", "off"] = "full"

    @field_validator("xlsx_limits")
    @classmethod
    def _validate_xlsx_limits(cls, value: dict[str, int]) -> dict[str, int]:
        from dataclasses import fields

        from core.indexing.parsers.tabular.xlsx_validation import XlsxLimits

        unknown = set(value) - {field.name for field in fields(XlsxLimits)}
        if unknown:
            raise ValueError(f"Unknown xlsx_limits keys: {sorted(unknown)}")
        return value

    @model_validator(mode="after")
    def _validate_orphan_sweep(self) -> LoaderConfig:
        if self.orphan_sweep == "delete" and self.file_fences != "postgres":
            raise ValueError(
                "ORPHAN_SWEEP=delete needs FILE_FENCES=postgres: the sweep can't see the fences Ray holds, "
                "and could remove the chunks of a copy still running. Use ORPHAN_SWEEP=report meanwhile."
            )
        return self

    image_captioning: bool = True
    save_markdown: bool = False
    # Keep the raw uploaded file in ``paths.data_dir`` after indexation. Default
    # ``True`` — the source-download route (``/static/{extract_id}``) serves these
    # back for Chainlit source viewing. Set ``False`` when the client (e.g. Twake)
    # keeps its own copy: the file is then removed from disk once indexing settles,
    # so only the derived chunks are retained.
    save_uploaded_files: bool = True
    # Reject identical content inside one partition before expensive parsing,
    # embedding, and storage. The upload hash is calculated while streaming the
    # file to disk, so this does not add a second read for HTTP uploads.
    content_deduplication_enabled: bool = True
    # The orphan sweep (#1651): chunks in Milvus that no file will ever claim
    # again. ``report`` counts them, ``delete`` removes them, both in one API
    # process at a time, every ``orphan_sweep_interval_seconds``. Not ``off``:
    # YAML reads a bare ``off`` as a boolean.
    orphan_sweep: Literal["disabled", "report", "delete"] = "disabled"
    # A round reads the chunks of every partition, hence hours, not seconds.
    orphan_sweep_interval_seconds: float = Field(default=21600.0, ge=60, allow_inf_nan=False)
    # Where the per-file fences live (#1430). ``ray``: the TaskStateManager
    # fences only, as before. ``postgres``: a Postgres fence too, which also
    # covers a replace and refuses a catalog write whose fence was taken.
    file_fences: Literal["ray", "postgres"] = "ray"
    # Which runtime indexes files (#1582, #1598). ``ray``: the Ray worker
    # actors, as before. ``queue``: jobs in Postgres run by queue workers, and
    # the startup neither starts nor joins Ray; refused until the API makes no
    # Ray call either (#1602). Read once at startup: changing it
    # is a full restart. Checked by ``core.config.indexing_backend``.
    indexing_backend: Literal["ray", "queue"] = "ray"
    mimetypes: MimetypesConfig = Field(default_factory=MimetypesConfig)
    local_whisper: LocalWhisperConfig = Field(default_factory=LocalWhisperConfig)
    file_loaders: FileLoadersConfig = Field(default_factory=FileLoadersConfig)
    marker_max_tasks_per_child: int = 20
    # Hard ceiling on what one Marker parse may allocate, enforced as RLIMIT_DATA
    # in the slot's child process (#997). ``RLIMIT_DATA``, not ``RLIMIT_AS``:
    # measured, ``RLIMIT_AS`` also refuses file-backed mappings, which would break
    # the model weights and CUDA's device maps, while ``RLIMIT_DATA`` bounds the
    # heap and private anonymous mappings the parse itself grows.
    #
    # 0 disables it. Off by default deliberately: too low a ceiling turns rare pod
    # OOM kills into routine parse failures, and the right number depends on the
    # documents and the GPU, so it has to be measured per deployment rather than
    # guessed here.
    marker_parse_memory_limit_mb: int = Field(default=0, ge=0)
    # Largest page, in megapixels, a Marker child renders at its usual 192 dpi
    # (#1533). A child renders every page of its chunk twice before parsing, at
    # 96 and 192 dpi, at the size the page box declares: a scan declared at one
    # point per pixel renders at ~180 MB a page, and the file sets that. A chunk
    # whose largest page is over the cap is rendered at a lower dpi, both
    # renders keeping their ratio, never below 72 dpi (a page larger than the
    # cap even then renders above it). At 16, a chunk whose pages are all A2 or
    # smaller is untouched.
    # 0 disables it.
    marker_max_page_megapixels: float = Field(default=16.0, ge=0)
    # Image bytes one Marker document keeps for captioning, in MiB (#1533).
    # Every page range's images wait in memory until the document's last range
    # completes: past this, the images of each range that completes are dropped
    # at once, uncaptioned, and the file is marked degraded at caption; its text
    # is indexed in full. 0 keeps every image.
    marker_max_image_mb_per_document: int = Field(default=512, ge=0)
    # PyMuPDF (the default PDF backend) is not thread-safe, so one shared thread
    # serializes every PDF in a worker. More than one worker, or a memory
    # ceiling, moves parsing into child processes, which lift that and take the
    # ceiling (#997, audit A2). 1 worker / 0 MiB keeps the single thread.
    pymupdf_pool_size: int = Field(default=1, ge=1)
    pymupdf_parse_memory_limit_mb: int = Field(default=0, ge=0)
    pymupdf_max_tasks_per_child: int = Field(default=20, ge=0)
    marker_pool_size: int = 1
    marker_max_processes: int = 2
    marker_num_gpus: float = 0.01
    # Must be > 0: it bounds the Ray actor calls below and sets the ceiling for
    # marker_child_timeout, so 0/negative would fail every parse immediately.
    marker_timeout: int = Field(default=3600, gt=0)
    # Headroom keeping the child bound under the bounds that wrap it, so a
    # wedged child times out first and recycles the pool (#659, #894).
    marker_child_timeout_ratio: float = Field(default=0.9, gt=0, lt=1)
    # Deprecated, ignored: Marker runs pdftext with one worker (#1167). Kept so
    # MARKER_PDFTEXT_WORKERS still loads; MarkerWorker warns when it is above 1.
    marker_pdftext_workers: int = 1
    marker_chunk_size: int = 10
    marker_max_task_retry: int = 3
    marker_retry_base_delay: float = 2.0
    docling_num_gpus: float = Field(default=0.01, ge=0)
    docling_pool_size: int = Field(default=1, ge=1)
    docling_max_tasks_per_worker: int = Field(default=2, ge=1)
    # Must be > 0: it bounds the Ray actor calls and sets the ceiling for
    # docling_document_timeout, so 0/negative would fail every conversion.
    docling_timeout: int = Field(default=3600, gt=0)
    # Headroom keeping Docling's own document bound under the bounds that wrap
    # it, so a conversion stops itself before they cancel its await.
    docling_document_timeout_ratio: float = Field(default=0.9, gt=0, lt=1)
    docling_max_task_retry: int = 3
    docling_retry_base_delay: float = 2.0
    # Used where Docling converts in this process, in child processes like
    # Marker's (the Ray pool converts in threads and ignores them). Chunking is
    # off by default: a chunk boundary can cut a table or change the reading
    # order, so it stays opt-in until its output is compared with whole files.
    docling_chunk_size: int = 0
    docling_parse_memory_limit_mb: int = Field(default=0, ge=0)
    docling_max_tasks_per_child: int = Field(default=20, ge=1)

    @field_validator("csv_delimiter")
    @classmethod
    def _validate_csv_delimiter(cls, value: str | None) -> str | None:
        if value in {"\r", "\n"}:
            raise ValueError("csv_delimiter must not be a newline")
        return value

    # Outer wall-clock bound (seconds) for a single file's parse stage. Unlike
    # marker/docling — which self-limit at marker_timeout/docling_timeout — the
    # pymupdf backend has no internal timeout, so without this a wedged pymupdf
    # parse would stall indexing indefinitely. Bounds any backend (and any future
    # unbounded one); a slow/wedged parse fails *that* file instead of hanging.
    # Must be > 0: it feeds asyncio.wait_for, so 0/negative would fail every
    # parse immediately rather than disable the bound.
    parse_timeout: int = Field(default=3600, gt=0)
    transcriber: TranscriberConfig = Field(default_factory=TranscriberConfig)
    openai: OpenAILoaderConfig = Field(default_factory=OpenAILoaderConfig)
    # Max depth of nested .eml-in-.eml attachments the EmlLoader will descend
    # into. Bounds recursion when .eml files are nested inside one another.
    eml_max_recursion_depth: int = 5

    @property
    def marker_child_timeout(self) -> float:
        """Bound for one Marker child, strictly inside every bound wrapping it.

        The wrapping bounds are ``marker_timeout`` (worker actor and pool) and
        ``parse_timeout`` (parse stage), so the shortest one sets the ceiling.
        """
        return min(self.marker_timeout, self.parse_timeout) * self.marker_child_timeout_ratio

    @property
    def docling_document_timeout(self) -> float:
        """Bound for one Docling conversion, shorter than every bound wrapping it.

        The wrapping bounds are ``docling_timeout`` (pool and loader) and
        ``parse_timeout`` (parse stage). A cancelled await leaves the conversion
        thread running, so Docling must stop itself first.

        Counted from the conversion's start, while the wrapping bounds also count
        the wait for a free worker: after a wait longer than the headroom they
        can still expire first, and the thread runs on until this bound.
        """
        return min(self.docling_timeout, self.parse_timeout) * self.docling_document_timeout_ratio

    @property
    def docling_child_timeout(self) -> float:
        """Bound for one Docling child of the local engine: after Docling's own bound, before the wrapping ones.

        Halfway between ``docling_document_timeout`` and the shortest of
        ``docling_timeout`` and ``parse_timeout``. Docling stops a conversion
        only after the page batch that goes over its bound, so the child gets
        that much longer before it is killed; a child that doesn't stop still
        times out, and is killed, before the file's own bound fires.
        """
        return min(self.docling_timeout, self.parse_timeout) * (1 + self.docling_document_timeout_ratio) / 2


class IndexingCallbackConfig(ConfigMixin):
    """Server-side policy for the caller-supplied per-upload ``callback_url``.

    With ``allow_private_urls`` on, anyone allowed to upload can make the
    server POST to an internal address. Dev stacks only.
    """

    allow_private_urls: bool = False
