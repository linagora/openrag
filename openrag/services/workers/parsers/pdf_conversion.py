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
    from core.models.document import PooledFile
    from docling_core.types.doc.document import DoclingDocument


class MarkerConversion(Protocol):
    async def convert(
        self, file_path: PooledFile | str, *, extract_images: bool = True
    ) -> tuple[str, dict[str, Any], int]:
        """Marker's markdown of the PDF at *file_path*, its images by key, and how many it dropped.

        ``MARKER_MAX_IMAGE_MB_PER_DOCUMENT`` drops the images past it, and their
        refs with them (#1533).

        A ``PooledFile`` with a key is read from the store where the conversion
        runs, which may be another node.

        ``extract_images`` False extracts none, for a file whose images nothing
        will caption (#1533). An image is PNG bytes, or a decoded image from a
        conversion that does not encode them.

        Raises ``MemoryError`` when the conversion ran out of memory, and
        ``InvalidDocumentError`` for a file that is not a readable PDF.
        """
        ...


class DoclingResult(Protocol):
    """The part of a Docling conversion the loader reads: a ``ConversionResult`` has it.

    ``document`` numbers its pages, and its pictures' ``prov``, as the PDF does
    (Docling keeps the PDF's numbers when it converts a page range); ``pages``
    holds one entry per page converted.
    """

    document: DoclingDocument
    pages: Sequence[Any]


class DoclingConversion(Protocol):
    async def convert(self, file_path: PooledFile | str) -> list[DoclingResult]:
        """Docling's conversion of the PDF at *file_path*, up to ``pdf_page_cap()`` pages.

        A ``PooledFile`` with a key is read from the store where the conversion
        runs, which may be another node.

        One result per page chunk, in page order, the chunks' pages not
        overlapping. A conversion that does not split the file returns one.

        Raises ``InvalidDocumentError`` for a file that is not a readable PDF.
        """
        ...


__all__ = ["DoclingConversion", "DoclingResult", "MarkerConversion"]
