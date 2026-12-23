"""The remote-parsing engine against a scripted provider, a fake job row and a fake clock."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from core.indexing.parsers.parse_job import ParseJob, RemoteRef, bind_parse_job, current_parse_job
from core.models.document import Document, DocumentType
from core.ports.object_store import ObjectInfo
from core.ports.remote_provider import (
    RawResult,
    RemoteImage,
    RemoteOutput,
    RemotePage,
    RemoteProvider,
    RemoteStatus,
    Source,
    Submitted,
)
from core.utils.exceptions import (
    ConfigError,
    InferenceConnectionError,
    InferenceTimeoutError,
    RemoteInvalidResultError,
    RemoteParseCancelledError,
    RemoteParseFailedError,
    RemoteParseTimeoutError,
    RemoteProviderBusyError,
)
from core.utils.failure_kind import classify_failure
from services.inference.parsers.remote import engine as remote_engine
from services.inference.parsers.remote.engine import RemoteEngineSettings, RemoteParsingEngine

T0 = datetime(2026, 12, 16, 9, 0, tzinfo=UTC)
PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 16


# -- fakes ------------------------------------------------------------------


class Clock:
    """``now`` and ``sleep`` on one fake timeline: a sleep moves time forward."""

    def __init__(self, start: datetime = T0) -> None:
        self.t = start
        self.sleeps: list[float] = []

    def now(self) -> datetime:
        return self.t

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.t += timedelta(seconds=seconds)
        await asyncio.sleep(0)


@dataclass
class FakeJob(ParseJob):
    id_: str = "job-1"
    attempt_: int = 2
    ref: RemoteRef | None = None
    cancel: bool = False
    saved: list[RemoteRef | None] = field(default_factory=list)
    save_error: Exception | None = None

    @property
    def job_id(self) -> str:
        return self.id_

    @property
    def attempt(self) -> int:
        return self.attempt_

    def remote_ref(self) -> RemoteRef | None:
        return self.ref

    async def save_remote_ref(self, ref: RemoteRef | None) -> None:
        if self.save_error is not None:
            raise self.save_error
        self.saved.append(ref)
        self.ref = ref

    def cancel_requested(self) -> bool:
        return self.cancel


def two_pages(**kw) -> RemoteOutput:
    return RemoteOutput(
        pages=[RemotePage(1, "# Title\n\n![](img-1)\n"), RemotePage(2, "| a | b |\n|---|---|\n![](img-2)")],
        images=[
            RemoteImage(ref="![](img-1)", data=PNG),
            RemoteImage(ref="![](img-2)", url="http://gateway.internal:9000/r/img-2.png", alt="chart"),
        ],
        **kw,
    )


class ScriptedProvider(RemoteProvider):
    """Answers ``status`` from a script, one entry per call; the last one repeats."""

    def __init__(
        self,
        *,
        kind: str = "async",
        modes: frozenset[str] = frozenset({"upload"}),
        statuses: list[RemoteStatus | Exception] | None = None,
        output: RemoteOutput | Callable[[], RemoteOutput] | None = None,
        submit_errors: list[Exception] | None = None,
    ) -> None:
        self.name = "fake"
        self.kind = kind  # type: ignore[assignment]
        self.source_modes = modes  # type: ignore[assignment]
        self.statuses = list(statuses or [RemoteStatus("running"), RemoteStatus("succeeded")])
        self.output = output if output is not None else two_pages()
        self.submit_errors = list(submit_errors or [])
        self.submits: list[tuple[Source, str | None, str]] = []
        self.status_calls: list[str] = []
        self.cancels: list[str] = []
        self.fetches: list[str] = []
        self.uploaded: list[bytes] = []

    async def submit(self, source, model, idempotency_key, *, max_bytes):
        if self.submit_errors:
            raise self.submit_errors.pop(0)
        self.submits.append((source, model, idempotency_key))
        if source.mode == "upload":
            async with source.open_stream() as chunks:
                self.uploaded.append(b"".join([chunk async for chunk in chunks]))
        if self.kind == "sync":
            return Submitted(result=RawResult(data="sync"))
        return Submitted(remote_id=f"r-{len(self.submits)}")

    async def status(self, remote_id):
        self.status_calls.append(remote_id)
        answer = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def fetch_result(self, remote_id, *, max_bytes):
        self.fetches.append(remote_id)
        return RawResult(data=remote_id, size=10)

    async def cancel(self, remote_id):
        self.cancels.append(remote_id)

    def normalize(self, raw):
        return self.output() if callable(self.output) else self.output


class FakeStore:
    def __init__(
        self, *, url: str | None = None, data: bytes = b"%PDF-1.7 stored", sha256: str | None = "ab" * 32
    ) -> None:
        self.url = url
        self.data = data
        self.sha256 = sha256
        self.presigned: list[tuple[str, int]] = []

    async def stat(self, key):
        return ObjectInfo(key=key, size=len(self.data), sha256=self.sha256)

    async def presign_get(self, key, ttl_seconds, **_):
        self.presigned.append((key, ttl_seconds))
        return self.url

    def open_stream(self, key, byte_range=None):
        @asynccontextmanager
        async def opened():
            async def chunks():
                yield self.data

            yield chunks()

        return opened()


class Images:
    def __init__(self, data: bytes = PNG, served_type: str | None = "image/png") -> None:
        self.data = data
        self.served_type = served_type
        self.urls: list[str] = []

    async def __call__(self, url, *, max_bytes):
        self.urls.append(url)
        return self.data, self.served_type


def pdf(**kw) -> Document:
    defaults = {"id": "doc-1", "filename": "report.pdf", "content_type": DocumentType.PDF, "raw_bytes": b"%PDF-1.7 raw"}
    return Document(**(defaults | kw))


def settings(**kw) -> RemoteEngineSettings:
    return RemoteEngineSettings(**({"image_hosts": frozenset({"gateway.internal"})} | kw))


def engine(provider, clock: Clock, *, store=None, images=None, **kw) -> RemoteParsingEngine:
    return RemoteParsingEngine(
        provider,
        settings(**kw),
        object_store=store,
        fetch_image=images if images is not None else Images(),
        now=clock.now,
        sleep=clock.sleep,
    )


async def parse(eng: RemoteParsingEngine, job: ParseJob | None, document: Document | None = None):
    with bind_parse_job(job):
        return await eng.parse(document or pdf())


# -- the happy path ---------------------------------------------------------


async def test_submit_poll_fetch_gives_every_page_and_image_in_place():
    clock, provider, job, images = Clock(), ScriptedProvider(), FakeJob(), Images()

    result = await parse(engine(provider, clock, images=images), job)

    assert [(b.page_number, b.text) for b in result.text_blocks] == [
        (1, "# Title\n\n![](img-1)\n"),
        (2, "| a | b |\n|---|---|\n![](img-2)"),
    ]
    assert result.page_count == 2
    assert result.document_id == "doc-1"
    assert [(i.metadata["markdown_ref"], i.page_number, i.image_bytes) for i in result.images] == [
        ("![](img-1)", 1, PNG),
        ("![](img-2)", 2, PNG),
    ]
    assert result.images[1].metadata["alt"] == "chart"
    assert images.urls == ["http://gateway.internal:9000/r/img-2.png"]
    assert provider.fetches == ["r-1"]
    # One submission, under <job id>:<attempt>, stored before the first poll.
    assert [key for _, _, key in provider.submits] == ["job-1:2"]
    assert job.saved == [RemoteRef("fake", "r-1", T0, 2)]
    assert provider.uploaded == [b"%PDF-1.7 raw"]


async def test_polls_wait_the_interval_with_jitter():
    clock = Clock()
    provider = ScriptedProvider(statuses=[RemoteStatus("queued"), RemoteStatus("running"), RemoteStatus("succeeded")])

    await parse(engine(provider, clock, poll_interval_s=10), FakeJob())

    assert len(clock.sleeps) == 2
    assert all(8 <= s <= 12 for s in clock.sleeps)


async def test_the_model_is_the_one_set_for_the_file_type():
    provider = ScriptedProvider()

    await parse(engine(provider, Clock(), models={"pdf": "marker", "image": "ocr"}), FakeJob())

    assert provider.submits[0][1] == "marker"


async def test_a_sync_provider_answers_at_once_and_stores_nothing():
    provider, job = ScriptedProvider(kind="sync"), FakeJob()

    result = await parse(engine(provider, Clock()), job)

    assert result.page_count == 2
    assert job.saved == []
    assert provider.status_calls == [] and provider.fetches == []


async def test_a_parse_outside_a_queue_job_is_refused():
    assert current_parse_job() is None
    with pytest.raises(ConfigError):
        await parse(engine(ScriptedProvider(), Clock()), None)


# -- resume, resubmit -------------------------------------------------------


async def test_a_reclaimed_job_polls_the_stored_remote_job_and_does_not_submit():
    provider = ScriptedProvider(statuses=[RemoteStatus("succeeded")])
    job = FakeJob(attempt_=3, ref=RemoteRef("fake", "r-earlier", T0 - timedelta(minutes=5), 2))

    await parse(engine(provider, Clock()), job)

    assert provider.submits == []
    assert provider.status_calls == ["r-earlier"]
    assert provider.fetches == ["r-earlier"]
    assert job.saved == []


async def test_a_remote_job_of_another_provider_is_forgotten_and_the_file_submitted():
    provider = ScriptedProvider()
    job = FakeJob(ref=RemoteRef("other", "x-1", T0, 1))

    await parse(engine(provider, Clock()), job)

    assert job.saved[0] is None
    assert [key for _, _, key in provider.submits] == ["job-1:2"]


async def test_a_gone_remote_job_is_submitted_again_under_a_new_key():
    provider = ScriptedProvider(statuses=[RemoteStatus("gone"), RemoteStatus("succeeded")])
    job = FakeJob(ref=RemoteRef("fake", "r-old", T0, 1))

    await parse(engine(provider, Clock()), job)

    assert [key for _, _, key in provider.submits] == ["job-1:2:1"]
    assert provider.fetches == ["r-1"]
    assert job.saved == [None, RemoteRef("fake", "r-1", T0, 2)]


async def test_a_remote_job_gone_twice_is_a_dependency_failure():
    provider = ScriptedProvider(statuses=[RemoteStatus("gone")])

    with pytest.raises(RemoteParseFailedError) as raised:
        await parse(engine(provider, Clock()), FakeJob())

    assert len(provider.submits) == 2
    assert classify_failure(raised.value).error_code == "dependency_unavailable"


# -- failures ---------------------------------------------------------------


@pytest.mark.parametrize(("retryable", "code"), [(True, "dependency_unavailable"), (False, "unexpected")])
async def test_a_failed_remote_job_follows_the_providers_word(retryable, code):
    provider = ScriptedProvider(statuses=[RemoteStatus("failed", "ENCRYPTED", "password protected", retryable)])
    job = FakeJob()

    with pytest.raises(RemoteParseFailedError) as raised:
        await parse(engine(provider, Clock()), job)

    assert classify_failure(raised.value).error_code == code
    assert "ENCRYPTED" in str(raised.value)
    # The next attempt submits anew rather than read the same failure back.
    assert job.ref is None


async def test_a_busy_provider_is_waited_out_without_a_failure():
    clock = Clock()
    provider = ScriptedProvider(
        statuses=[RemoteProviderBusyError("429", retry_after=30), RemoteStatus("succeeded")],
        submit_errors=[RemoteProviderBusyError("429", retry_after=7)],
    )

    result = await parse(engine(provider, clock), FakeJob())

    assert result.page_count == 2
    assert clock.sleeps == [7, 30]


async def test_a_busy_provider_past_the_deadline_is_a_dependency_failure():
    provider = ScriptedProvider(statuses=[RemoteProviderBusyError("429", retry_after=120)])

    with pytest.raises(RemoteProviderBusyError) as raised:
        await parse(engine(provider, Clock(), max_wait_s=60), FakeJob())

    assert classify_failure(raised.value).error_code == "dependency_unavailable"


async def test_an_unreachable_provider_keeps_the_remote_job_for_the_next_attempt():
    provider = ScriptedProvider(statuses=[InferenceConnectionError("gateway 503")])
    job = FakeJob()

    with pytest.raises(InferenceConnectionError) as raised:
        await parse(engine(provider, Clock()), job)

    assert classify_failure(raised.value).error_code == "dependency_unavailable"
    assert job.ref == RemoteRef("fake", "r-1", T0, 2)
    assert provider.cancels == []


async def test_a_job_past_max_wait_is_cancelled_remotely_and_times_out():
    clock = Clock()
    provider = ScriptedProvider(statuses=[RemoteStatus("running")])
    job = FakeJob()

    with pytest.raises(RemoteParseTimeoutError) as raised:
        await parse(engine(provider, clock, poll_interval_s=10, max_wait_s=60), job)

    assert provider.cancels == ["r-1"]
    assert job.ref is None
    assert clock.t - T0 == timedelta(seconds=60)
    failure = classify_failure(raised.value)
    assert (failure.error_code, failure.retryable) == ("remote_timeout", True)


class TricklingProvider(ScriptedProvider):
    """Takes ``seconds`` over each call of ``slow``, as a provider sending its answer byte by byte."""

    def __init__(self, *slow: str, seconds: float = 30.0, **kw) -> None:
        super().__init__(**kw)
        self.slow = slow
        self.seconds = seconds

    async def _trickle(self, operation: str) -> None:
        if operation in self.slow:
            await asyncio.sleep(self.seconds)

    async def submit(self, *args, **kw):
        await self._trickle("submit")
        return await super().submit(*args, **kw)

    async def status(self, remote_id):
        await self._trickle("status")
        return await super().status(remote_id)

    async def fetch_result(self, remote_id, **kw):
        await self._trickle("fetch")
        return await super().fetch_result(remote_id, **kw)

    async def cancel(self, remote_id):
        await super().cancel(remote_id)
        await self._trickle("cancel")


async def test_a_poll_still_trickling_in_at_the_deadline_is_cut_and_the_job_times_out(monkeypatch):
    monkeypatch.setattr(remote_engine, "_SHORT_CALL_S", 0.05)
    provider = TricklingProvider("status", "cancel")
    job = FakeJob()

    async with asyncio.timeout(5):
        with pytest.raises(RemoteParseTimeoutError):
            await parse(engine(provider, Clock(), max_wait_s=0.05), job)

    assert provider.cancels == ["r-1"]
    assert job.ref is None


async def test_a_submission_still_trickling_in_at_the_deadline_is_an_outage():
    async with asyncio.timeout(5):
        with pytest.raises(InferenceTimeoutError) as raised:
            await parse(engine(TricklingProvider("submit"), Clock(), max_wait_s=0.05), FakeJob())

    assert classify_failure(raised.value).error_code == "dependency_unavailable"


async def test_a_succeeded_jobs_result_may_arrive_past_the_deadline():
    provider = TricklingProvider("fetch", seconds=0.2, statuses=[RemoteStatus("succeeded")])

    parsed = await parse(engine(provider, Clock(), max_wait_s=0.05), FakeJob())

    assert parsed.page_count == 2
    assert provider.cancels == []


async def test_a_result_that_never_finishes_arriving_keeps_the_remote_job(monkeypatch):
    monkeypatch.setattr(remote_engine, "_FETCH_GRACE_S", 0.05)
    provider = TricklingProvider("fetch", statuses=[RemoteStatus("succeeded")])
    job = FakeJob()

    async with asyncio.timeout(5):
        with pytest.raises(InferenceTimeoutError):
            await parse(engine(provider, Clock(), max_wait_s=0.05), job)

    assert job.ref is not None and job.ref.remote_id == "r-1"
    assert provider.cancels == []


async def test_a_busy_provider_is_waited_out_for_a_result_past_the_deadline_but_not_for_ever():
    def late_fetch(busy: int) -> tuple[ScriptedProvider, Clock, FakeJob]:
        provider = ScriptedProvider(statuses=[RemoteStatus("succeeded")])
        fetch, refusals = provider.fetch_result, [RemoteProviderBusyError("429", retry_after=100)] * busy

        async def busy_first(remote_id, **kw):
            if refusals:
                raise refusals.pop()
            return await fetch(remote_id, **kw)

        provider.fetch_result = busy_first  # type: ignore[method-assign]
        return provider, Clock(T0 + timedelta(hours=2)), FakeJob(ref=RemoteRef("fake", "r-old", T0, 1))

    provider, clock, job = late_fetch(busy=2)
    assert (await parse(engine(provider, clock, max_wait_s=3600), job)).page_count == 2
    assert clock.sleeps == [100, 100]

    provider, clock, job = late_fetch(busy=50)
    with pytest.raises(RemoteProviderBusyError):
        await parse(engine(provider, clock, max_wait_s=3600), job)
    assert sum(clock.sleeps) < 300


async def test_a_job_that_succeeded_is_fetched_by_an_attempt_past_the_deadline():
    clock = Clock(T0 + timedelta(hours=2))
    provider = ScriptedProvider(statuses=[RemoteStatus("succeeded")])
    job = FakeJob(attempt_=4, ref=RemoteRef("fake", "r-old", T0, 3))

    parsed = await parse(engine(provider, clock, max_wait_s=3600), job)

    assert parsed.page_count == 2
    assert (provider.fetches, provider.submits, provider.cancels) == (["r-old"], [], [])


async def test_the_wait_counts_from_the_first_submission_across_attempts():
    clock = Clock(T0 + timedelta(hours=2))
    provider = ScriptedProvider(statuses=[RemoteStatus("running")])
    job = FakeJob(attempt_=4, ref=RemoteRef("fake", "r-old", T0, 3))

    with pytest.raises(RemoteParseTimeoutError):
        await parse(engine(provider, clock, max_wait_s=3600), job)

    assert provider.status_calls == ["r-old"]
    assert provider.cancels == ["r-old"]
    assert clock.sleeps == []


async def test_a_cancel_seen_while_waiting_cancels_the_remote_job_once():
    provider = ScriptedProvider(statuses=[RemoteStatus("running")])
    job = FakeJob()
    clock = Clock()

    async def cancel_on_second_poll(seconds: float) -> None:
        await Clock.sleep(clock, seconds)
        job.cancel = True

    eng = RemoteParsingEngine(provider, settings(), fetch_image=Images(), now=clock.now, sleep=cancel_on_second_poll)
    with pytest.raises(RemoteParseCancelledError) as raised:
        await parse(eng, job)

    assert provider.cancels == ["r-1"]
    assert classify_failure(raised.value).error_code == "cancelled"


@pytest.mark.parametrize("where", ["between polls", "during a poll", "during the fetch"])
async def test_a_parse_whose_task_is_cancelled_leaves_the_remote_job_to_the_next_attempt(where):
    """Its worker lost the lease, or is stopping: another attempt resumes the remote job."""
    started = asyncio.Event()

    async def block(*_args, **_kwargs):
        started.set()
        await asyncio.Event().wait()

    provider = ScriptedProvider(statuses=[RemoteStatus("running" if where == "between polls" else "succeeded")])
    if where == "during a poll":
        provider.status = block  # type: ignore[method-assign]
    if where == "during the fetch":
        provider.fetch_result = block  # type: ignore[method-assign]
    job = FakeJob()
    eng = RemoteParsingEngine(provider, settings(), fetch_image=Images(), now=Clock().now, sleep=block)
    task = asyncio.create_task(parse(eng, job))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert provider.cancels == []
    assert job.ref == RemoteRef("fake", "r-1", T0, 2)


async def test_a_remote_id_that_cannot_be_stored_is_cancelled_remotely():
    provider = ScriptedProvider()
    job = FakeJob(save_error=RuntimeError("attempt 2 no longer holds the job"))

    with pytest.raises(RuntimeError):
        await parse(engine(provider, Clock()), job)

    assert provider.cancels == ["r-1"]
    assert provider.status_calls == []


# -- the source -------------------------------------------------------------


async def test_a_store_that_signs_urls_hands_the_provider_a_url():
    provider = ScriptedProvider(modes=frozenset({"url", "upload"}))
    store = FakeStore(url="https://s3.example/originals/report.pdf?sig=1")

    await parse(
        engine(provider, Clock(), store=store, source_url_ttl_s=600), FakeJob(), pdf(object_key="originals/x.pdf")
    )

    source = provider.submits[0][0]
    assert (source.mode, source.url, source.mime_type) == ("url", store.url, "application/pdf")
    assert (source.size, source.sha256) == (len(store.data), store.sha256)
    assert store.presigned == [("originals/x.pdf", 600)]


async def test_a_url_source_takes_the_uploads_sha256_when_the_store_keeps_none():
    provider = ScriptedProvider(modes=frozenset({"url"}))
    store = FakeStore(url="https://s3.example/originals/report.pdf?sig=1", sha256=None)
    document = pdf(object_key="originals/x.pdf", metadata={"content_sha256": "cd" * 32})

    await parse(engine(provider, Clock(), store=store), FakeJob(), document)
    await parse(engine(provider, Clock(), store=store), FakeJob(id_="job-2"), pdf(object_key="originals/x.pdf"))

    assert [source.sha256 for source, _, _ in provider.submits] == ["cd" * 32, None]


async def test_a_store_that_cannot_sign_streams_the_object_instead():
    provider = ScriptedProvider(modes=frozenset({"url", "upload"}))
    store = FakeStore(url=None)

    await parse(engine(provider, Clock(), store=store), FakeJob(), pdf(object_key="originals/x.pdf", raw_bytes=None))

    assert provider.submits[0][0].mode == "upload"
    assert provider.uploaded == [b"%PDF-1.7 stored"]


async def test_a_file_without_an_object_streams_from_its_path(tmp_path: Path):
    path = tmp_path / "attachment.pdf"
    path.write_bytes(b"x" * 3_000_000)
    provider = ScriptedProvider()

    await parse(engine(provider, Clock()), FakeJob(), pdf(raw_bytes=None, source_path=str(path)))

    assert provider.uploaded == [b"x" * 3_000_000]


async def test_the_key_mode_needs_a_shared_bucket():
    provider = ScriptedProvider(modes=frozenset({"key"}))
    document = pdf(object_key="originals/x.pdf")

    with pytest.raises(ConfigError):
        await parse(engine(provider, Clock()), FakeJob(), document)

    await parse(engine(provider, Clock(), shared_bucket=True), FakeJob(), document)
    assert provider.submits[0][0].key == "originals/x.pdf"


# -- checks before indexing -------------------------------------------------


def _with(**kw) -> Callable[[], RemoteOutput]:
    base = two_pages()
    return lambda: RemoteOutput(**({"pages": base.pages, "images": base.images} | kw))


@pytest.mark.parametrize(
    "output",
    [
        pytest.param(_with(pages=[], images=[]), id="no pages"),
        pytest.param(_with(pages=[RemotePage(1, "a"), RemotePage(3, "c")], images=[]), id="a page missing"),
        pytest.param(_with(pages=[RemotePage(2, "b"), RemotePage(1, "a")], images=[]), id="pages out of order"),
        pytest.param(_with(page_count=3), id="page count disagrees"),
        pytest.param(
            _with(pages=[RemotePage(1, "![](img-1)"), RemotePage(2, "![](img-1) ![](img-2)")]), id="ref in two pages"
        ),
        pytest.param(_with(images=[RemoteImage(ref="![](nowhere)", data=PNG)]), id="ref not in the text"),
        pytest.param(_with(images=[RemoteImage(ref="", data=PNG)]), id="empty ref"),
        pytest.param(_with(images=[RemoteImage(ref="![](img-1)", data=b"x" * 101)]), id="inline image over the cap"),
        pytest.param(_with(images=[RemoteImage(ref="![](img-1)", data=b"")]), id="empty inline image"),
        pytest.param(
            _with(images=[RemoteImage(ref="![](img-1)", url="http://169.254.169.254/latest/meta-data")]),
            id="image host not allowed",
        ),
        pytest.param(_with(images=[RemoteImage(ref="![](img-1)", url="file:///etc/passwd")]), id="not http"),
        pytest.param(_with(images=[RemoteImage(ref="![](img-1)")]), id="image with neither bytes nor url"),
        pytest.param(_with(images=[RemoteImage(ref="![](img-1)", data=PNG, mime_type="text/html")]), id="not an image"),
    ],
)
async def test_a_result_breaking_a_rule_is_invalid_and_nothing_is_indexed(output):
    provider = ScriptedProvider(output=output)

    with pytest.raises(RemoteInvalidResultError) as raised:
        await parse(engine(provider, Clock(), max_image_bytes=100), FakeJob())

    failure = classify_failure(raised.value)
    assert (failure.error_code, failure.retryable) == ("remote_invalid_result", False)


async def test_a_refused_image_host_is_named_without_the_rest_of_its_presigned_url():
    url = "https://user:pass@other.internal:9000/r/img-1.png?X-Amz-Signature=abc123"
    output = _with(images=[RemoteImage(ref="![](img-1)", url=url)])

    with pytest.raises(RemoteInvalidResultError) as raised:
        await parse(engine(ScriptedProvider(output=output), Clock()), FakeJob())

    assert "'https://other.internal:9000'" in str(raised.value)
    assert not any(secret in str(raised.value) for secret in ("pass", "img-1.png", "abc123"))


async def test_too_many_images_is_invalid():
    with pytest.raises(RemoteInvalidResultError):
        await parse(engine(ScriptedProvider(), Clock(), max_images=1), FakeJob())


async def test_a_downloaded_image_over_the_cap_is_invalid():
    with pytest.raises(RemoteInvalidResultError):
        await parse(engine(ScriptedProvider(), Clock(), images=Images(data=b"x" * 101), max_image_bytes=100), FakeJob())


async def test_a_downloaded_image_served_empty_is_invalid():
    with pytest.raises(RemoteInvalidResultError, match="served empty"):
        await parse(engine(ScriptedProvider(), Clock(), images=Images(data=b"")), FakeJob())


async def test_one_image_failing_stops_the_other_downloads():
    started: list[str] = []
    stopped: list[str] = []

    async def fetch(url, *, max_bytes):
        started.append(url)
        if len(started) == 8:
            return b"", "image/png"
        try:
            await asyncio.Event().wait()
        finally:
            stopped.append(url)

    refs = [f"![](img-{n})" for n in range(12)]
    output = RemoteOutput(
        pages=[RemotePage(1, " ".join(refs))],
        images=[RemoteImage(ref=ref, url=f"http://gateway.internal/{n}.png") for n, ref in enumerate(refs)],
    )

    with pytest.raises(RemoteInvalidResultError, match="served empty"):
        await parse(engine(ScriptedProvider(output=output), Clock(), images=fetch), FakeJob())

    # Every other download is over by the time the parse fails, the one that took the freed slot
    # included, and those still waiting for a slot never start.
    assert sorted(stopped) == sorted(url for url in started if url != started[7])
    assert len(started) <= 9


async def test_a_result_over_the_size_cap_is_invalid():
    provider = ScriptedProvider()
    provider.fetch_result = lambda remote_id, *, max_bytes: _raw(size=max_bytes + 1)  # type: ignore[method-assign]

    with pytest.raises(RemoteInvalidResultError):
        await parse(engine(provider, Clock()), FakeJob())


async def _raw(size: int) -> RawResult:
    return RawResult(data="big", size=size)


async def test_a_result_the_adapter_cannot_read_is_invalid():
    def broken() -> RemoteOutput:
        raise KeyError("pages")

    with pytest.raises(RemoteInvalidResultError):
        await parse(engine(ScriptedProvider(output=broken), Clock()), FakeJob())


async def test_images_nothing_will_read_are_not_downloaded():
    images = Images()

    result = await parse(engine(ScriptedProvider(), Clock(), images=images), FakeJob(), pdf(extract_images=False))

    assert images.urls == []
    assert [(i.metadata["markdown_ref"], i.image_bytes) for i in result.images] == [
        ("![](img-1)", b""),
        ("![](img-2)", b""),
    ]


async def test_an_image_host_may_be_allowed_with_its_port():
    images = Images()

    await parse(
        engine(ScriptedProvider(), Clock(), images=images, image_hosts=frozenset({"gateway.internal:9000"})), FakeJob()
    )

    assert images.urls == ["http://gateway.internal:9000/r/img-2.png"]


# -- concurrency ------------------------------------------------------------


async def test_no_more_remote_jobs_than_max_in_flight_at_once():
    in_flight = peak = 0
    release = asyncio.Event()

    class Slow(ScriptedProvider):
        async def submit(self, source, model, idempotency_key, *, max_bytes):
            nonlocal in_flight, peak
            in_flight += 1
            peak = max(peak, in_flight)
            await release.wait()
            in_flight -= 1
            return await super().submit(source, model, idempotency_key, max_bytes=max_bytes)

    eng = engine(Slow(statuses=[RemoteStatus("succeeded")]), Clock(), max_in_flight=2)
    tasks = [asyncio.create_task(parse(eng, FakeJob(id_=f"job-{n}"))) for n in range(5)]
    for _ in range(10):
        await asyncio.sleep(0)
    release.set()
    await asyncio.gather(*tasks)

    assert peak == 2


# -- the job binding --------------------------------------------------------


def test_a_bound_job_is_current_only_inside_its_block():
    outer, inner = FakeJob(id_="outer"), FakeJob(id_="inner")

    with bind_parse_job(outer):
        with bind_parse_job(inner):
            assert current_parse_job() is inner
        with bind_parse_job(None):
            assert current_parse_job() is outer
        assert current_parse_job() is outer
    assert current_parse_job() is None


def test_a_remote_ref_needs_an_aware_time():
    with pytest.raises(ValueError):
        RemoteRef("fake", "r", datetime(2026, 12, 16), 1)


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"remote_id": None, "result": None}, "exactly one"),
        ({"remote_id": "r", "result": RawResult("x")}, "exactly one"),
    ],
)
def test_a_submission_gives_an_id_or_a_result(kwargs, message):
    with pytest.raises(ValueError, match=message):
        Submitted(**kwargs)


def test_a_source_carries_what_its_mode_needs():
    with pytest.raises(ValueError, match="url"):
        Source(mode="url", filename="a.pdf")
    with pytest.raises(ValueError, match="open_stream"):
        Source(mode="upload", filename="a.pdf")
    with pytest.raises(ValueError, match="size"):
        Source(mode="url", filename="a.pdf", url="https://s3.example/a.pdf")
