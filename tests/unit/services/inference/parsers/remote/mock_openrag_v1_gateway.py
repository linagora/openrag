"""A mock ``openrag-v1`` Gateway, in process, for the adapter's tests and the conformance suite.

Not collected on its own (the name doesn't start with ``test_``). It implements
``docs/remote-parsing/openrag-v1.openapi.yaml`` and holds both sides to it: a
request that breaks the contract is answered ``400 CONTRACT_VIOLATION`` and
kept in :attr:`MockGateway.violations`, and an answer of its own that would
break it raises, since that is a bug in the mock. Reach it through
:attr:`MockGateway.transport`, at :data:`BASE_URL`::

    gateway = MockGateway()
    provider = OpenRagV1Provider(OpenRagV1Settings(base_url=f"{BASE_URL}/v1", parser="marker",
                                 token=gateway.token), transport=gateway.transport)

**What it parses.** The file's bytes, read as UTF-8, are the document: a form
feed (``\\f``) ends a page, and each ``![](img_N)`` in a page is a figure, a
PNG it serves at ``/files/{job id}/img_N.png``. A test writes the document it
wants parsed. A URL source is read through ``fetch_source`` (the test's own
store); ``None`` from it is ``502 SOURCE_UNREACHABLE``.

**What a test scripts.**

- :attr:`MockGateway.statuses`: the statuses a job reports on its successive
  polls, the last one repeated; by default ``running``, then ``succeeded``.
- :meth:`MockGateway.fail_next_job`: the next job fails with this error.
- :meth:`MockGateway.inject`: the next calls of one operation are refused.
- :meth:`MockGateway.forget`: a job past its retention (``404``, ``410``).
- :attr:`MockGateway.on_poll`: called with the job before a poll is answered.
- :meth:`MockGateway.cancel_externally`: a job cancelled by another hand.
- :attr:`MockGateway.result_override`: rewrites a result before it is served,
  for a result that breaks a rule; it is served unchecked.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import cache
from pathlib import Path
from typing import Any

import httpx
import yaml
from jsonschema import Draft202012Validator
from starlette.applications import Starlette
from starlette.datastructures import UploadFile
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

CONTRACT_PATH = Path(__file__).parents[6] / "docs" / "remote-parsing" / "openrag-v1.openapi.yaml"
BASE_URL = "https://gateway.test"
PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 24
_FIGURE = re.compile(r"!\[\]\((img_\d+)\)")
_FINAL = frozenset({"succeeded", "failed", "cancelled"})

Operation = str  # submit, status, result, cancel, parsers, image


# -- the contract -------------------------------------------------------------


@cache
def contract() -> dict[str, Any]:
    return yaml.safe_load(CONTRACT_PATH.read_text())


@cache
def _validator(schema: str) -> Draft202012Validator:
    root = {"$ref": f"#/components/schemas/{schema}", "components": contract()["components"]}
    return Draft202012Validator(root, format_checker=Draft202012Validator.FORMAT_CHECKER)


def contract_errors(schema: str, instance: Any) -> list[str]:
    """How ``instance`` breaks the contract's component ``schema``; empty when it doesn't."""
    return [
        f"{'/'.join(str(part) for part in error.absolute_path) or '(root)'}: {error.message}"
        for error in _validator(schema).iter_errors(instance)
    ]


# -- the Gateway --------------------------------------------------------------


@dataclass
class MockParser:
    name: str = "marker"
    content_types: list[str] = field(default_factory=lambda: ["application/pdf"])
    max_bytes: int = 10 * 1024 * 1024
    max_pages: int = 2000
    version: str = "1.8.2"


@dataclass
class MockJob:
    id: str
    key: str
    fingerprint: str
    parser: str
    mode: str
    data: bytes
    created_at: datetime
    status: str = "queued"
    polls: int = 0
    failure: dict[str, Any] | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    forgotten: bool = False
    cancel_requests: int = 0


@dataclass
class _Fault:
    status: int
    code: str
    retry_after: float | None


class MockGateway:
    """See the module docstring."""

    def __init__(
        self,
        *,
        token: str | None = "gateway-token",
        parsers: list[MockParser] | None = None,
        fetch_source: Callable[[str], Awaitable[bytes | None]] | None = None,
    ) -> None:
        self.token = token
        self.parsers = {parser.name: parser for parser in parsers or [MockParser()]}
        self.fetch_source = fetch_source
        self.statuses: list[str] = ["running", "succeeded"]
        self.result_override: Callable[[dict[str, Any]], Any] | None = None
        self.on_poll: Callable[[MockJob], None] | None = None
        self.jobs: dict[str, MockJob] = {}
        #: Every ``POST /v1/jobs`` that created a job or answered one, by idempotency key.
        self.submissions: list[str] = []
        self.violations: list[str] = []
        self.image_requests: list[str] = []
        self._keys: dict[str, str] = {}
        self._faults: dict[Operation, list[_Fault]] = {}
        self._next_failure: dict[str, Any] | None = None
        self.app = Starlette(
            routes=[
                Route("/v1/jobs", self._submit, methods=["POST"]),
                Route("/v1/jobs/{job_id}", self._status, methods=["GET"]),
                Route("/v1/jobs/{job_id}", self._cancel, methods=["DELETE"]),
                Route("/v1/jobs/{job_id}/result", self._result, methods=["GET"]),
                Route("/v1/parsers", self._parsers, methods=["GET"]),
                Route("/files/{job_id}/{name}", self._image, methods=["GET"]),
            ]
        )
        self.transport = httpx.ASGITransport(app=self.app)

    # -- scripting ----------------------------------------------------------

    def inject(
        self, operation: Operation, status: int, *, code: str = "", retry_after: float | None = None, times: int = 1
    ) -> None:
        """Refuse the next ``times`` calls of ``operation`` with ``status``."""
        self._faults.setdefault(operation, []).extend(_Fault(status, code, retry_after) for _ in range(times))

    def fail_next_job(self, code: str, *, retryable: bool, message: str = "The parser failed.") -> None:
        """The next job created fails, where it would have succeeded, with this error."""
        self._next_failure = {"code": code, "message": message, "retryable": retryable}

    def forget(self, job_id: str) -> None:
        """The job is past its retention: ``404`` on it, ``410`` on its result."""
        self.jobs[job_id].forgotten = True

    def cancel_externally(self, job_id: str) -> None:
        job = self.jobs[job_id]
        if job.status not in _FINAL:
            self._finish(job, "cancelled")

    @property
    def created(self) -> int:
        """How many jobs were created, each one a parse."""
        return len(self.jobs)

    # -- routes -------------------------------------------------------------

    async def _submit(self, request: Request) -> Response:
        if refused := self._refusal(request, "submit"):
            return refused
        key = request.headers.get("idempotency-key", "")
        if not 1 <= len(key) <= 200:
            return self._violation(f"Idempotency-Key {key[:40]!r} is missing or too long.")
        content_type = request.headers.get("content-type", "")
        if content_type.startswith("application/json"):
            try:
                body = await request.json()
            except ValueError:
                return self._violation("The JSON body is not JSON.")
            if errors := contract_errors("JobRequest", body):
                return self._violation(f"JobRequest: {errors}")
            fingerprint = _digest(json.dumps(body, sort_keys=True).encode())
            mode = "url"
        elif content_type.startswith("multipart/form-data"):
            form = await request.form()
            if (names := sorted(name for name, _ in form.multi_items())) != ["file", "request"]:
                return self._violation(f"UploadJobRequest: the parts are {names}, not one `request` and one `file`.")
            part, upload = form.get("request"), form.get("file")
            if not isinstance(part, str) or not isinstance(upload, UploadFile):
                return self._violation("A multipart submission needs a `request` field and a `file` file.")
            try:
                body = json.loads(part)
            except ValueError:
                return self._violation("The `request` part is not JSON.")
            if errors := contract_errors("UploadRequest", body):
                return self._violation(f"UploadRequest: {errors}")
            data = await upload.read()
            fingerprint = _digest(json.dumps(body, sort_keys=True).encode() + _digest(data).encode())
            mode = "upload"
        else:
            return self._violation(f"A submission can't be {content_type[:60]!r}.")

        if (job_id := self._keys.get(key)) is not None:
            if self.jobs[job_id].fingerprint != fingerprint:
                return self._error(409, "IDEMPOTENCY_KEY_REUSED", "This key named another request.")
            self.submissions.append(key)
            return self._answer("Job", self._job_body(self.jobs[job_id]), 200)

        if mode == "url":
            data = await self.fetch_source(body["source"]["url"]) if self.fetch_source else None
            if data is None:
                return self._error(502, "SOURCE_UNREACHABLE", "The source URL could not be read.")
        source = body["source"]
        size, sha256 = source.get("size_bytes"), source.get("sha256")
        if (size is not None and size != len(data)) or (sha256 is not None and sha256 != _digest(data)):
            return self._error(400, "SOURCE_MISMATCH", "The file is not the one described.")
        parser = self.parsers.get(body["parser"])
        if parser is None:
            return self._error(422, "UNKNOWN_PARSER", f"No parser {body['parser']!r}.")
        if body.get("options"):
            return self._error(422, "UNKNOWN_OPTION", f"{parser.name} declares no option.")
        if len(data) > parser.max_bytes:
            return self._error(413, "TOO_LARGE", f"Over {parser.max_bytes} bytes.")

        job = MockJob(
            id=f"gw-{len(self.jobs) + 1}",
            key=key,
            fingerprint=fingerprint,
            parser=parser.name,
            mode=mode,
            data=data,
            created_at=datetime.now(UTC),
            failure=self._next_failure,
        )
        self._next_failure = None
        self.jobs[job.id] = job
        self._keys[key] = job.id
        self.submissions.append(key)
        return self._answer("Job", self._job_body(job), 202)

    async def _status(self, request: Request) -> Response:
        if refused := self._refusal(request, "status"):
            return refused
        if self.on_poll is not None and (polled := self.jobs.get(request.path_params["job_id"])) is not None:
            self.on_poll(polled)
        job = self._known(request)
        if job is None:
            return self._error(404, "NOT_FOUND", "No such job.")
        if job.status not in _FINAL:
            planned = self.statuses[min(job.polls, len(self.statuses) - 1)]
            job.polls += 1
            if planned == "succeeded" and job.failure is not None:
                self._finish(job, "failed")
            elif planned in _FINAL:
                self._finish(job, planned)
            else:
                job.status = planned
                job.started_at = job.started_at or datetime.now(UTC)
        return self._answer("Job", self._job_body(job), 200)

    async def _cancel(self, request: Request) -> Response:
        if refused := self._refusal(request, "cancel"):
            return refused
        job = self._known(request)
        if job is None:
            return self._error(404, "NOT_FOUND", "No such job.")
        job.cancel_requests += 1
        if job.status not in _FINAL:
            self._finish(job, "cancelled")
        return Response(status_code=204)

    async def _result(self, request: Request) -> Response:
        if refused := self._refusal(request, "result"):
            return refused
        job = self.jobs.get(request.path_params["job_id"])
        if job is None:
            return self._error(404, "NOT_FOUND", "No such job.")
        if job.forgotten:
            return self._error(410, "EXPIRED", "The result is past its retention.")
        if job.status != "succeeded":
            return self._error(409, "NOT_FINISHED", f"The job is {job.status}.")
        result = self._parse(job)
        if self.result_override is not None:
            return JSONResponse(self.result_override(result))
        return self._answer("ParseResult", result, 200)

    async def _parsers(self, request: Request) -> Response:
        if refused := self._refusal(request, "parsers"):
            return refused
        listed = {
            "parsers": [
                {
                    "name": parser.name,
                    "version": parser.version,
                    "content_types": parser.content_types,
                    "max_bytes": parser.max_bytes,
                    "max_pages": parser.max_pages,
                    "options": {},
                }
                for parser in self.parsers.values()
            ]
        }
        return self._answer("ParserList", listed, 200)

    async def _image(self, request: Request) -> Response:
        # Presigned in the contract: no token asked.
        self.image_requests.append(str(request.url))
        if fault := self._fault("image"):
            return self._error(fault.status, fault.code or "REFUSED", "Refused by the test.", fault.retry_after)
        job = self.jobs.get(request.path_params["job_id"])
        name = request.path_params["name"].removesuffix(".png")
        if job is None or job.forgotten or job.status != "succeeded" or not _FIGURE.search(f"![]({name})"):
            return Response(status_code=404)
        return Response(PNG, media_type="image/png")

    # -- helpers ------------------------------------------------------------

    def _refusal(self, request: Request, operation: Operation) -> Response | None:
        if self.token is not None and request.headers.get("authorization") != f"Bearer {self.token}":
            return self._error(401, "UNAUTHORIZED", "Missing or invalid token.")
        if fault := self._fault(operation):
            return self._error(fault.status, fault.code or "REFUSED", "Refused by the test.", fault.retry_after)
        return None

    def _fault(self, operation: Operation) -> _Fault | None:
        queued = self._faults.get(operation)
        return queued.pop(0) if queued else None

    def _known(self, request: Request) -> MockJob | None:
        job = self.jobs.get(request.path_params["job_id"])
        return None if job is None or job.forgotten else job

    def _finish(self, job: MockJob, status: str) -> None:
        job.status = status
        job.started_at = job.started_at or datetime.now(UTC)
        job.finished_at = datetime.now(UTC)

    def _parse(self, job: MockJob) -> dict[str, Any]:
        pages = job.data.decode("utf-8", errors="replace").split("\f")
        images = [
            {
                "ref": f"![]({name})",
                "page_number": number,
                "mime_type": "image/png",
                "url": f"{BASE_URL}/files/{job.id}/{name}.png",
                "size_bytes": len(PNG),
            }
            for number, text in enumerate(pages, start=1)
            for name in _FIGURE.findall(text)
        ]
        return {
            "schema_version": 1,
            "page_count": len(pages),
            "text_blocks": [
                {"text": text, "page_number": number, "block_type": "page"} for number, text in enumerate(pages, 1)
            ],
            "images": images,
            "metadata": {"parser": job.parser, "parser_version": self.parsers[job.parser].version, "duration_ms": 1},
        }

    def _job_body(self, job: MockJob) -> dict[str, Any]:
        return {
            "id": job.id,
            "status": job.status,
            "parser": job.parser,
            "created_at": _time(job.created_at),
            "started_at": _time(job.started_at),
            "finished_at": _time(job.finished_at),
            "progress": None,
            "error": job.failure if job.status == "failed" else None,
        }

    def _answer(self, schema: str, body: Any, status: int) -> JSONResponse:
        if errors := contract_errors(schema, body):
            raise AssertionError(f"The mock Gateway's own {schema} breaks the contract: {errors}")
        return JSONResponse(body, status_code=status)

    def _error(self, status: int, code: str, message: str, retry_after: float | None = None) -> JSONResponse:
        response = self._answer("Error", {"code": code, "message": message}, status)
        if retry_after is not None:
            response.headers["Retry-After"] = str(int(retry_after))
        return response

    def _violation(self, what: str) -> JSONResponse:
        self.violations.append(what)
        return self._error(400, "CONTRACT_VIOLATION", what[:300])


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _time(moment: datetime | None) -> str | None:
    return moment.isoformat().replace("+00:00", "Z") if moment is not None else None
