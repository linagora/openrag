from __future__ import annotations

import asyncio
from collections.abc import MutableMapping
from typing import Any

from core.indexing.parsers.document_parser import DocumentParser
from core.models.document import Document, ProcessedDocument
from core.utils.exceptions import ParseTimeoutError
from services.workers.stages._common import scrub_credentials


async def parse_stage(
    row: MutableMapping[str, Any],
    parser: DocumentParser,
    *,
    timeout: float | None = None,
) -> MutableMapping[str, Any]:
    """Parse ``row["document"]`` and mutate the row with the stage result."""

    try:
        document = row.get("document")
        if not isinstance(document, Document):
            raise ValueError("parse_stage row must contain a Document under 'document'")

        processed = await _parse_with_timeout(parser, document, timeout)
        row["processed_document"] = processed
        if processed.degraded_stages:
            row.setdefault("degraded_stages", {}).update(processed.degraded_stages)
        row["stage"] = "parsed"
        row.pop("error", None)
        return row
    except Exception as exc:
        row["stage"] = "parse_failed"
        row["error"] = str(exc)
        raise
    finally:
        scrub_credentials(row)


async def _parse_with_timeout(
    parser: DocumentParser,
    document: Document,
    timeout: float | None,
) -> ProcessedDocument:
    deadline = asyncio.timeout(timeout)  # timeout=None never expires
    try:
        async with deadline:
            return await parser.parse(document)
    except TimeoutError as exc:
        if not deadline.expired():
            # The parser's own bound (a pool deadline, a Marker child's limit)
            # fired, not ours, and its message already names it. Relabeling it
            # would hide that cause behind a bound that never expired.
            raise
        # The bare TimeoutError from our deadline has an empty str(); give the
        # failed-file report (row["error"]) a message that names the file and
        # the bound that was exceeded.
        raise ParseTimeoutError(f"parse timed out after {timeout:g}s for {document.filename!r}") from exc
