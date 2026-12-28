"""Choose the parser lane without importing worker runtimes."""

from typing import Any

from core.config.indexation_pipeline import IndexationPipelineConfig
from core.models.catalog import QueueLane
from core.models.document import Document, DocumentType

# Translate the legacy ``file_loaders`` class-name values into new registry
# backend names. Every pooled backend self-provisions its Ray pool on first
# use, so the dispatcher can resolve to any of them.
_PDF_BACKENDS: dict[str, str] = {
    "MarkerLoader": "marker",
    "DoclingLoader": "docling",
    "PyMuPDFLoader": "pymupdf",
    "DotsOCRLoader": "pdf_client",
    "OpenAILoader": "pdf_client",
}


def _configured_pdf_backend(config: Any) -> str:
    configured = config.loader.file_loaders.pdf
    backend = _PDF_BACKENDS.get(configured)
    if backend is None:
        raise ValueError(
            f"Unsupported PDF loader configuration {configured!r}; expected one of {sorted(_PDF_BACKENDS)}"
        )
    return backend


def lane_for(
    filename: str,
    mimetype: str | None,
    indexation_config: IndexationPipelineConfig | None,
    settings: Any,
) -> QueueLane:
    """Route to the lane that runs the selected parser."""
    content_type = Document.detect_content_type(filename, mimetype)
    if content_type in {DocumentType.AUDIO, DocumentType.VIDEO}:
        return "cpu"
    if content_type not in {DocumentType.PDF, DocumentType.EML}:
        return "cpu"
    # Per-preset overrides apply only to standalone PDFs. EML attachments
    # use the PDF backend selected by the shared dispatcher.
    strategy = indexation_config.parsing_strategy if content_type is DocumentType.PDF and indexation_config else None
    backend = strategy or _configured_pdf_backend(settings)
    return f"gpu-{backend}" if backend in {"marker", "docling"} else "cpu"
