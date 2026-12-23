"""The ``openrag-v1`` provider: OpenRAG's own remote-parsing contract.

The contract is ``docs/remote-parsing/openrag-v1.openapi.yaml``: ``POST
/v1/jobs`` with the file (a presigned URL, or the file itself as multipart)
and an ``Idempotency-Key``, ``GET /v1/jobs/{id}`` polled, ``GET
/v1/jobs/{id}/result``, ``DELETE /v1/jobs/{id}`` to cancel, ``GET /v1/parsers``.
It is for a Gateway that has no API of its own yet; one that has gets its own
adapter.

What an answer means for the job (D39):

- ``429``: busy, ``RemoteProviderBusyError`` with its ``Retry-After``.
- a ``5xx``, a timeout, a service that can't be reached: an outage, retried
  later without charging the file. That includes ``502 SOURCE_UNREACHABLE``,
  where the next attempt sends a fresh URL.
- ``404`` on a job, and a job ``cancelled`` that OpenRAG didn't cancel: the
  Gateway lost it (``gone``), and the file is submitted again.
- ``404`` or ``410`` on a result: a retryable failure that keeps the stored
  job, whose next poll then finds it gone.
- ``400 SOURCE_MISMATCH``: a retryable failure, since the next attempt sends
  the file again. Any other ``4xx`` (a bad token, an unknown parser, a file
  over the parser's limits): the job's own failure, with the Gateway's code.
"""

from __future__ import annotations

import json
import mimetypes
import secrets
from collections.abc import AsyncIterator, Generator
from dataclasses import dataclass
from typing import Any, Literal, NoReturn
from urllib.parse import quote, urlsplit

import httpx
from core.models.document import Document
from core.ports.remote_provider import (
    RawResult,
    RemoteImage,
    RemoteModel,
    RemoteOutput,
    RemotePage,
    RemoteProvider,
    RemoteStatus,
    Source,
    SourceMode,
    Submitted,
)
from core.utils.exceptions import (
    InferenceConnectionError,
    InferenceTimeoutError,
    RemoteInvalidResultError,
    RemoteParseFailedError,
    RemoteProviderBusyError,
)
from pydantic import BaseModel, ConfigDict, ValidationError
from services.inference.parsers.remote._http import ACCEPT_ENCODING, read_capped, retry_after, transport_errors

NAME = "openrag-v1"
SCHEMA_VERSION = 1

#: A ``400`` the next attempt can heal: it sends the file again.
_RETRYABLE_REQUEST_CODES = frozenset({"SOURCE_MISMATCH"})
_MESSAGE_CHARS = 300
#: Job ids the contract forbids: in a path, a dot segment names another endpoint, even percent-encoded.
_UNUSABLE_IDS = frozenset({"", ".", ".."})
#: The contract's limit, decoded, for any answer but the result: a job, an error, the parser list.
_ANSWER_BYTES = 1 << 20


@dataclass(frozen=True, slots=True)
class OpenRagV1Settings:
    """How to reach one Gateway.

    ``base_url`` ends with the contract's ``/v1``. ``parser`` is the one used
    for a file type no model is set for. ``token`` is sent as a bearer token.
    ``upload_timeout_s`` bounds a submission that carries the file itself.
    """

    base_url: str
    parser: str
    token: str | None = None
    timeout_s: float = 30.0
    upload_timeout_s: float = 600.0

    def __post_init__(self) -> None:
        parts = urlsplit(self.base_url)
        if parts.scheme not in {"http", "https"} or not parts.hostname:
            raise ValueError(f"The openrag-v1 base_url must be an http(s) URL, not {self.base_url!r}.")
        if not self.parser.strip():
            raise ValueError("The openrag-v1 provider needs a default parser.")
        if self.timeout_s <= 0 or self.upload_timeout_s <= 0:
            raise ValueError("The openrag-v1 timeouts must be positive.")


class _Bearer(httpx.Auth):
    def __init__(self, token: str) -> None:
        self._header = f"Bearer {token}"

    def auth_flow(self, request: httpx.Request) -> Generator[httpx.Request, httpx.Response, None]:
        request.headers["Authorization"] = self._header
        yield request


# -- the contract's answers, as far as this adapter reads them ----------------


class _Lenient(BaseModel):
    # A field the contract adds later is no reason to refuse an answer.
    model_config = ConfigDict(extra="ignore")


class _JobError(_Lenient):
    code: str
    message: str = ""
    retryable: bool = False


class _Job(_Lenient):
    id: str
    status: str
    error: _JobError | None = None


class _TextBlock(_Lenient):
    text: str
    page_number: int
    block_type: Literal["page"]


class _Image(_Lenient):
    ref: str
    page_number: int | None = None
    mime_type: str
    url: str


class _Result(_Lenient):
    schema_version: int
    page_count: int
    text_blocks: list[_TextBlock]
    images: list[_Image]
    metadata: dict[str, Any]


class _Parser(_Lenient):
    name: str
    content_types: list[str] = []


class _ParserList(_Lenient):
    parsers: list[_Parser]


class OpenRagV1Provider(RemoteProvider):
    """The ``openrag-v1`` contract over ``httpx``. See the module docstring."""

    name = NAME
    kind = "async"
    source_modes: frozenset[SourceMode] = frozenset({"url", "upload"})

    def __init__(self, settings: OpenRagV1Settings, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._settings = settings
        self._client = httpx.AsyncClient(
            base_url=settings.base_url,
            auth=_Bearer(settings.token) if settings.token else None,
            timeout=settings.timeout_s,
            follow_redirects=False,
            headers=ACCEPT_ENCODING,
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    # -- the port -----------------------------------------------------------

    async def submit(self, source: Source, model: str | None, idempotency_key: str, *, max_bytes: int) -> Submitted:
        request: dict[str, Any] = {
            "source": self._source(source),
            "parser": model or self._settings.parser,
            "options": {},
        }
        headers = {"Idempotency-Key": idempotency_key}
        if source.mode == "url":
            response, body = await self._send(
                self._client.build_request("POST", "jobs", json=request, headers=headers), "submit"
            )
        elif source.mode == "upload":
            boundary = secrets.token_hex(16)
            parts = _multipart(boundary, request, source)
            try:
                call = self._client.build_request(
                    "POST",
                    "jobs",
                    content=parts,
                    headers=headers | {"Content-Type": f"multipart/form-data; boundary={boundary}"},
                    timeout=self._settings.upload_timeout_s,
                )
                response, body = await self._send(call, "submit")
            finally:
                # A send that failed midway leaves the source open until then.
                await parts.aclose()
        else:
            raise RemoteInvalidResultError(f"{NAME} takes no {source.mode!r} source.")
        if response.status_code not in (200, 202):
            self._raise_for(response, body, "submit")
        job = self._model(_Job, body, "submission")
        if job.id in _UNUSABLE_IDS:
            raise RemoteInvalidResultError(f"{NAME} accepted a job with an unusable id, {job.id!r}.")
        return Submitted(remote_id=job.id)

    async def status(self, remote_id: str) -> RemoteStatus:
        response, body = await self._send(self._client.build_request("GET", _job_path(remote_id)), "status")
        if response.status_code == 404:
            return RemoteStatus("gone")
        if response.status_code != 200:
            self._raise_for(response, body, "status")
        job = self._model(_Job, body, "job")
        if job.status in ("queued", "running", "succeeded"):
            return RemoteStatus(job.status)  # type: ignore[arg-type]
        if job.status == "cancelled":
            # OpenRAG stops polling a job once it cancels it: another hand did.
            return RemoteStatus("gone")
        if job.status == "failed":
            if job.error is None:
                return RemoteStatus("failed", message="no error given")
            return RemoteStatus(
                "failed", code=job.error.code, message=job.error.message[:_MESSAGE_CHARS], retryable=job.error.retryable
            )
        raise RemoteInvalidResultError(f"{NAME} answered an unknown job status {job.status[:40]!r}.")

    async def fetch_result(self, remote_id: str, *, max_bytes: int) -> RawResult:
        what = f"The result of {NAME}"
        call = self._client.build_request("GET", f"{_job_path(remote_id)}/result")
        with transport_errors(NAME):
            response = await self._client.send(call, stream=True)
            try:
                if response.status_code in (404, 410):
                    raise RemoteParseFailedError(
                        f"{NAME} no longer holds the result of {remote_id!r} (HTTP {response.status_code}).",
                        provider_code="RESULT_GONE",
                        retryable=True,
                    )
                if response.status_code != 200:
                    self._raise_for(response, await _error_answer(response, "result"), "result")
                body = await read_capped(response, max_bytes, what)
            finally:
                await response.aclose()
        try:
            data = json.loads(body)
        except ValueError as exc:
            raise RemoteInvalidResultError(f"{what} is not JSON.") from exc
        return RawResult(data=data, size=len(body))

    async def cancel(self, remote_id: str) -> None:
        response, body = await self._send(self._client.build_request("DELETE", _job_path(remote_id)), "cancel")
        if response.status_code not in (200, 202, 204, 404):
            self._raise_for(response, body, "cancel")

    def normalize(self, raw: RawResult) -> RemoteOutput:
        try:
            result = _Result.model_validate(raw.data)
        except ValidationError as exc:
            raise RemoteInvalidResultError(f"The result of {NAME} breaks its schema: {_first_error(exc)}") from exc
        if result.schema_version != SCHEMA_VERSION:
            raise RemoteInvalidResultError(
                f"The result of {NAME} is schema_version {result.schema_version}, not {SCHEMA_VERSION}."
            )
        for image in result.images:
            # The contract's rule: over plain HTTP, the URL's signature travels in clear.
            if not image.url.lower().startswith("https://"):
                raise RemoteInvalidResultError(
                    f"{NAME} returned an image URL that is not HTTPS, for {image.ref[:80]!r}."
                )
        return RemoteOutput(
            pages=[RemotePage(page_number=block.page_number, text=block.text) for block in result.text_blocks],
            images=[
                RemoteImage(ref=image.ref, page_number=image.page_number, url=image.url, mime_type=image.mime_type)
                for image in result.images
            ],
            page_count=result.page_count,
            metadata=result.metadata,
        )

    async def models(self) -> list[RemoteModel] | None:
        response, body = await self._send(self._client.build_request("GET", "parsers"), "parsers")
        if response.status_code != 200:
            self._raise_for(response, body, "parsers")
        listed = self._model(_ParserList, body, "parser list")
        return [
            RemoteModel(name=parser.name, file_types=frozenset(_file_types(parser.content_types)))
            for parser in listed.parsers
        ]

    # -- HTTP ---------------------------------------------------------------

    def _source(self, source: Source) -> dict[str, Any]:
        fields: dict[str, Any] = {"content_type": source.mime_type or "application/octet-stream"}
        if source.mode == "url":
            fields["url"] = source.url
        if source.size is not None:
            fields["size_bytes"] = source.size
        if source.sha256:
            fields["sha256"] = source.sha256.lower()
        return fields

    async def _send(self, request: httpx.Request, operation: str) -> tuple[httpx.Response, bytes]:
        """The answer and its body, read no further than :data:`_ANSWER_BYTES`."""
        with transport_errors(f"{NAME} ({operation})"):
            response = await self._client.send(request, stream=True)
            try:
                if response.is_success:
                    body = await read_capped(response, _ANSWER_BYTES, f"The {operation} answer of {NAME}")
                else:
                    body = await _error_answer(response, operation)
            finally:
                await response.aclose()
        return response, body

    def _model[M: BaseModel](self, model: type[M], body: bytes, what: str) -> M:
        try:
            return model.model_validate_json(body)
        except ValidationError as exc:
            raise RemoteInvalidResultError(f"{NAME} answered a {what} it can't read: {_first_error(exc)}") from exc

    def _raise_for(self, response: httpx.Response, body: bytes, operation: str) -> NoReturn:
        status = response.status_code
        code, message = _error_body(body)
        described = f"{NAME} refused {operation}: HTTP {status}" + (f" {code}" if code else "")
        if message:
            described += f": {message}"
        if status == 429:
            raise RemoteProviderBusyError(described, retry_after=retry_after(response))
        if status == 408:
            raise InferenceTimeoutError(described)
        if status >= 500:
            raise InferenceConnectionError(described)
        raise RemoteParseFailedError(
            described,
            provider_code=code or f"HTTP_{status}",
            retryable=status == 400 and code in _RETRYABLE_REQUEST_CODES,
        )


def _job_path(remote_id: str) -> str:
    return f"jobs/{quote(remote_id, safe='')}"


async def _error_answer(response: httpx.Response, operation: str) -> bytes:
    """A refusal's body, or none past :data:`_ANSWER_BYTES`: its status says enough."""
    try:
        return await read_capped(response, _ANSWER_BYTES, f"The {operation} refusal of {NAME}")
    except RemoteInvalidResultError:
        return b""


def _error_body(body: bytes) -> tuple[str | None, str]:
    """The contract's ``{"code", "message"}``, as far as the answer has one."""
    try:
        parsed = json.loads(body)
    except ValueError:
        return None, body[: _MESSAGE_CHARS * 4].decode("utf-8", "replace")[:_MESSAGE_CHARS]
    if not isinstance(parsed, dict):
        return None, ""
    code = parsed.get("code")
    message = parsed.get("message")
    return (
        code[:80] if isinstance(code, str) and code else None,
        message[:_MESSAGE_CHARS] if isinstance(message, str) else "",
    )


def _first_error(exc: ValidationError) -> str:
    error = exc.errors()[0]
    location = ".".join(str(part) for part in error["loc"]) or "body"
    return f"{location}: {error['msg']}"


def _file_types(content_types: list[str]) -> set[str]:
    types: set[str] = set()
    for content_type in content_types:
        for extension in mimetypes.guess_all_extensions(content_type.split(";", 1)[0].strip().lower()):
            document_type = Document.type_for_extension(extension)
            if document_type is not None:
                types.add(document_type.value)
    return types


async def _multipart(boundary: str, request: dict[str, Any], source: Source) -> AsyncIterator[bytes]:
    """The ``request`` JSON part, then the ``file`` part streamed from the source."""
    assert source.open_stream is not None
    yield (
        (
            f'--{boundary}\r\nContent-Disposition: form-data; name="request"\r\nContent-Type: application/json\r\n\r\n'
        ).encode()
        + json.dumps(request).encode()
        + b"\r\n"
    )
    yield (
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{_quoted(source.filename)}"\r\n'
        "Content-Type: application/octet-stream\r\n\r\n"
    ).encode()
    async with source.open_stream() as chunks:
        async for chunk in chunks:
            yield chunk
    yield f"\r\n--{boundary}--\r\n".encode()


def _quoted(filename: str) -> str:
    """A filename for a quoted ``Content-Disposition`` parameter, escaped as browsers do (RFC 7578, 4.2)."""
    return filename.replace('"', "%22").replace("\r", "%0D").replace("\n", "%0A")
