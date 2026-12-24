"""What a Docling conversion needs, without Ray.

``DoclingWorker`` builds its converter here in a Ray actor; the local engine's
children build the same one, so both convert with the same options. The child's
initializer and conversion function are here too, in a module without Marker.
"""

from __future__ import annotations

import fcntl
import gc
import os
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import torch
from core.utils.child_process import tie_to_parent
from core.utils.exceptions import ChunkTimeoutError
from core.utils.logging import get_logger
from core.utils.process_limits import apply_parse_memory_limit
from docling.backend.pypdfium2_backend import PyPdfiumDocumentBackend
from docling.datamodel.base_models import InputFormat
from docling.datamodel.pipeline_options import (
    AcceleratorDevice,
    AcceleratorOptions,
    PdfPipelineOptions,
    TableFormerMode,
    TableStructureOptions,
)
from docling.datamodel.settings import DEFAULT_PAGE_RANGE
from docling.document_converter import DocumentConverter, PdfFormatOption

from .pdf_runtime import as_parse_memory_error

if TYPE_CHECKING:
    from docling.datamodel.document import ConversionResult
    from docling_core.types.doc.document import DoclingDocument

logger = get_logger()

#: Headroom the ceiling must leave above the child's baseline ``VmData``, as for Marker.
_MIN_PARSE_HEADROOM_MB = 256

_converter: DocumentConverter | None = None
#: The child's ``docling_document_timeout``, which its converter stops at.
_document_timeout: float | None = None

#: Where EasyOCR keeps its models, read by ``easyocr`` when it is imported. The
#: images point it into the mounted model volume (#1611), so the models are
#: downloaded once per volume, not once per container.
_EASYOCR_MODULE_PATH = "EASYOCR_MODULE_PATH"
_MODELS_LOCK_NAME = "openrag-docling-models.lock"


def _temporary_models_lock() -> Path:
    return Path(tempfile.gettempdir()) / _MODELS_LOCK_NAME


def _models_lock() -> Path:
    """The lock held while a converter builds its PDF pipeline, which loads the models.

    Two processes downloading EasyOCR's models at once write the same
    ``temp.zip``, and one reads it half-written (``BadZipFile``). EasyOCR has no
    lock of its own, unlike the Hugging Face cache. The lock sits beside its
    models, so every container mounting the same volume takes turns, not only
    the processes of one container. Without ``EASYOCR_MODULE_PATH`` the models
    are in this user's home, and the temporary directory serves; so it does
    when the directory can't be created.
    """
    module_path = os.environ.get(_EASYOCR_MODULE_PATH)
    if not module_path:
        return _temporary_models_lock()
    directory = Path(module_path)
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError:
        return _temporary_models_lock()
    return directory / f".{_MODELS_LOCK_NAME}"


def _open_models_lock() -> int:
    """A descriptor of :func:`_models_lock` to ``flock``.

    Read-only when this user can't write it: another user created it, or the
    volume holding the models is mounted read-only. ``flock`` needs no write
    access, so the models still load. When it can't be opened at all, the
    temporary lock serves, and only this container's processes take turns.
    """
    path = _models_lock()
    for flags in (os.O_RDWR | os.O_CREAT, os.O_RDONLY):
        try:
            return os.open(path, flags, 0o666)
        except OSError:
            continue
    logger.warning(
        "Docling can't open the models lock {path}: containers sharing the model volume may download "
        "EasyOCR's models at once",
        path=str(path),
    )
    return os.open(_temporary_models_lock(), os.O_RDWR | os.O_CREAT, 0o666)


@dataclass(frozen=True)
class DoclingPages:
    """What a child sends back for one chunk: its document and the pages it converted.

    The two parts of a ``ConversionResult`` the loader reads (``DoclingResult``).
    The rest holds the PDF backend, which pickles only once Docling has unloaded
    it, and with some backends not at all. ``document`` numbers its pages as the
    PDF does; ``pages`` are the 0-based indexes Docling converted.
    """

    document: DoclingDocument
    pages: list[int]


def build_converter(document_timeout: float | None = None) -> DocumentConverter:
    """A converter with OCR, accurate tables and picture images, on the best device available.

    ``document_timeout`` (seconds) makes a conversion stop itself after the page
    batch that goes over it, returning only the pages done so far.
    """
    img_scale = 2
    pipeline_options = PdfPipelineOptions(
        do_ocr=True,
        do_table_structure=True,
        generate_picture_images=True,
        images_scale=img_scale,
        document_timeout=document_timeout,
    )
    pipeline_options.table_structure_options = TableStructureOptions(
        do_cell_matching=True, mode=TableFormerMode.ACCURATE
    )
    pipeline_options.accelerator_options = AcceleratorOptions(device=AcceleratorDevice.AUTO)
    return DocumentConverter(
        format_options={
            InputFormat.PDF: PdfFormatOption(pipeline_options=pipeline_options, backend=PyPdfiumDocumentBackend)
        }
    )


class DoclingDocumentTimeout(ChunkTimeoutError):
    """Docling stopped a conversion at its own document bound: the job's ``parse_timeout``.

    Not retried: the same file stops at the same bound again, and a retry
    started that late would be cut off by the bounds wrapping it, leaving its
    thread converting.
    """

    def __init__(self, message: str) -> None:
        super().__init__(message)
        # Read through Ray's wrapper, whose ``str`` is the remote traceback.
        self.message = message


def convert_within_bound(
    converter: DocumentConverter,
    file_path: str,
    page_range: tuple[int, int],
    document_timeout: float | None,
    name: str,
) -> ConversionResult:
    """Convert the file, failing when Docling stopped at ``document_timeout``.

    Docling ends a conversion that goes over its bound by dropping the pages it
    has not reached, with no error: indexing the result would store a truncated
    document as the whole one. Its status doesn't tell: Docling computes it from
    the pages kept, so a stopped conversion is a ``SUCCESS``. The last page asked
    for does: it is missing only when the conversion stopped before it, or could
    not read it.
    """
    start = time.monotonic()
    result = converter.convert(file_path, page_range=page_range)
    if document_timeout is None or time.monotonic() - start < document_timeout:
        return result
    last_page = min(page_range[1], result.input.page_count)
    # Docling numbers its pages from 0.
    if any(page.page_no + 1 == last_page for page in result.pages):
        return result
    raise DoclingDocumentTimeout(
        f"Docling stopped converting {name} after its {document_timeout:.0f}s document bound "
        f"({len(result.pages)} pages done); raise docling_timeout and parse_timeout to allow a longer conversion"
    )


def init_child(document_timeout: float | None, memory_limit_mb: int = 0, parent_pid: int | None = None) -> None:
    """Initializer of a slot's child process: the converter and its models, then the memory ceiling.

    ``document_timeout`` is what ``DoclingBackend.prepare`` hands every child:
    the converter stops at it, as the Ray pool's does.

    The models load here, in the child: Docling's are not shared from the
    parent the way Marker's are. Docling loads them when it builds its PDF
    pipeline, otherwise at the first conversion; built here, they are part of
    the baseline the ceiling is measured against, and out of the first chunk's
    time.
    """
    global _converter, _document_timeout
    if parent_pid is not None:
        tie_to_parent(parent_pid)
    _document_timeout = document_timeout
    _converter = build_converter(document_timeout)
    load_models(_converter)
    logger.debug("Docling child initialized with its converter")
    apply_parse_memory_limit(
        memory_limit_mb,
        process="Docling child",
        setting="DOCLING_PARSE_MEMORY_LIMIT_MB",
        min_headroom_mb=_MIN_PARSE_HEADROOM_MB,
    )


def load_models(converter: DocumentConverter) -> None:
    """Build *converter*'s PDF pipeline, which loads its models, downloading them on first use, one process at a time.

    The local engine's children call it in their initializer, the Ray
    ``DoclingWorker`` before its first conversion. Two threads of one process
    take turns too: each opens the lock anew, and ``flock`` locks per open.
    """
    lock = _open_models_lock()
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            converter.initialize_pipeline(InputFormat.PDF)
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
    finally:
        os.close(lock)


def convert_in_child(file_path: str, page_range: list[int] | None) -> DoclingPages:
    """Convert *page_range* (0-based page indexes, ``None`` for every page) of *file_path*.

    Raises ``DoclingDocumentTimeout`` when Docling stopped at its document bound
    before the last page (``convert_within_bound``).
    """
    pages = DEFAULT_PAGE_RANGE if page_range is None else (page_range[0] + 1, page_range[-1] + 1)
    try:
        # Grad mode is per thread: set where the conversion runs.
        with torch.no_grad():
            result = convert_within_bound(_converter, str(file_path), pages, _document_timeout, Path(file_path).name)
        return DoclingPages(document=result.document, pages=[page.page_no for page in result.pages])
    except Exception as exc:
        logger.exception("Error processing PDF with Docling", path=file_path)
        ceiling = as_parse_memory_error(exc)
        if ceiling is not None:
            raise ceiling from exc
        raise
    finally:
        gc.collect()
        if torch.cuda.is_available():
            torch.cuda.empty_cache()


__all__ = [
    "DoclingDocumentTimeout",
    "DoclingPages",
    "build_converter",
    "convert_in_child",
    "convert_within_bound",
    "init_child",
    "load_models",
]
