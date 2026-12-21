"""The ``openrag-v1`` adapter passes the remote-parsing conformance suite against the mock Gateway.

The suite runs twice: with a store that signs URLs (the ``url`` source) and
with a file sent with the request (``upload``). Every request the adapter
sends, and every answer the mock gives, is checked against the contract.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from core.models.document import Document, DocumentType
from core.ports.object_store import ObjectInfo
from mock_openrag_v1_gateway import BASE_URL, MockGateway, MockJob
from remote_provider_conformance import BrokenResult, Operation, RemoteProviderConformance
from services.inference.parsers.remote.images import HttpImageFetcher
from services.inference.parsers.remote.openrag_v1 import OpenRagV1Provider, OpenRagV1Settings

PAGES = ["# Annual report\n\n![](img_0)\n\nRevenue grew.", "| Year | Revenue |\n|---|---|\n| 2026 | 12 |", ""]
CONTENT = "\f".join(PAGES).encode()
KEY = "originals/report.pdf"
SIGNED = "https://s3.example/originals/report.pdf?sig=1"


class SigningStore:
    """The part of an S3 upload store the engine uses for a ``url`` source."""

    def __init__(self, data: bytes) -> None:
        self.data = data

    async def presign_get(self, key, ttl_seconds, **_):
        return SIGNED if key == KEY else None

    async def stat(self, key):
        return ObjectInfo(key=key, size=len(self.data), sha256=hashlib.sha256(self.data).hexdigest())

    def open_stream(self, key, byte_range=None):
        @asynccontextmanager
        async def opened():
            async def chunks():
                yield self.data

            yield chunks()

        return opened()


class OpenRagV1Stub:
    """The ``openrag-v1`` adapter wired to the mock Gateway. See ``ProviderStub``."""

    image_hosts = frozenset({"gateway.test"})
    expected_pages = PAGES
    expected_refs = ["![](img_0)"]

    def __init__(self, mode: str) -> None:
        self.mode = mode
        store = SigningStore(CONTENT)

        async def fetch_source(url: str) -> bytes | None:
            return CONTENT if url == SIGNED else None

        self.gateway = MockGateway(fetch_source=fetch_source)
        self.gateway.statuses = ["running", "succeeded"]
        self.provider = OpenRagV1Provider(
            OpenRagV1Settings(base_url=f"{BASE_URL}/v1", parser="marker", token=self.gateway.token),
            transport=self.gateway.transport,
        )
        self.fetch_image = HttpImageFetcher(transport=self.gateway.transport)
        self.object_store = store if mode == "url" else None

    def document(self) -> Document:
        fields: dict[str, Any] = {"id": "doc-1", "filename": "report.pdf", "content_type": DocumentType.PDF}
        if self.mode == "url":
            return Document(**fields, object_key=KEY)
        return Document(**fields, raw_bytes=CONTENT)

    def created(self) -> int:
        return self.gateway.created

    def cancels(self) -> int:
        return sum(job.cancel_requests for job in self.gateway.jobs.values())

    def run_for(self, polls: int) -> None:
        self.gateway.statuses = ["running"] * polls + ["succeeded"]

    def fail_next(self, *, retryable: bool) -> str:
        code = "INTERNAL" if retryable else "PARSE_FAILED"
        self.gateway.fail_next_job(code, retryable=retryable)
        return code

    def busy_next(self, operation: Operation, retry_after: float) -> None:
        self.gateway.inject(operation, 429, code="BUSY", retry_after=retry_after)

    def unavailable_next(self, operation: Operation) -> None:
        self.gateway.inject(operation, 503, code="UNAVAILABLE")

    def lose_next_job(self) -> None:
        def lose(job: MockJob) -> None:
            self.gateway.forget(job.id)
            self.gateway.on_poll = None

        self.gateway.on_poll = lose

    def break_result(self, kind: BrokenResult) -> None:
        def broken(result: dict[str, Any]) -> dict[str, Any]:
            blocks, images = result["text_blocks"], result["images"]
            if kind == "missing_page":
                blocks = blocks[1:]
            elif kind == "ref_twice":
                blocks = [*blocks[:1], {**blocks[1], "text": blocks[1]["text"] + "\n![](img_0)"}, *blocks[2:]]
            elif kind == "foreign_image_host":
                images = [{**image, "url": image["url"].replace("gateway.test", "elsewhere.test")} for image in images]
            return {**result, "text_blocks": blocks, "images": images}

        self.gateway.result_override = broken


class TestOpenRagV1Conformance(RemoteProviderConformance):
    @pytest.fixture(params=["url", "upload"])
    def stub(self, request) -> Iterator[OpenRagV1Stub]:
        stub = OpenRagV1Stub(request.param)
        yield stub
        assert stub.gateway.violations == []
