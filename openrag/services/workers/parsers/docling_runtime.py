"""What a Docling conversion needs, without Ray.

``DoclingWorker`` builds its converter here in a Ray actor; the local engine's
children build the same one, so both convert with the same options. The child's
initializer and conversion function are here too, in a module without Marker.
"""

from __future__ import annotations

import fcntl
import gc
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import torch
from core.utils.child_process import tie_to_parent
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
from docling.document_converter import DocumentConverter, PdfFormatOption

from .pdf_runtime import as_parse_memory_error

if TYPE_CHECKING:
    from docling_core.types.doc.document import DoclingDocument

logger = get_logger()

#: Headroom the ceiling must leave above the child's baseline ``VmData``, as for Marker.
_MIN_PARSE_HEADROOM_MB = 256

_converter: DocumentConverter | None = None

#: Held by a child while it builds the PDF pipeline. Children of one host share
#: the models' directories, and EasyOCR's models are not in the Hugging Face
#: cache: two children downloading them at once write the same file, and one
#: reads it half-written (``BadZipFile``).
_MODELS_LOCK = Path(tempfile.gettempdir()) / "openrag-docling-models.lock"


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


def build_converter() -> DocumentConverter:
    """A converter with OCR, accurate tables and picture images, on the best device available."""
    img_scale = 2
    pipeline_options = PdfPipelineOptions(
        do_ocr=True,
        do_table_structure=True,
        generate_picture_images=True,
        images_scale=img_scale,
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


def init_child(_prepared: Any, memory_limit_mb: int = 0, parent_pid: int | None = None) -> None:
    """Initializer of a slot's child process: the converter and its models, then the memory ceiling.

    The models load here, in the child: Docling's are not shared from the
    parent the way Marker's are. Docling loads them when it builds its PDF
    pipeline, otherwise at the first conversion; built here, they are part of
    the baseline the ceiling is measured against, and out of the first chunk's
    time.
    """
    global _converter
    if parent_pid is not None:
        tie_to_parent(parent_pid)
    _converter = build_converter()
    _load_models(_converter)
    logger.debug("Docling child initialized with its converter")
    apply_parse_memory_limit(
        memory_limit_mb,
        process="Docling child",
        setting="DOCLING_PARSE_MEMORY_LIMIT_MB",
        min_headroom_mb=_MIN_PARSE_HEADROOM_MB,
    )


def _load_models(converter: DocumentConverter) -> None:
    """Build *converter*'s PDF pipeline, which loads its models, downloading them on first use, one child at a time."""
    with _MODELS_LOCK.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            converter.initialize_pipeline(InputFormat.PDF)
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def convert_in_child(file_path: str, page_range: list[int] | None) -> DoclingPages:
    """Convert *page_range* (0-based page indexes, ``None`` for every page) of *file_path*."""
    kwargs = {} if page_range is None else {"page_range": (page_range[0] + 1, page_range[-1] + 1)}
    try:
        # Grad mode is per thread: set where the conversion runs.
        with torch.no_grad():
            result = _converter.convert(str(file_path), **kwargs)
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


__all__ = ["DoclingPages", "build_converter", "convert_in_child", "init_child"]
