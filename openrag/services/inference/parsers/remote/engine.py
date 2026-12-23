"""The remote-parsing engine: everything about a remote parse that isn't the provider's.

A :class:`~core.ports.remote_provider.RemoteProvider` adapter speaks one
provider's API. This engine runs a parse through any of them, the same way:

- **One submission per attempt.** The idempotency key is ``<job id>:<attempt>``.
  An ``async`` provider's job id is stored on the queue job's row
  (:class:`~core.indexing.parsers.parse_job.RemoteRef`) before anything else is
  done with it.
- **Resume.** A job whose row holds a remote job of this provider polls it
  instead of submitting again. A remote job the provider no longer knows
  (``gone``) is submitted again, once.
- **Wait.** Polls every ``poll_interval_s`` with jitter, until ``max_wait_s``
  after the first submission, counted across attempts. Past it, the remote job
  is cancelled and the parse fails as ``remote_timeout``, unless a last poll
  finds that it succeeded: its result is fetched, however late. A call the
  provider answers too slowly is cut at the deadline too, with a little more
  time for a poll and a few minutes for a result.
- **Cancel.** A cancel of the job, seen between polls, cancels the remote job
  and ends the parse. A parse whose own task is cancelled (its worker lost the
  lease, or is shutting down) leaves the remote job running: the next attempt
  resumes it.
- **Busy.** A ``429`` waits its ``Retry-After`` and asks again, charging nothing.
- **Check before indexing.** A result that breaks a rule indexing depends on
  (pages, image refs, the size and host bounds) fails as
  ``remote_invalid_result``; nothing of it is indexed.
- **Bound concurrency.** At most ``max_in_flight`` remote jobs at once in this
  process, held from the submission to the fetched result.

A parse runs only inside a queue job (:func:`current_parse_job`): a remote job
that outlives the worker needs a row to be found again from.
"""

from __future__ import annotations

import asyncio
import mimetypes
import random
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Protocol
from urllib.parse import urlsplit

from core.indexing.parsers.parse_job import ParseJob, RemoteRef, current_parse_job
from core.models.document import Document, ImageBlock, ProcessedDocument, TextBlock
from core.ports.object_store import ObjectStore
from core.ports.remote_provider import (
    ByteStreamOpener,
    RawResult,
    RemoteImage,
    RemoteOutput,
    RemoteProvider,
    Source,
    Submitted,
)
from core.utils.exceptions import (
    ConfigError,
    InferenceTimeoutError,
    OpenRAGError,
    RemoteInvalidResultError,
    RemoteParseCancelledError,
    RemoteParseFailedError,
    RemoteParseTimeoutError,
    RemoteProviderBusyError,
)
from core.utils.logging import get_logger

logger = get_logger()

_MIB = 1024 * 1024
_READ_CHUNK = _MIB
_IMAGE_FETCH_CONCURRENCY = 8
#: What fetching a result may take, however near the deadline: the parse is done.
_FETCH_GRACE_S = 300.0
#: What a poll or a cancel may take, however near the deadline or past it.
_SHORT_CALL_S = 30.0


class _CallCutError(InferenceTimeoutError):
    """A provider call the engine cut at its bound, rather than the adapter at its own."""


class ImageFetcher(Protocol):
    """Downloads one image of a result: its bytes and, if the server says, its type.

    Raises ``RemoteInvalidResultError`` past ``max_bytes``, and the inference
    connection errors for a host that doesn't answer.
    """

    async def __call__(self, url: str, *, max_bytes: int) -> tuple[bytes, str | None]: ...


@dataclass(frozen=True, slots=True)
class RemoteEngineSettings:
    """A deployment's bounds on remote parsing, the same for every provider."""

    poll_interval_s: float = 5.0
    max_wait_s: float = 3600.0
    max_in_flight: int = 20
    #: The model per file type (``DocumentType`` value), for a provider serving several.
    models: Mapping[str, str] = field(default_factory=dict)
    #: The lifetime of a presigned source URL.
    source_url_ttl_s: int = 900
    #: Whether the provider reads uploads from a bucket it shares with OpenRAG (``key`` mode).
    shared_bucket: bool = False
    max_result_bytes: int = 64 * _MIB
    max_images: int = 1000
    max_image_bytes: int = 20 * _MIB
    #: The hosts images are downloaded from (``host`` or ``host:port``); none by default.
    image_hosts: frozenset[str] = frozenset()
    #: The longest one ``Retry-After`` is waited.
    max_busy_wait_s: float = 300.0

    def __post_init__(self) -> None:
        if self.poll_interval_s <= 0 or self.max_wait_s <= 0 or self.max_busy_wait_s <= 0:
            raise ValueError("Remote parsing intervals must be positive.")
        if self.max_in_flight < 1:
            raise ValueError("max_in_flight must be at least 1.")
        if self.source_url_ttl_s <= 0:
            raise ValueError("source_url_ttl_s must be positive.")


class RemoteParsingEngine:
    """Runs a parse through one :class:`RemoteProvider`. See the module docstring."""

    def __init__(
        self,
        provider: RemoteProvider,
        settings: RemoteEngineSettings,
        *,
        object_store: ObjectStore | None = None,
        fetch_image: ImageFetcher | None = None,
        permit: Callable[[], AbstractAsyncContextManager[object]] | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        rng: random.Random | None = None,
    ) -> None:
        self._provider = provider
        self._settings = settings
        self._store = object_store
        self._fetch_image = fetch_image
        if permit is None:
            slots = asyncio.Semaphore(settings.max_in_flight)
            permit = lambda: slots  # noqa: E731
        self._permit = permit
        self._now = now
        self._sleep = sleep
        self._rng = rng or random.Random()

    @property
    def provider(self) -> RemoteProvider:
        return self._provider

    async def parse(self, document: Document) -> ProcessedDocument:
        job = current_parse_job()
        if job is None:
            raise ConfigError(
                f"Remote parsing runs only in a queue job: {document.filename!r} has none to resume from.",
                code="REMOTE_PARSING_OUTSIDE_QUEUE",
            )
        async with self._permit():
            raw = await self._run(job, document)
        output = self._normalize(raw)
        return await self._to_processed(document, output)

    # -- the remote job -----------------------------------------------------

    async def _run(self, job: ParseJob, document: Document) -> RawResult:
        provider = self._provider
        ref = job.remote_ref()
        if ref is not None and ref.provider != provider.name:
            # Stored under another provider: the deployment changed it since.
            await self._forget(job)
            ref = None
        resubmissions = 0
        while True:
            if ref is None:
                submitted, ref = await self._submit(job, document, resubmissions)
                if ref is None:
                    assert submitted.result is not None
                    return submitted.result
            if await self._wait(job, ref) == "succeeded":
                deadline = self._deadline(ref)
                return await self._ask(
                    lambda: provider.fetch_result(ref.remote_id, max_bytes=self._settings.max_result_bytes),
                    deadline,
                    at_least=_FETCH_GRACE_S,
                )
            # gone
            if resubmissions >= 1:
                raise RemoteParseFailedError(
                    f"{provider.name} lost the remote job of {document.filename!r} again after it was submitted anew.",
                    retryable=True,
                )
            logger.bind(provider=provider.name, remote_id=ref.remote_id, task_id=job.job_id).warning(
                "The remote parser no longer knows the job; submitting the file again"
            )
            resubmissions += 1
            await job.save_remote_ref(None)
            ref = None

    async def _submit(self, job: ParseJob, document: Document, resubmission: int) -> tuple[Submitted, RemoteRef | None]:
        """Submit the file; a ``sync`` provider's result comes back without a ref."""
        provider = self._provider
        source = await self._source(document)
        model = self._settings.models.get(document.content_type.value)
        key = f"{job.job_id}:{job.attempt}" if resubmission == 0 else f"{job.job_id}:{job.attempt}:{resubmission}"
        submitted_at = self._now()
        deadline = submitted_at + timedelta(seconds=self._settings.max_wait_s)
        submitted = await self._ask(
            lambda: provider.submit(source, model, key, max_bytes=self._settings.max_result_bytes), deadline
        )
        if submitted.result is not None:
            return submitted, None
        if provider.kind == "sync" or submitted.remote_id is None:
            raise RemoteInvalidResultError(f"{provider.name} answered a synchronous parse without a result.")
        ref = RemoteRef(
            provider=provider.name, remote_id=submitted.remote_id, submitted_at=submitted_at, attempt=job.attempt
        )
        try:
            await job.save_remote_ref(ref)
        except Exception:
            # This attempt no longer holds the job: nothing will poll the
            # remote job, so it shouldn't run on.
            await self._cancel_remote(ref)
            raise
        logger.bind(provider=provider.name, remote_id=ref.remote_id, task_id=job.job_id, attempt=job.attempt).info(
            "Submitted to the remote parser"
        )
        return submitted, ref

    async def _wait(self, job: ParseJob, ref: RemoteRef) -> str:
        """Poll until the remote job succeeds (``"succeeded"``) or is ``"gone"``; raise otherwise."""
        provider = self._provider
        deadline = self._deadline(ref)
        while True:
            if job.cancel_requested():
                await self._cancel_remote(ref)
                raise RemoteParseCancelledError(f"The job was cancelled while {provider.name} parsed it.")
            # Asked before the deadline is checked: the job may have succeeded
            # while no attempt was polling it, or while its result couldn't be fetched.
            try:
                status = await self._ask(lambda: provider.status(ref.remote_id), deadline, at_least=_SHORT_CALL_S)
            except _CallCutError as exc:
                raise await self._give_up(job, ref) from exc
            if status.state == "succeeded":
                return "succeeded"
            if status.state == "gone":
                return "gone"
            if status.state == "failed":
                await self._forget(job)
                raise RemoteParseFailedError(
                    f"{provider.name} failed the remote job: {status.code or 'no code'}: {status.message or 'no message'}",
                    provider_code=status.code,
                    retryable=status.retryable,
                )
            if self._now() >= deadline:
                raise await self._give_up(job, ref)
            await self._pause(self._jittered(self._settings.poll_interval_s), deadline)

    async def _give_up(self, job: ParseJob, ref: RemoteRef) -> RemoteParseTimeoutError:
        """Cancel a remote job past ``max_wait_s``; the error to raise."""
        await self._cancel_remote(ref)
        await self._forget(job)
        return RemoteParseTimeoutError(
            f"{self._provider.name} did not finish within {self._settings.max_wait_s:g} s of the submission."
        )

    async def _ask[T](self, call: Callable[[], Awaitable[T]], deadline: datetime, *, at_least: float = 0.0) -> T:
        """``call()``, waiting out a ``429``, all of it by the deadline or within ``at_least`` seconds if that is later.

        The call itself is cut there: an adapter's timeouts bound each read, so
        an answer that keeps trickling in passes them all.
        """
        cutoff = max(deadline, self._now() + timedelta(seconds=at_least))
        while True:
            bound = asyncio.timeout(max((cutoff - self._now()).total_seconds(), 0.0))
            try:
                async with bound:
                    return await call()
            except TimeoutError as exc:
                if not bound.expired():
                    raise
                raise _CallCutError(f"{self._provider.name} did not finish answering in time.") from exc
            except RemoteProviderBusyError as busy:
                wait = busy.retry_after if busy.retry_after is not None else self._settings.poll_interval_s
                wait = min(max(wait, 0.0), self._settings.max_busy_wait_s)
                if (cutoff - self._now()).total_seconds() <= wait:
                    raise
                logger.bind(provider=self._provider.name, retry_after=wait).info("The remote parser is busy; waiting")
                await self._sleep(wait)

    async def _cancel_remote(self, ref: RemoteRef) -> None:
        try:
            async with asyncio.timeout(_SHORT_CALL_S):
                await self._provider.cancel(ref.remote_id)
        except Exception as exc:  # noqa: BLE001 - the parse ends anyway; the provider's retention ends the job
            logger.bind(provider=self._provider.name, remote_id=ref.remote_id).warning(
                "Could not cancel the remote job", error=repr(exc)
            )

    async def _forget(self, job: ParseJob) -> None:
        """Clear the stored remote job, so the next attempt submits anew. Best effort."""
        try:
            await job.save_remote_ref(None)
        except Exception as exc:  # noqa: BLE001 - the failure being reported matters more
            logger.bind(task_id=job.job_id, attempt=job.attempt).warning(
                "Could not clear the job's remote reference", error=repr(exc)
            )

    def _deadline(self, ref: RemoteRef) -> datetime:
        return ref.submitted_at + timedelta(seconds=self._settings.max_wait_s)

    def _jittered(self, seconds: float) -> float:
        return seconds * self._rng.uniform(0.8, 1.2)

    async def _pause(self, seconds: float, deadline: datetime) -> None:
        remaining = (deadline - self._now()).total_seconds()
        await self._sleep(max(0.0, min(seconds, remaining)))

    # -- the source ---------------------------------------------------------

    async def _source(self, document: Document) -> Source:
        provider = self._provider
        modes = provider.source_modes
        mime_type = mimetypes.guess_type(document.filename)[0]
        key = document.object_key
        if "url" in modes and key and self._store is not None:
            url = await self._store.presign_get(key, self._settings.source_url_ttl_s)
            if url is not None:
                info = await self._store.stat(key)
                return Source(
                    mode="url",
                    filename=document.filename,
                    mime_type=mime_type,
                    size=info.size,
                    # A store that doesn't keep one (S3) leaves the upload's own.
                    sha256=info.sha256 or document.metadata.get("content_sha256"),
                    url=url,
                )
        if "upload" in modes:
            opener, size = self._opener(document)
            if opener is not None:
                return Source(
                    mode="upload", filename=document.filename, mime_type=mime_type, size=size, open_stream=opener
                )
        if "key" in modes and key and self._settings.shared_bucket:
            return Source(mode="key", filename=document.filename, mime_type=mime_type, key=key)
        raise ConfigError(
            f"{provider.name} takes a file as {sorted(modes)}, and this deployment can't hand it "
            f"{document.filename!r} in any of them.",
            code="REMOTE_PARSER_SOURCE_UNAVAILABLE",
        )

    def _opener(self, document: Document) -> tuple[ByteStreamOpener | None, int | None]:
        if document.object_key and self._store is not None:
            store, key = self._store, document.object_key
            return (lambda: store.open_stream(key)), None
        if document.raw_bytes is not None:
            data = document.raw_bytes
            return (lambda: _bytes_stream(data)), len(data)
        if document.source_path:
            path = Path(document.source_path)
            return (lambda: _file_stream(path)), None
        return None, None

    # -- the result ---------------------------------------------------------

    def _normalize(self, raw: RawResult) -> RemoteOutput:
        if raw.size is not None and raw.size > self._settings.max_result_bytes:
            raise RemoteInvalidResultError(
                f"The result of {self._provider.name} is {raw.size} bytes, over {self._settings.max_result_bytes}."
            )
        try:
            return self._provider.normalize(raw)
        except OpenRAGError:
            raise
        except Exception as exc:
            raise RemoteInvalidResultError(f"{self._provider.name}'s result could not be read: {exc!r}") from exc

    async def _to_processed(self, document: Document, output: RemoteOutput) -> ProcessedDocument:
        self._check(output)
        # The page a figure's ref is on, when the provider didn't say.
        pages_of = {
            image.ref: next(page.page_number for page in output.pages if image.ref in page.text)
            for image in output.images
        }
        output_images = [
            image if image.page_number is not None else replace(image, page_number=pages_of[image.ref])
            for image in output.images
        ]
        if document.extract_images:
            images = await self._download(output_images)
        else:
            # Nothing will read them: blocks without bytes, so their refs leave the text.
            images = [self._image_block(image, b"", image.mime_type) for image in output_images]
        return ProcessedDocument(
            document_id=document.id,
            text_blocks=[TextBlock(text=page.text, page_number=page.page_number) for page in output.pages],
            images=images,
            metadata=dict(document.metadata),
            page_count=len(output.pages),
        )

    def _check(self, output: RemoteOutput) -> None:
        """The rules indexing depends on; a broken one fails the whole result."""
        name = self._provider.name
        pages = output.pages
        if not pages:
            raise RemoteInvalidResultError(f"{name} returned no pages.")
        numbers = [page.page_number for page in pages]
        if numbers != list(range(1, len(pages) + 1)):
            raise RemoteInvalidResultError(f"{name}'s pages are not every page in order from 1: {numbers[:20]}")
        if output.page_count is not None and output.page_count != len(pages):
            raise RemoteInvalidResultError(f"{name} states {output.page_count} pages and returned {len(pages)}.")
        if len(output.images) > self._settings.max_images:
            raise RemoteInvalidResultError(
                f"{name} returned {len(output.images)} images, over {self._settings.max_images}."
            )
        for image in output.images:
            if not image.ref:
                raise RemoteInvalidResultError(f"{name} returned an image without a ref.")
            occurrences = sum(page.text.count(image.ref) for page in pages)
            if occurrences != 1:
                raise RemoteInvalidResultError(
                    f"{name}'s image ref {image.ref[:80]!r} occurs {occurrences} times in the text, not once."
                )
            if not image.mime_type.startswith("image/"):
                raise RemoteInvalidResultError(f"{name} returned an image of type {image.mime_type!r}.")
            if image.data is not None:
                if not image.data:
                    raise RemoteInvalidResultError(f"{name} returned an empty image for {image.ref[:80]!r}.")
                if len(image.data) > self._settings.max_image_bytes:
                    raise RemoteInvalidResultError(
                        f"{name} returned an image of {len(image.data)} bytes, over {self._settings.max_image_bytes}."
                    )
            elif image.url is None:
                raise RemoteInvalidResultError(f"{name} returned an image with neither bytes nor a URL.")
            elif not self._host_allowed(image.url):
                # The host alone: the rest of a presigned URL gives access to the image.
                parts = urlsplit(image.url)
                host = f"{parts.scheme}://{parts.netloc.rpartition('@')[2]}"
                raise RemoteInvalidResultError(f"{name} returned an image from a host not allowed: {host[:200]!r}")

    def _host_allowed(self, url: str) -> bool:
        parts = urlsplit(url)
        if parts.scheme not in {"http", "https"} or not parts.hostname:
            return False
        allowed = self._settings.image_hosts
        return parts.hostname.lower() in allowed or parts.netloc.lower() in allowed

    async def _download(self, images: list[RemoteImage]) -> list[ImageBlock]:
        if any(image.data is None for image in images) and self._fetch_image is None:
            raise ConfigError(
                f"{self._provider.name} returned image URLs and no image fetcher is configured.",
                code="REMOTE_PARSER_NO_IMAGE_FETCHER",
            )
        gate = asyncio.Semaphore(_IMAGE_FETCH_CONCURRENCY)

        async def one(image: RemoteImage) -> ImageBlock:
            if image.data is not None:
                return self._image_block(image, image.data, image.mime_type)
            assert image.url is not None and self._fetch_image is not None
            async with gate:
                data, served_type = await self._fetch_image(image.url, max_bytes=self._settings.max_image_bytes)
            if not data:
                # Indexed, a block without bytes would drop the figure unseen.
                raise RemoteInvalidResultError(
                    f"An image of {self._provider.name} was served empty, for {image.ref[:80]!r}."
                )
            if len(data) > self._settings.max_image_bytes:
                raise RemoteInvalidResultError(
                    f"An image of {self._provider.name} is {len(data)} bytes, over {self._settings.max_image_bytes}."
                )
            mime_type = served_type if served_type and served_type.startswith("image/") else image.mime_type
            return self._image_block(image, data, mime_type)

        downloads = [asyncio.create_task(one(image)) for image in images]
        try:
            return list(await asyncio.gather(*downloads))
        except BaseException:
            # The parse has failed: the other downloads would run on for nothing.
            for download in downloads:
                download.cancel()
            await asyncio.gather(*downloads, return_exceptions=True)
            raise

    @staticmethod
    def _image_block(image: RemoteImage, data: bytes, mime_type: str) -> ImageBlock:
        return ImageBlock(
            image_bytes=data,
            page_number=image.page_number,
            mime_type=mime_type,
            metadata={"markdown_ref": image.ref, "alt": image.alt},
        )


@asynccontextmanager
async def _bytes_stream(data: bytes) -> AsyncIterator[AsyncIterator[bytes]]:
    async def chunks() -> AsyncIterator[bytes]:
        for start in range(0, len(data), _READ_CHUNK):
            yield data[start : start + _READ_CHUNK]

    yield chunks()


@asynccontextmanager
async def _file_stream(path: Path) -> AsyncIterator[AsyncIterator[bytes]]:
    handle = await asyncio.to_thread(path.open, "rb")
    try:

        async def chunks() -> AsyncIterator[bytes]:
            while chunk := await asyncio.to_thread(handle.read, _READ_CHUNK):
                yield chunk

        yield chunks()
    finally:
        await asyncio.to_thread(handle.close)
