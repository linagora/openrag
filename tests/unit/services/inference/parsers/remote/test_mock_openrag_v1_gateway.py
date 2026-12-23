"""The mock ``openrag-v1`` Gateway: it keeps the contract, and the adapter speaks it.

The mock checks every request it gets and every answer it gives against the
OpenAPI file, so these tests also check that the adapter's requests keep it.
"""

from __future__ import annotations

import hashlib
import json
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
from core.ports.remote_provider import RemoteStatus, Source
from core.utils.exceptions import InferenceConnectionError, RemoteParseFailedError, RemoteProviderBusyError
from jsonschema import Draft202012Validator
from mock_openrag_v1_gateway import BASE_URL, PNG, MockGateway, MockParser, contract, contract_errors
from services.inference.parsers.remote.images import HttpImageFetcher
from services.inference.parsers.remote.openrag_v1 import OpenRagV1Provider, OpenRagV1Settings

DOCUMENT = b"# Report\n\n![](img_0)\fPage two\f"
SOURCE_URL = "https://s3.example/originals/report.pdf?sig=1"
MAX = 1024 * 1024


@pytest.fixture
def stored() -> dict[str, bytes]:
    return {SOURCE_URL: DOCUMENT}


@pytest.fixture
def gateway(stored) -> MockGateway:
    async def fetch(url: str) -> bytes | None:
        return stored.get(url)

    return MockGateway(fetch_source=fetch)


def adapter(gateway: MockGateway, **kw) -> OpenRagV1Provider:
    settings = {"base_url": f"{BASE_URL}/v1", "parser": "marker", "token": gateway.token} | kw
    return OpenRagV1Provider(OpenRagV1Settings(**settings), transport=gateway.transport)


def url_source(data: bytes = DOCUMENT, **kw) -> Source:
    defaults: dict[str, Any] = {
        "mode": "url",
        "filename": "report.pdf",
        "mime_type": "application/pdf",
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "url": SOURCE_URL,
    }
    return Source(**(defaults | kw))


def upload_source(data: bytes = DOCUMENT) -> Source:
    @asynccontextmanager
    async def opened():
        async def chunks():
            yield data

        yield chunks()

    return Source(mode="upload", filename="report.pdf", mime_type="application/pdf", open_stream=opened)


# -- the contract file --------------------------------------------------------


def test_every_schema_of_the_contract_is_valid_and_every_ref_resolves():
    document = contract()
    for schema in document["components"]["schemas"].values():
        Draft202012Validator.check_schema(schema)

    def refs(node: Any):
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "$ref":
                    yield value
                else:
                    yield from refs(value)
        elif isinstance(node, list):
            for value in node:
                yield from refs(value)

    for ref in refs(document):
        target: Any = document
        for part in ref.removeprefix("#/").split("/"):
            target = target[part]


def test_the_validator_rejects_what_breaks_the_contract():
    assert (
        contract_errors("Job", {"id": "gw-1", "status": "queued", "parser": "m", "created_at": "2026-12-21T09:00:00Z"})
        == []
    )
    assert contract_errors("Job", {"status": "queued", "parser": "m", "created_at": "2026-12-21T09:00:00Z"})
    assert contract_errors(
        "Job", {"id": "gw-1", "status": "paused", "parser": "m", "created_at": "2026-12-21T09:00:00Z"}
    )
    assert contract_errors("Job", {"id": "..", "status": "queued", "parser": "m", "created_at": "2026-12-21T09:00:00Z"})
    assert contract_errors("JobRequest", {"source": {"url": SOURCE_URL, "content_type": "a/b"}, "parser": "m"})
    image = {"ref": "![](img_0)", "page_number": 1, "mime_type": "image/png", "url": "https://gateway.test/0.png"}
    assert contract_errors("Image", image) == []
    assert contract_errors("Image", image | {"url": "http://gateway.test/0.png"})
    assert contract_errors("Error", {"code": "SOURCE_MISMATCH", "message": "x" * 1001})


# -- a parse, start to end ----------------------------------------------------


@pytest.mark.parametrize("source", [url_source(), upload_source()], ids=["url", "upload"])
async def test_a_file_is_submitted_polled_and_its_result_fetched(gateway, source):
    provider = adapter(gateway)

    submitted = await provider.submit(source, None, "job-1:1", max_bytes=MAX)
    polled = [await provider.status(submitted.remote_id), await provider.status(submitted.remote_id)]
    output = provider.normalize(await provider.fetch_result(submitted.remote_id, max_bytes=MAX))

    assert polled == [RemoteStatus("running"), RemoteStatus("succeeded")]
    assert [(page.page_number, page.text) for page in output.pages] == [
        (1, "# Report\n\n![](img_0)"),
        (2, "Page two"),
        (3, ""),
    ]
    assert [(image.ref, image.page_number) for image in output.images] == [("![](img_0)", 1)]
    fetch = HttpImageFetcher(transport=gateway.transport)
    assert await fetch(output.images[0].url, max_bytes=MAX) == (PNG, "image/png")
    assert gateway.violations == []


async def test_the_parsers_are_listed():
    gateway = MockGateway(parsers=[MockParser(), MockParser(name="docling", content_types=["application/pdf"])])

    models = await adapter(gateway).models()

    assert [(model.name, model.file_types) for model in models] == [
        ("marker", frozenset({"pdf"})),
        ("docling", frozenset({"pdf"})),
    ]


# -- idempotency --------------------------------------------------------------


@pytest.mark.parametrize("source", [url_source(), upload_source()], ids=["url", "upload"])
async def test_the_same_key_and_body_give_the_first_job_back(gateway, source):
    provider = adapter(gateway)

    first = await provider.submit(source, None, "job-1:1", max_bytes=MAX)
    again = await provider.submit(source, None, "job-1:1", max_bytes=MAX)

    assert first == again
    assert gateway.created == 1


async def test_the_same_key_with_another_body_is_refused(gateway):
    provider = adapter(gateway)
    await provider.submit(url_source(), None, "job-1:1", max_bytes=MAX)

    with pytest.raises(RemoteParseFailedError) as raised:
        await provider.submit(upload_source(), None, "job-1:1", max_bytes=MAX)

    assert raised.value.provider_code == "IDEMPOTENCY_KEY_REUSED"


# -- refusals -----------------------------------------------------------------


async def test_a_request_breaking_the_contract_is_refused_and_recorded(gateway):
    async with httpx.AsyncClient(transport=gateway.transport, base_url=BASE_URL) as client:
        response = await client.post(
            "/v1/jobs",
            json={"source": {"url": SOURCE_URL, "content_type": "application/pdf"}},
            headers={"Authorization": f"Bearer {gateway.token}", "Idempotency-Key": "k"},
        )

    assert (response.status_code, response.json()["code"]) == (400, "CONTRACT_VIOLATION")
    assert len(gateway.violations) == 1


@pytest.mark.parametrize("extra", ["note", "request"])
async def test_a_multipart_submission_with_another_part_breaks_the_contract(gateway, extra):
    request = json.dumps({"source": {"content_type": "application/pdf"}, "parser": "marker"})
    async with httpx.AsyncClient(transport=gateway.transport, base_url=BASE_URL) as client:
        response = await client.post(
            "/v1/jobs",
            files=[("request", (None, request)), ("file", ("report.pdf", DOCUMENT)), (extra, (None, request))],
            headers={"Authorization": f"Bearer {gateway.token}", "Idempotency-Key": "k"},
        )

    assert (response.status_code, response.json()["code"]) == (400, "CONTRACT_VIOLATION")
    assert gateway.created == 0


@pytest.mark.parametrize(
    ("source", "settings", "code", "retryable"),
    [
        (url_source(size=1), {}, "SOURCE_MISMATCH", True),
        (url_source(sha256="0" * 64), {}, "SOURCE_MISMATCH", True),
        (url_source(), {"parser": "markr"}, "UNKNOWN_PARSER", False),
        (url_source(), {"token": "wrong"}, "UNAUTHORIZED", False),
    ],
)
async def test_a_submission_the_gateway_refuses(gateway, source, settings, code, retryable):
    with pytest.raises(RemoteParseFailedError) as raised:
        await adapter(gateway, **settings).submit(source, None, "k", max_bytes=MAX)

    assert (raised.value.provider_code, raised.value.retryable) == (code, retryable)
    assert gateway.created == 0


async def test_a_file_over_the_parsers_limit_is_refused():
    gateway = MockGateway(parsers=[MockParser(max_bytes=4)])

    with pytest.raises(RemoteParseFailedError) as raised:
        await adapter(gateway).submit(upload_source(), None, "k", max_bytes=MAX)

    assert raised.value.provider_code == "TOO_LARGE"


async def test_a_source_url_the_gateway_cannot_read_is_an_outage(gateway, stored):
    stored.clear()

    with pytest.raises(InferenceConnectionError):
        await adapter(gateway).submit(url_source(), None, "k", max_bytes=MAX)


async def test_injected_refusals_come_first_then_the_gateway_answers(gateway):
    provider = adapter(gateway)
    gateway.inject("submit", 429, retry_after=3)
    gateway.inject("status", 503)

    with pytest.raises(RemoteProviderBusyError) as busy:
        await provider.submit(url_source(), None, "k", max_bytes=MAX)
    submitted = await provider.submit(url_source(), None, "k", max_bytes=MAX)
    with pytest.raises(InferenceConnectionError):
        await provider.status(submitted.remote_id)

    assert busy.value.retry_after == 3.0
    assert await provider.status(submitted.remote_id) == RemoteStatus("running")


# -- a job's end --------------------------------------------------------------


async def test_a_job_failed_by_the_parser_says_why(gateway):
    provider = adapter(gateway)
    gateway.fail_next_job("TOO_MANY_PAGES", retryable=False, message="Over 2000 pages.")
    submitted = await provider.submit(url_source(), None, "k", max_bytes=MAX)

    await provider.status(submitted.remote_id)

    assert await provider.status(submitted.remote_id) == RemoteStatus(
        "failed", code="TOO_MANY_PAGES", message="Over 2000 pages.", retryable=False
    )


async def test_a_cancel_stops_a_running_job_and_leaves_a_finished_one(gateway):
    provider = adapter(gateway)
    running = await provider.submit(url_source(), None, "k1", max_bytes=MAX)
    finished = await provider.submit(upload_source(), None, "k2", max_bytes=MAX)
    for _ in range(2):
        await provider.status(finished.remote_id)

    await provider.cancel(running.remote_id)
    await provider.cancel(finished.remote_id)

    assert gateway.jobs[running.remote_id].status == "cancelled"
    assert gateway.jobs[finished.remote_id].status == "succeeded"
    await provider.cancel("gw-unknown")


async def test_a_job_past_its_retention_or_cancelled_by_another_hand_is_gone(gateway):
    provider = adapter(gateway)
    forgotten = await provider.submit(url_source(), None, "k1", max_bytes=MAX)
    for _ in range(2):
        await provider.status(forgotten.remote_id)
    cancelled = await provider.submit(upload_source(), None, "k2", max_bytes=MAX)

    gateway.forget(forgotten.remote_id)
    gateway.cancel_externally(cancelled.remote_id)

    assert await provider.status(forgotten.remote_id) == RemoteStatus("gone")
    assert await provider.status(cancelled.remote_id) == RemoteStatus("gone")
    with pytest.raises(RemoteParseFailedError) as raised:
        await provider.fetch_result(forgotten.remote_id, max_bytes=MAX)
    assert raised.value.provider_code == "RESULT_GONE"


async def test_a_result_override_is_served_as_it_is(gateway):
    provider = adapter(gateway)
    gateway.result_override = lambda result: result | {"schema_version": 2}
    submitted = await provider.submit(url_source(), None, "k", max_bytes=MAX)
    for _ in range(2):
        await provider.status(submitted.remote_id)

    raw = await provider.fetch_result(submitted.remote_id, max_bytes=MAX)

    assert raw.data["schema_version"] == 2
