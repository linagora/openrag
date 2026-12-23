"""The ``openrag-v1`` adapter against a scripted HTTP transport.

What a remote parse does with these answers, end to end through the engine,
is the conformance suite's; this module checks the requests the adapter sends
and how it reads each answer.
"""

from __future__ import annotations

import gzip
import json
import tracemalloc
from collections.abc import Callable
from contextlib import asynccontextmanager
from email.parser import BytesParser
from email.policy import HTTP

import httpx
import pytest
from core.ports.remote_provider import RawResult, RemoteStatus, Source
from core.utils.exceptions import (
    InferenceConnectionError,
    InferenceTimeoutError,
    RemoteInvalidResultError,
    RemoteParseFailedError,
    RemoteProviderBusyError,
)
from core.utils.failure_kind import classify_failure
from services.inference.parsers.remote.images import HttpImageFetcher
from services.inference.parsers.remote.openrag_v1 import OpenRagV1Provider, OpenRagV1Settings

BASE = "http://gateway.test/v1"
MAX = 1024 * 1024
GZIP = {"Content-Encoding": "gzip"}


def provider(handler: Callable[[httpx.Request], httpx.Response], **kw) -> OpenRagV1Provider:
    settings = OpenRagV1Settings(**({"base_url": BASE, "parser": "marker", "token": "secret"} | kw))
    return OpenRagV1Provider(settings, transport=httpx.MockTransport(handler))


class Streamed(httpx.AsyncByteStream):
    """A body sent as it comes off the network: in chunks, and read only once."""

    def __init__(self, *chunks: bytes) -> None:
        self._chunks = chunks

    async def __aiter__(self):
        for chunk in self._chunks:
            yield chunk


def streamed(response: httpx.Response) -> httpx.Response:
    """``response`` as a transport hands it over, not yet read."""
    if isinstance(response.stream, Streamed):
        return response
    return httpx.Response(response.status_code, headers=response.headers, stream=Streamed(response.content))


def recorder(*responses: httpx.Response) -> tuple[list[httpx.Request], Callable[[httpx.Request], httpx.Response]]:
    """A handler answering ``responses`` in turn, the last one repeated, and the requests it saw."""
    seen: list[httpx.Request] = []
    queue = list(responses)

    def handle(request: httpx.Request) -> httpx.Response:
        request.read()
        seen.append(request)
        return streamed(queue.pop(0) if len(queue) > 1 else queue[0])

    return seen, handle


def job(status: str = "queued", *, http_status: int | None = None, **kw) -> httpx.Response:
    """A ``Job``: as ``POST /jobs`` accepts it (202) when ``queued``, as ``GET`` reads it (200) otherwise."""
    body = {"id": "gw-1", "status": status, "parser": "marker", "created_at": "2026-12-21T09:00:00Z"} | kw
    return httpx.Response(http_status or (202 if status == "queued" else 200), json=body)


def error(status: int, code: str = "", message: str = "", **headers: str) -> httpx.Response:
    return httpx.Response(status, json={"code": code, "message": message}, headers=headers)


def url_source(**kw) -> Source:
    return Source(
        **(
            {
                "mode": "url",
                "filename": "report.pdf",
                "mime_type": "application/pdf",
                "size": 2048,
                "sha256": "AB" * 32,
                "url": "https://s3.example/originals/report.pdf?sig=1",
            }
            | kw
        )
    )


def upload_source(
    data: bytes = b"%PDF-1.7 body", filename: str = "report.pdf", *, closed: list[bool] | None = None
) -> Source:
    @asynccontextmanager
    async def opened():
        async def chunks():
            yield data[:4]
            yield data[4:]

        try:
            yield chunks()
        finally:
            if closed is not None:
                closed.append(True)

    return Source(mode="upload", filename=filename, mime_type="application/pdf", open_stream=opened)


def result(**kw) -> dict:
    return {
        "schema_version": 1,
        "page_count": 2,
        "text_blocks": [
            {"text": "# Title\n\n![](img_0)", "page_number": 1, "block_type": "page"},
            {"text": "", "page_number": 2, "block_type": "page"},
        ],
        "images": [
            {"ref": "![](img_0)", "page_number": 1, "mime_type": "image/png", "url": "https://gateway.test/i/0.png"}
        ],
        "metadata": {"parser": "marker", "parser_version": "1.8.2"},
    } | kw


# -- submit -----------------------------------------------------------------


async def test_a_url_source_is_submitted_as_json_with_its_key_and_token():
    seen, handle = recorder(job())

    submitted = await provider(handle).submit(url_source(), None, "job-1:2", max_bytes=MAX)

    request = seen[0]
    assert (request.method, str(request.url)) == ("POST", f"{BASE}/jobs")
    assert request.headers["Idempotency-Key"] == "job-1:2"
    assert request.headers["Authorization"] == "Bearer secret"
    assert json.loads(request.content) == {
        "source": {
            "url": "https://s3.example/originals/report.pdf?sig=1",
            "content_type": "application/pdf",
            "size_bytes": 2048,
            "sha256": "ab" * 32,
        },
        "parser": "marker",
        "options": {},
    }
    assert submitted.remote_id == "gw-1"


async def test_the_model_set_for_the_file_type_is_the_parser_and_an_unknown_hash_is_left_out():
    seen, handle = recorder(httpx.Response(200, json={"id": "gw-1", "status": "running"}))

    await provider(handle).submit(url_source(sha256=None), "docling", "job-1:2", max_bytes=MAX)

    body = json.loads(seen[0].content)
    assert body["parser"] == "docling"
    assert "sha256" not in body["source"]


async def test_an_uploaded_source_is_sent_as_multipart_with_the_file_streamed():
    seen, handle = recorder(job())

    await provider(handle).submit(upload_source(), None, "job-1:2", max_bytes=MAX)

    request = seen[0]
    message = BytesParser(policy=HTTP).parsebytes(
        f"Content-Type: {request.headers['content-type']}\r\n\r\n".encode() + request.content
    )
    parts = {part.get_param("name", header="content-disposition"): part for part in message.iter_parts()}
    assert json.loads(parts["request"].get_content()) == {
        "source": {"content_type": "application/pdf"},
        "parser": "marker",
        "options": {},
    }
    assert parts["file"].get_filename() == "report.pdf"
    assert parts["file"].get_payload(decode=True) == b"%PDF-1.7 body"
    assert request.headers["Idempotency-Key"] == "job-1:2"


async def test_an_uploaded_filename_cannot_add_a_header_or_end_its_quotes():
    seen, handle = recorder(job())

    await provider(handle).submit(upload_source(filename='a"b\r\nX-Evil: 1.pdf'), None, "k", max_bytes=MAX)

    assert b'filename="a%22b%0D%0AX-Evil: 1.pdf"' in seen[0].content
    assert b"\r\nX-Evil" not in seen[0].content


class CutMidUpload(httpx.AsyncBaseTransport):
    """A connection lost once the file's first chunk is sent."""

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        sent = 0
        async for _ in request.stream:
            sent += 1
            if sent == 3:  # the request part, the file part's header, its first chunk
                raise httpx.WriteError("connection reset")
        raise AssertionError("the body ended before the file")


async def test_an_upload_cut_midway_closes_the_source_before_the_outage_is_raised():
    closed: list[bool] = []
    settings = OpenRagV1Settings(base_url=BASE, parser="marker")

    with pytest.raises(InferenceConnectionError):
        await OpenRagV1Provider(settings, transport=CutMidUpload()).submit(
            upload_source(closed=closed), None, "k", max_bytes=MAX
        )

    assert closed == [True]


@pytest.mark.parametrize("remote_id", ["", ".", ".."])
async def test_a_job_id_that_names_no_job_url_is_invalid(remote_id):
    _, handle = recorder(httpx.Response(202, json={"id": remote_id, "status": "queued"}))

    with pytest.raises(RemoteInvalidResultError):
        await provider(handle).submit(url_source(), None, "k", max_bytes=MAX)


# -- what a refusal means ---------------------------------------------------


async def test_a_busy_gateway_says_when_to_ask_again():
    _, handle = recorder(error(429, "BUSY", **{"Retry-After": "7"}))

    with pytest.raises(RemoteProviderBusyError) as raised:
        await provider(handle).submit(url_source(), None, "k", max_bytes=MAX)

    assert raised.value.retry_after == 7.0


@pytest.mark.parametrize(
    "answer",
    [error(503), error(502, "SOURCE_UNREACHABLE"), error(500, "INTERNAL"), httpx.Response(504, text="<html>")],
)
async def test_a_gateway_error_is_an_outage(answer):
    _, handle = recorder(answer)

    with pytest.raises(InferenceConnectionError) as raised:
        await provider(handle).submit(url_source(), None, "k", max_bytes=MAX)

    assert classify_failure(raised.value).error_code == "dependency_unavailable"


@pytest.mark.parametrize(
    ("raised", "expected"),
    [(httpx.ConnectError("refused"), InferenceConnectionError), (httpx.ReadTimeout("slow"), InferenceTimeoutError)],
)
async def test_a_gateway_that_cannot_be_reached_is_an_outage(raised, expected):
    def handle(request):
        raise raised

    with pytest.raises(expected) as caught:
        await provider(handle).status("gw-1")

    assert classify_failure(caught.value).error_code == "dependency_unavailable"


async def test_a_source_mismatch_is_retried_with_the_file_sent_again():
    _, handle = recorder(error(400, "SOURCE_MISMATCH", "size differs"))

    with pytest.raises(RemoteParseFailedError) as raised:
        await provider(handle).submit(url_source(), None, "k", max_bytes=MAX)

    assert (raised.value.provider_code, raised.value.retryable) == ("SOURCE_MISMATCH", True)
    assert classify_failure(raised.value).error_code == "dependency_unavailable"


@pytest.mark.parametrize(
    ("answer", "code"),
    [
        (error(422, "UNKNOWN_PARSER", "no parser 'markr'"), "UNKNOWN_PARSER"),
        (error(413, "TOO_LARGE"), "TOO_LARGE"),
        (httpx.Response(401), "HTTP_401"),
    ],
)
async def test_any_other_refusal_is_the_jobs_own_failure(answer, code):
    _, handle = recorder(answer)

    with pytest.raises(RemoteParseFailedError) as raised:
        await provider(handle).submit(url_source(), None, "k", max_bytes=MAX)

    assert (raised.value.provider_code, raised.value.retryable) == (code, False)
    assert classify_failure(raised.value).error_code == "unexpected"


# -- status -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        (job("queued", http_status=200), RemoteStatus("queued")),
        (job("running", progress={"pages_done": 1, "pages_total": 4}), RemoteStatus("running")),
        (job("succeeded"), RemoteStatus("succeeded")),
        (
            job("failed", error={"code": "TIMEOUT", "message": "too slow", "retryable": True}),
            RemoteStatus("failed", code="TIMEOUT", message="too slow", retryable=True),
        ),
        (
            job("failed", error={"code": "UNSUPPORTED_DOCUMENT", "message": "encrypted", "retryable": False}),
            RemoteStatus("failed", code="UNSUPPORTED_DOCUMENT", message="encrypted", retryable=False),
        ),
        (job("cancelled"), RemoteStatus("gone")),
        (error(404, "NOT_FOUND"), RemoteStatus("gone")),
    ],
)
async def test_a_job_status_is_read_as_the_port_states_it(answer, expected):
    seen, handle = recorder(answer)

    assert await provider(handle).status("gw-1") == expected
    assert (seen[0].method, str(seen[0].url)) == ("GET", f"{BASE}/jobs/gw-1")


async def test_a_remote_id_is_one_path_segment():
    seen, handle = recorder(job("running"))

    await provider(handle).status("../parsers?x=1")

    assert seen[0].url.raw_path == b"/v1/jobs/..%2Fparsers%3Fx%3D1"


async def test_an_unknown_status_is_invalid():
    _, handle = recorder(job("paused"))

    with pytest.raises(RemoteInvalidResultError):
        await provider(handle).status("gw-1")


# -- result -----------------------------------------------------------------


async def test_a_result_is_fetched_whole_and_mapped_onto_pages_and_images():
    body = json.dumps(result()).encode()
    seen, handle = recorder(httpx.Response(200, content=body))
    gateway = provider(handle)

    raw = await gateway.fetch_result("gw-1", max_bytes=MAX)
    output = gateway.normalize(raw)

    assert str(seen[0].url) == f"{BASE}/jobs/gw-1/result"
    assert raw.size == len(body)
    assert [(page.page_number, page.text) for page in output.pages] == [(1, "# Title\n\n![](img_0)"), (2, "")]
    assert [(image.ref, image.page_number, image.url) for image in output.images] == [
        ("![](img_0)", 1, "https://gateway.test/i/0.png")
    ]
    assert output.page_count == 2


@pytest.mark.parametrize("status", [404, 410])
async def test_a_result_past_its_retention_is_retried_and_keeps_the_remote_job(status):
    _, handle = recorder(error(status, "GONE"))

    with pytest.raises(RemoteParseFailedError) as raised:
        await provider(handle).fetch_result("gw-1", max_bytes=MAX)

    assert (raised.value.provider_code, raised.value.retryable) == ("RESULT_GONE", True)


async def test_a_result_over_the_cap_is_refused_before_it_is_read_whole():
    big = json.dumps(result(metadata={"pad": "x" * 5000}))
    _, handle = recorder(httpx.Response(200, content=big.encode()))

    with pytest.raises(RemoteInvalidResultError):
        await provider(handle).fetch_result("gw-1", max_bytes=1000)


async def test_a_plain_result_past_the_cap_is_refused_without_copying_the_whole_chunk():
    # No Content-Length to refuse it by: only the chunk itself says it is too long.
    _, handle = recorder(httpx.Response(200, stream=Streamed(b"0" * (16 << 20))))
    gateway = provider(handle)
    tracemalloc.start()
    try:
        with pytest.raises(RemoteInvalidResultError, match="over 1000 bytes"):
            await gateway.fetch_result("gw-1", max_bytes=1000)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 4 << 20


async def test_a_gzip_result_is_read_and_one_that_inflates_past_the_cap_is_refused():
    data = result()
    _, handle = recorder(httpx.Response(200, stream=Streamed(gzip.compress(json.dumps(data).encode())), headers=GZIP))
    assert (await provider(handle).fetch_result("gw-1", max_bytes=MAX)).data == data

    # 64 MiB of zeros in 64 KiB of gzip: refused without inflating it all.
    bomb = gzip.compress(b"0" * (64 << 20))
    _, handle = recorder(httpx.Response(200, stream=Streamed(bomb[:20], bomb[20:]), headers=GZIP))
    tracemalloc.start()
    try:
        with pytest.raises(RemoteInvalidResultError, match="over 1000 bytes"):
            await provider(handle).fetch_result("gw-1", max_bytes=1000)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 4 << 20


async def test_a_gzip_result_longer_than_the_cap_only_while_compressed_is_read():
    body = json.dumps(result()).encode()
    packed = gzip.compress(body, compresslevel=0)
    assert len(packed) > len(body)
    headers = GZIP | {"Content-Length": str(len(packed))}
    _, handle = recorder(httpx.Response(200, stream=Streamed(packed), headers=headers))

    assert (await provider(handle).fetch_result("gw-1", max_bytes=len(body))).data == result()


WHOLE = gzip.compress(json.dumps(result()).encode())


@pytest.mark.parametrize(
    ("chunks", "why"),
    [
        ([WHOLE, gzip.compress(b"more")], "after its gzip body"),
        ([WHOLE + b"padding"], "after its gzip body"),
        ([WHOLE[:-10]], "cut short"),
    ],
    ids=["second member", "trailing bytes", "truncated"],
)
async def test_a_gzip_result_that_is_not_one_whole_member_is_invalid(chunks, why):
    _, handle = recorder(httpx.Response(200, stream=Streamed(*chunks), headers=GZIP))

    with pytest.raises(RemoteInvalidResultError, match=why):
        await provider(handle).fetch_result("gw-1", max_bytes=MAX)


async def test_an_empty_answer_marked_gzip_is_read_as_empty():
    _, handle = recorder(httpx.Response(204, headers=GZIP))

    await provider(handle).cancel("gw-1")


async def test_a_result_in_an_encoding_not_asked_for_is_invalid():
    seen, handle = recorder(httpx.Response(200, content=b"...", headers={"Content-Encoding": "br"}))

    with pytest.raises(RemoteInvalidResultError, match="'br'"):
        await provider(handle).fetch_result("gw-1", max_bytes=MAX)
    assert seen[0].headers["accept-encoding"] == "gzip"


async def test_an_answer_over_its_cap_is_invalid_and_a_refusal_over_it_keeps_its_status():
    huge = b"x" * (2 << 20)
    _, handle = recorder(job("running", pad=huge.decode()))
    with pytest.raises(RemoteInvalidResultError, match="over"):
        await provider(handle).status("gw-1")

    _, handle = recorder(httpx.Response(503, content=huge))
    with pytest.raises(InferenceConnectionError):
        await provider(handle).status("gw-1")

    _, handle = recorder(httpx.Response(403, content=huge))
    with pytest.raises(RemoteParseFailedError) as raised:
        await provider(handle).fetch_result("gw-1", max_bytes=MAX)
    assert raised.value.provider_code == "HTTP_403"

    # Past the contract's 1 MiB, padding included, the code is not read either.
    padded = json.dumps({"code": "SOURCE_MISMATCH", "message": "size differs"}).encode() + b" " * (1 << 20)
    _, handle = recorder(httpx.Response(400, content=padded))
    with pytest.raises(RemoteParseFailedError) as raised:
        await provider(handle).submit(url_source(), None, "k", max_bytes=MAX)
    assert (raised.value.provider_code, raised.value.retryable) == ("HTTP_400", False)


async def test_a_result_that_is_not_json_is_invalid():
    _, handle = recorder(httpx.Response(200, text="<html>oops</html>"))

    with pytest.raises(RemoteInvalidResultError):
        await provider(handle).fetch_result("gw-1", max_bytes=MAX)


@pytest.mark.parametrize(
    "data",
    [
        result(schema_version=2),
        {k: v for k, v in result().items() if k != "text_blocks"},
        result(text_blocks=[{"text": "x", "page_number": 1, "block_type": "paragraph"}]),
        result(images=[{"ref": "![](img_0)", "page_number": 1, "mime_type": "image/png"}]),
        result(images=[{**result()["images"][0], "url": "http://gateway.test/i/0.png?sig=1"}]),
        ["not", "an", "object"],
    ],
)
def test_a_result_breaking_the_schema_is_invalid(data):
    with pytest.raises(RemoteInvalidResultError):
        provider(lambda request: httpx.Response(500)).normalize(RawResult(data=data))


# -- cancel and parsers -----------------------------------------------------


@pytest.mark.parametrize("status", [204, 404])
async def test_cancel_is_done_for_a_job_cancelled_or_unknown(status):
    seen, handle = recorder(httpx.Response(status))

    await provider(handle).cancel("gw-1")

    assert (seen[0].method, str(seen[0].url)) == ("DELETE", f"{BASE}/jobs/gw-1")


async def test_a_cancel_the_gateway_refuses_raises():
    _, handle = recorder(error(503))

    with pytest.raises(InferenceConnectionError):
        await provider(handle).cancel("gw-1")


async def test_the_parsers_listed_name_the_file_types_they_take():
    listed = {
        "parsers": [
            {
                "name": "marker",
                "version": "1.8.2",
                "content_types": ["application/pdf"],
                "max_bytes": 1,
                "max_pages": 1,
                "options": {},
            },
            {
                "name": "office",
                "content_types": ["application/vnd.openxmlformats-officedocument.wordprocessingml.document"],
            },
            {"name": "odd", "content_types": ["application/x-unknown"]},
        ]
    }
    _, handle = recorder(httpx.Response(200, json=listed))

    models = await provider(handle).models()

    assert [(model.name, model.file_types) for model in models] == [
        ("marker", frozenset({"pdf"})),
        ("office", frozenset({"docx"})),
        ("odd", frozenset()),
    ]


@pytest.mark.parametrize(
    "kw", [{"base_url": "gateway.test/v1"}, {"base_url": "ftp://gateway.test/v1"}, {"parser": " "}, {"timeout_s": 0}]
)
def test_settings_refuse_what_cannot_work(kw):
    with pytest.raises(ValueError):
        OpenRagV1Settings(**({"base_url": BASE, "parser": "marker"} | kw))


async def test_no_token_sends_no_authorization():
    seen, handle = recorder(job("running"))

    await provider(handle, token=None).status("gw-1")

    assert "authorization" not in seen[0].headers


# -- the image fetcher ------------------------------------------------------


def fetcher(*responses: httpx.Response) -> tuple[list[httpx.Request], HttpImageFetcher]:
    seen, handle = recorder(*responses)
    return seen, HttpImageFetcher(transport=httpx.MockTransport(handle))


async def test_an_image_is_downloaded_with_its_served_type_and_no_credentials():
    seen, fetch = fetcher(httpx.Response(200, content=b"\x89PNG", headers={"Content-Type": "image/png; q=1"}))

    assert await fetch("http://gateway.test/i/0.png?sig=1", max_bytes=MAX) == (b"\x89PNG", "image/png")
    assert "authorization" not in seen[0].headers


async def test_an_image_url_with_credentials_is_refused_unsent():
    seen, fetch = fetcher(httpx.Response(200, content=b"\x89PNG"))

    with pytest.raises(RemoteInvalidResultError, match="credentials"):
        await fetch("http://user:pass@gateway.test/i/0.png", max_bytes=MAX)
    assert seen == []


async def test_a_cookie_an_image_host_sets_is_never_sent_back():
    seen, fetch = fetcher(httpx.Response(200, content=b"\x89PNG", headers={"Set-Cookie": "session=abc; Path=/"}))

    await fetch("http://gateway.test/i/0.png", max_bytes=MAX)
    await fetch("http://gateway.test/i/1.png", max_bytes=MAX)

    assert "cookie" not in seen[1].headers


async def test_an_image_over_the_cap_is_invalid():
    _, fetch = fetcher(httpx.Response(200, content=b"x" * 100))

    with pytest.raises(RemoteInvalidResultError):
        await fetch("http://gateway.test/i/0.png", max_bytes=10)


async def test_an_image_redirect_is_not_followed():
    seen, fetch = fetcher(httpx.Response(302, headers={"Location": "http://169.254.169.254/"}))

    with pytest.raises(RemoteInvalidResultError):
        await fetch("http://gateway.test/i/0.png", max_bytes=MAX)

    assert [str(request.url) for request in seen] == ["http://gateway.test/i/0.png"]


@pytest.mark.parametrize(("status", "expected"), [(503, InferenceConnectionError), (403, RemoteInvalidResultError)])
async def test_an_image_the_host_refuses(status, expected):
    _, fetch = fetcher(httpx.Response(status))

    with pytest.raises(expected):
        await fetch("http://gateway.test/i/0.png", max_bytes=MAX)
