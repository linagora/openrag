"""How many pages of one PDF the PDF parsers convert at most.

A parser-bomb cap: a crafted PDF with a very high page count must not hold an
indexing worker's CPU and memory for the whole file. Every PDF parser (Marker,
Docling, PyMuPDF and the OCR client) converts the first ``MAX_PDF_PAGES``
pages and leaves the rest out, so a file indexes the same pages whichever of
them parses it (#1519).
"""

from __future__ import annotations

# 0 or negative disables the cap.
MAX_PDF_PAGES = 2000


def pdf_page_cap() -> int | None:
    """The most pages a PDF parser converts from one file, or ``None`` for no cap."""
    return MAX_PDF_PAGES if MAX_PDF_PAGES > 0 else None
