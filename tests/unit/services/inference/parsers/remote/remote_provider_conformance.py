"""The remote-parsing contract as tests: every provider adapter must pass all of them.

Not collected on its own (the name doesn't start with ``test_``). An adapter's
test module subclasses :class:`RemoteProviderConformance` and provides the
``stub`` fixture: a :class:`ProviderStub`, the adapter wired to a stub of its
provider's API that a test can script::

    class TestOpenRagV1Conformance(RemoteProviderConformance):
        @pytest.fixture
        def stub(self):
            return OpenRagV1Stub()

Each case runs a parse end to end, through the remote-parsing engine, the
adapter and the stub, on a fake clock and a fake queue job: what a job sees
when the provider answers this way. What only one adapter does is tested in
that adapter's own module, not here.

The cases are written for a job API (``kind="async"``): a remote job
submitted, stored, polled and resumed. A ``sync`` provider answers in one
request and stores no job, so the first ``sync`` adapter keeps the document and
result cases and sets the polling ones aside for its kind.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Literal, Protocol

import pytest
from core.indexing.parsers.parse_job import ParseJob, RemoteRef, bind_parse_job
from core.models.document import Document, ProcessedDocument
from core.ports.object_store import ObjectStore
from core.ports.remote_provider import RemoteProvider
from core.utils.exceptions import (
    RemoteInvalidResultError,
    RemoteParseCancelledError,
    RemoteParseFailedError,
    RemoteParseTimeoutError,
)
from core.utils.failure_kind import classify_failure
from services.inference.parsers.remote.engine import ImageFetcher, RemoteEngineSettings, RemoteParsingEngine

T0 = datetime(2026, 12, 21, 9, 0, tzinfo=UTC)

Operation = Literal["submit", "status"]
BrokenResult = Literal["missing_page", "ref_twice", "foreign_image_host"]


class ProviderStub(Protocol):
    """An adapter wired to a scriptable stub of its provider's API.

    By default a remote job runs one poll, then succeeds, and its result is
    :attr:`expected_pages`, with each ref of :attr:`expected_refs` an image
    served from a host in :attr:`image_hosts`.
    """

    provider: RemoteProvider
    fetch_image: ImageFetcher
    object_store: ObjectStore | None
    image_hosts: frozenset[str]
    expected_pages: list[str]
    expected_refs: list[str]

    def document(self) -> Document:
        """The file to parse, in whatever form the stub's source mode needs."""

    def created(self) -> int:
        """How many remote jobs the provider created: each one a parse."""

    def cancels(self) -> int:
        """How many cancels the provider received."""

    def run_for(self, polls: int) -> None:
        """A remote job reports running for ``polls`` polls, then succeeds."""

    def fail_next(self, *, retryable: bool) -> str:
        """The next remote job fails, the provider saying whether a new one may succeed; its code."""

    def busy_next(self, operation: Operation, retry_after: float) -> None:
        """The next ``operation`` is refused as busy (a ``429``), with this ``Retry-After``."""

    def unavailable_next(self, operation: Operation) -> None:
        """The next ``operation`` finds the provider down (a ``503``, a cold start)."""

    def lose_next_job(self) -> None:
        """The provider loses the next remote job polled, as past its retention."""

    def break_result(self, kind: BrokenResult) -> None:
        """Results break a rule indexing depends on, one way."""


class Clock:
    """``now`` and ``sleep`` on one fake timeline: a sleep moves time forward."""

    def __init__(self) -> None:
        self.t = T0
        self.sleeps: list[float] = []
        self.die_at_sleep: int | None = None

    def now(self) -> datetime:
        return self.t

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        if self.die_at_sleep is not None and len(self.sleeps) >= self.die_at_sleep:
            # The worker lost its lease or shut down while it waited.
            raise asyncio.CancelledError
        self.t += timedelta(seconds=seconds)
        await asyncio.sleep(0)


@dataclass
class QueueJob(ParseJob):
    """A queue job's row as one attempt sees it; :meth:`next_attempt` is the next claim."""

    id_: str = "job-1"
    attempt_: int = 1
    ref: RemoteRef | None = None
    cancel: bool = False
    save_errors: list[BaseException] = field(default_factory=list)

    @property
    def job_id(self) -> str:
        return self.id_

    @property
    def attempt(self) -> int:
        return self.attempt_

    def remote_ref(self) -> RemoteRef | None:
        return self.ref

    async def save_remote_ref(self, ref: RemoteRef | None) -> None:
        if self.save_errors:
            raise self.save_errors.pop(0)
        self.ref = ref

    def cancel_requested(self) -> bool:
        return self.cancel

    def next_attempt(self) -> QueueJob:
        return QueueJob(id_=self.id_, attempt_=self.attempt_ + 1, ref=self.ref)


class RemoteProviderConformance:
    """The cases every adapter passes. See the module docstring."""

    POLL_S = 2.0
    MAX_WAIT_S = 60.0

    # -- helpers ------------------------------------------------------------

    def engine(self, stub: ProviderStub, clock: Clock, **settings) -> RemoteParsingEngine:
        defaults = {"poll_interval_s": self.POLL_S, "max_wait_s": self.MAX_WAIT_S, "image_hosts": stub.image_hosts}
        return RemoteParsingEngine(
            stub.provider,
            RemoteEngineSettings(**(defaults | settings)),
            object_store=stub.object_store,
            fetch_image=stub.fetch_image,
            now=clock.now,
            sleep=clock.sleep,
        )

    async def parse(self, stub: ProviderStub, job: QueueJob, clock: Clock | None = None, **settings):
        with bind_parse_job(job):
            return await self.engine(stub, clock or Clock(), **settings).parse(stub.document())

    def assert_whole(self, stub: ProviderStub, parsed: ProcessedDocument) -> None:
        assert [block.text for block in parsed.text_blocks] == stub.expected_pages
        assert [block.page_number for block in parsed.text_blocks] == list(range(1, len(stub.expected_pages) + 1))
        assert parsed.page_count == len(stub.expected_pages)
        assert [image.metadata["markdown_ref"] for image in parsed.images] == stub.expected_refs
        assert all(image.image_bytes for image in parsed.images)

    # -- the cases ----------------------------------------------------------

    async def test_submit_poll_fetch_gives_the_whole_document(self, stub: ProviderStub):
        stub.run_for(2)
        job = QueueJob()

        parsed = await self.parse(stub, job)

        self.assert_whole(stub, parsed)
        assert stub.created() == 1
        assert job.ref is not None and job.ref.provider == stub.provider.name

    async def test_a_worker_dead_after_submitting_never_has_two_parses_indexed(self, stub: ProviderStub):
        job = QueueJob(save_errors=[asyncio.CancelledError()])

        with pytest.raises(asyncio.CancelledError):
            await self.parse(stub, job)
        assert job.ref is None

        parsed = await self.parse(stub, job.next_attempt())

        self.assert_whole(stub, parsed)
        assert stub.created() in (1, 2)

    async def test_a_worker_dead_while_polling_is_resumed_without_submitting_again(self, stub: ProviderStub):
        stub.run_for(3)
        job = QueueJob()
        dying = Clock()
        dying.die_at_sleep = 1

        with pytest.raises(asyncio.CancelledError):
            await self.parse(stub, job, dying)
        assert job.ref is not None

        parsed = await self.parse(stub, job.next_attempt())

        self.assert_whole(stub, parsed)
        assert stub.created() == 1
        assert stub.cancels() == 0

    async def test_a_remote_job_gone_is_submitted_again(self, stub: ProviderStub):
        stub.lose_next_job()

        parsed = await self.parse(stub, QueueJob())

        self.assert_whole(stub, parsed)
        assert stub.created() == 2

    @pytest.mark.parametrize(("retryable", "error_code"), [(True, "dependency_unavailable"), (False, "unexpected")])
    async def test_a_failed_remote_job_follows_the_providers_word(self, stub: ProviderStub, retryable, error_code):
        code = stub.fail_next(retryable=retryable)
        job = QueueJob()

        with pytest.raises(RemoteParseFailedError) as raised:
            await self.parse(stub, job)

        failure = classify_failure(raised.value)
        assert (failure.error_code, failure.retryable) == (error_code, retryable)
        assert code in str(raised.value)
        # The next attempt submits anew rather than reading the failure back.
        assert job.ref is None

    @pytest.mark.parametrize("operation", ["submit", "status"])
    async def test_a_busy_provider_is_waited_out_without_a_failure(self, stub: ProviderStub, operation):
        stub.busy_next(operation, 7)
        clock = Clock()

        parsed = await self.parse(stub, QueueJob(), clock)

        self.assert_whole(stub, parsed)
        assert 7.0 in clock.sleeps
        assert stub.created() == 1

    @pytest.mark.parametrize("operation", ["submit", "status"])
    async def test_a_cold_start_is_an_outage_the_next_attempt_gets_past(self, stub: ProviderStub, operation):
        stub.unavailable_next(operation)
        job = QueueJob()

        with pytest.raises(Exception) as raised:
            await self.parse(stub, job)
        failure = classify_failure(raised.value)
        assert (failure.error_code, failure.retryable) == ("dependency_unavailable", True)

        parsed = await self.parse(stub, job.next_attempt())

        self.assert_whole(stub, parsed)
        assert stub.created() == 1

    async def test_a_cancel_seen_while_waiting_cancels_the_remote_job_once(self, stub: ProviderStub):
        stub.run_for(10)
        job = QueueJob()
        clock = Clock()

        async def cancel_on_second_sleep(seconds: float) -> None:
            await Clock.sleep(clock, seconds)
            if len(clock.sleeps) == 2:
                job.cancel = True

        clock.sleep = cancel_on_second_sleep  # type: ignore[method-assign]

        with pytest.raises(RemoteParseCancelledError) as raised:
            await self.parse(stub, job, clock)

        assert classify_failure(raised.value).error_code == "cancelled"
        assert stub.cancels() == 1

    async def test_a_job_past_max_wait_is_cancelled_remotely_and_times_out(self, stub: ProviderStub):
        stub.run_for(10**6)
        job = QueueJob()

        with pytest.raises(RemoteParseTimeoutError) as raised:
            await self.parse(stub, job)

        assert classify_failure(raised.value).error_code == "remote_timeout"
        assert stub.cancels() == 1
        assert job.ref is None

    @pytest.mark.parametrize("kind", ["missing_page", "ref_twice", "foreign_image_host"])
    async def test_a_result_breaking_a_rule_indexes_nothing(self, stub: ProviderStub, kind):
        stub.break_result(kind)

        with pytest.raises(RemoteInvalidResultError) as raised:
            await self.parse(stub, QueueJob())

        assert classify_failure(raised.value).error_code == "remote_invalid_result"

    async def test_an_image_over_the_size_cap_indexes_nothing(self, stub: ProviderStub):
        with pytest.raises(RemoteInvalidResultError):
            await self.parse(stub, QueueJob(), max_image_bytes=8)
