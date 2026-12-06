"""The pages that Marker and Docling analyse are recorded, right after they have parsed.

Only these two are metered by pages: they are the parsers that run a model over
every page. The other PDF parsers read text that is already in the file.
"""

from __future__ import annotations

import pytest
from core.indexing.parsers.document_parser import BasePooledParser
from core.indexing.parsers.pdf.docling import DoclingParser
from core.indexing.parsers.pdf.marker import MarkerParser
from core.models.document import Document, DocumentType, ProcessedDocument
from core.usage import Quantity, UsageContext, bind_usage_context

INDEXING = UsageContext(user_id=6, operation="indexing", partition="docs", end_user="partition:docs")

PARSERS = [pytest.param(MarkerParser, "marker", id="marker"), pytest.param(DoclingParser, "docling", id="docling")]


class _Pool(BasePooledParser):
    def __init__(self, *, page_count: int = 0, error: Exception | None = None) -> None:
        self._page_count = page_count
        self._error = error

    def supported_types(self) -> list[str]:
        return [DocumentType.PDF.value]

    async def parse(self, document: Document) -> ProcessedDocument:
        if self._error is not None:
            raise self._error
        return ProcessedDocument(document_id=document.id, page_count=self._page_count)


def _document() -> Document:
    return Document(filename="doc.pdf", content_type=DocumentType.PDF, raw_bytes=b"%PDF-1.4")


@pytest.mark.parametrize(("parser_class", "name"), PARSERS)
async def test_the_pages_analysed_are_recorded_for_the_parser_that_analysed_them(recorded_usage, parser_class, name):
    parser = parser_class(pool=_Pool(page_count=12))

    with bind_usage_context(INDEXING):
        parsed = await parser.parse(_document())

    assert parsed.page_count == 12
    assert recorded_usage.added == [(INDEXING, Quantity(model=name, unit="page", units=12))]


@pytest.mark.parametrize(("parser_class", "name"), PARSERS)
async def test_a_document_that_yielded_no_page_records_nothing(recorded_usage, parser_class, name):
    with bind_usage_context(INDEXING):
        await parser_class(pool=_Pool(page_count=0)).parse(_document())

    assert recorded_usage.added == []


@pytest.mark.parametrize(("parser_class", "name"), PARSERS)
async def test_a_parse_that_failed_records_nothing(recorded_usage, parser_class, name):
    with bind_usage_context(INDEXING), pytest.raises(RuntimeError, match="crashed"):
        await parser_class(pool=_Pool(error=RuntimeError("the pool crashed"))).parse(_document())

    assert recorded_usage.added == []


@pytest.mark.parametrize(("parser_class", "name"), PARSERS)
async def test_pages_parsed_for_nobody_are_not_recorded(recorded_usage, parser_class, name):
    await parser_class(pool=_Pool(page_count=3)).parse(_document())

    assert recorded_usage.added == []
