"""The conversion a PDF loader hands a file to.

``MarkerLoader`` and ``DoclingLoader`` turn a converted PDF into pages and
image blocks; how the file is converted is their conversion's business. Today
that is a Ray pool (``RayMarkerConversion``, ``RayDoclingConversion``). The
loaders' post-processing is shared by every conversion, so their output can't
differ between them.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from docling_core.types.doc.document import DoclingDocument


class MarkerConversion(Protocol):
    async def convert(self, file_path: str) -> tuple[str, dict[str, Any]]:
        """Marker's markdown of the PDF at *file_path*, and its images by key.

        Raises ``MemoryError`` when the conversion ran out of memory, and
        ``InvalidDocumentError`` for a file that is not a readable PDF.
        """
        ...


class DoclingChunk(Protocol):
    """The part of a Docling conversion the loader reads: a ``ConversionResult`` has it."""

    document: DoclingDocument
    pages: Sequence[Any]


class DoclingConversion(Protocol):
    async def convert(self, file_path: str) -> list[DoclingChunk]:
        """Docling's conversion of the PDF at *file_path*, one result per page chunk, in page order.

        Raises ``InvalidDocumentError`` for a file that is not a readable PDF.
        """
        ...


__all__ = ["DoclingChunk", "DoclingConversion", "MarkerConversion"]
