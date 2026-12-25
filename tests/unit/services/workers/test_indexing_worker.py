"""The queue worker's heartbeat, identity and decisions, without a database."""

from __future__ import annotations

import asyncio
import re
import threading
import time
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import MagicMock

import pytest
import services.workers.indexing_worker as indexing_worker_module
from core.models.catalog import DocumentStatus, IndexationJob
from core.ports.task_state import TaskRef
from services.workers.indexing_worker import (
    ENGINE_CLOSE_GRACE_SECONDS,
    REROUTE_DELAY_SECONDS,
    Heartbeat,
    QueueWorker,
    _Run,
    new_lease_owner,
)


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class _Repo:
    """Answers each heartbeat with the next scripted answer: a dict, or an exception to raise.

    An answer may be ``(answer, seconds)``: the call then takes that long on the clock.
    """

    def __init__(self, answers: list[Any], clock: _Clock) -> None:
        self.answers = answers
        self.clock = clock
        self.calls: list[dict[str, Any]] = []
        self.done = threading.Event()

    async def heartbeat_jobs(self, **kwargs: Any) -> dict[str, bool]:
        self.calls.append(kwargs)
        answer = self.answers.pop(0) if self.answers else {}
        if not self.answers:
            self.done.set()
        if isinstance(answer, tuple):
            answer, seconds = answer
            self.clock.now += seconds
        if isinstance(answer, BaseException):
            raise answer
        return answer


class _ClockedStop:
    """The heartbeat's stop event, waiting on the test's clock: each wait moves it on by the time asked."""

    def __init__(self, clock: _Clock, waits: list[float]) -> None:
        self.clock = clock
        self.waits = waits
        self.stopped = False

    def wait(self, timeout: float) -> bool:
        if not self.stopped:
            self.waits.append(timeout)
            self.clock.now += timeout
            time.sleep(0.001)  # lets the test's thread run
        return self.stopped

    def set(self) -> None:
        self.stopped = True


def _heartbeat(repo: _Repo, clock: _Clock, claims: list[tuple[str, int]], *, tick: float = 0.0, **kwargs: Any):
    """``tick`` moves the clock on at each round, as the interval passing would."""
    renewed: list[tuple[list[tuple[str, int]], dict[str, bool]]] = []
    fenced: list[float] = []
    closed = threading.Event()

    async def open_repository():
        async def close() -> None:
            closed.set()

        return repo, close

    def held() -> list[tuple[str, int]]:
        clock.now += tick
        return list(claims)

    options = {"lease_seconds": 90, "interval_seconds": 0.01, **kwargs}
    heartbeat = Heartbeat(
        open_repository,
        owner="host-1-abcd",
        claims=held,
        on_renewed=lambda sent, answer: renewed.append((sent, answer)),
        on_self_fence=lambda: fenced.append(clock.now),
        monotonic=clock,
        **options,
    )
    return heartbeat, renewed, fenced, closed


def test_the_lease_owner_is_unique_per_process_start() -> None:
    owner = new_lease_owner()

    assert re.fullmatch(r".+-\d+-[0-9a-f]{8}", owner)
    assert new_lease_owner() != owner


def test_it_renews_every_held_claim_in_one_call_and_hands_over_the_answer() -> None:
    clock = _Clock()
    repo = _Repo([{"job-1": False, "job-2": True}], clock)
    heartbeat, renewed, fenced, closed = _heartbeat(repo, clock, [("job-1", 1), ("job-2", 3)], tick=30)

    heartbeat.start()
    assert repo.done.wait(5)
    heartbeat.stop()

    assert repo.calls[0] == {"claims": [("job-1", 1), ("job-2", 3)], "owner": "host-1-abcd", "lease_seconds": 90}
    assert renewed[0] == ([("job-1", 1), ("job-2", 3)], {"job-1": False, "job-2": True})
    assert fenced == []
    assert closed.wait(5)


def test_a_full_lease_without_a_renewal_fences_the_worker_once() -> None:
    """90 s without a successful heartbeat, a full lease, stops every job."""
    clock = _Clock()
    down = ConnectionError("database unreachable")
    repo = _Repo([down, down, {"job-1": False}], clock)
    heartbeat, renewed, fenced, _ = _heartbeat(repo, clock, [("job-1", 1)], tick=30)

    heartbeat.start()
    assert repo.done.wait(5)
    heartbeat.stop()

    assert fenced == [90]  # a full lease after the start, the last time it held a lease
    # repo.done only says the last scripted reply was taken; the heartbeat may run
    # one more round (its fake answers {}) before stop() lands, so assert the
    # scripted renewal, not the exact list.
    assert renewed[0] == ([("job-1", 1)], {"job-1": False})


def test_failures_shorter_than_a_lease_do_not_fence() -> None:
    clock = _Clock()
    down = ConnectionError("blip")
    repo = _Repo([down, {"job-1": False}, down, {"job-1": False}], clock)
    heartbeat, _, fenced, _ = _heartbeat(repo, clock, [("job-1", 1)], tick=30)

    heartbeat.start()
    assert repo.done.wait(5)
    heartbeat.stop()

    assert fenced == []


def test_after_a_failure_it_fences_at_the_leases_deadline_not_at_the_next_round() -> None:
    """Renewed at 30 s; a failure at 60, then one at 90 that takes 25 s: the lease runs out at 120.

    Waiting a full interval after each failure would only fence at the round
    after 145 s, while the sweeper may already have reclaimed the job.
    """
    clock = _Clock()
    down = ConnectionError("database unreachable")
    repo = _Repo([{"job-1": False}, down, (down, 25.0), {"job-1": False}], clock)
    waits: list[float] = []
    heartbeat, _, fenced, _ = _heartbeat(repo, clock, [("job-1", 1)], interval_seconds=30.0)
    heartbeat._stop = _ClockedStop(clock, waits)

    heartbeat.start()
    assert repo.done.wait(5)
    heartbeat.stop()

    assert fenced == [120.0]
    assert waits[:4] == [30.0, 30.0, 30.0, 5.0]


def test_a_renewal_still_pending_at_the_deadline_is_abandoned() -> None:
    """A database that stops answering mid-call: the call is cut at the lease's deadline, then the worker fences."""
    renewed_once = threading.Event()
    fenced: list[float] = []

    class _Hanging:
        async def heartbeat_jobs(self, **_kwargs: Any) -> dict[str, bool]:
            if not renewed_once.is_set():
                renewed_once.set()
                return {"job-1": False}
            await asyncio.sleep(30)
            return {}

    async def open_repository():
        async def close() -> None:
            return None

        return _Hanging(), close

    started = time.monotonic()
    heartbeat = Heartbeat(
        open_repository,
        owner="o",
        claims=lambda: [("job-1", 1)],
        on_renewed=lambda *_: None,
        on_self_fence=lambda: fenced.append(time.monotonic() - started),
        lease_seconds=1,
        interval_seconds=0.05,
        self_fence_after_seconds=0.4,
    )

    heartbeat.start()
    deadline = time.monotonic() + 5
    while not fenced and time.monotonic() < deadline:
        time.sleep(0.02)
    heartbeat.stop(timeout=5)

    assert fenced and fenced[0] < 1.5


def test_holding_nothing_is_never_fenced() -> None:
    clock = _Clock()
    repo = _Repo([], clock)
    heartbeat, renewed, fenced, _ = _heartbeat(repo, clock, [], tick=30)

    heartbeat.start()
    threading.Event().wait(0.1)
    heartbeat.stop()

    assert repo.calls == [] and renewed == [] and fenced == []


def test_start_raises_when_the_heartbeat_cannot_connect() -> None:
    async def open_repository():
        raise OSError("connection refused")

    heartbeat = Heartbeat(
        open_repository, owner="o", claims=list, on_renewed=lambda *_: None, on_self_fence=lambda: None
    )

    with pytest.raises(OSError, match="connection refused"):
        heartbeat.start()


def test_a_heartbeat_thread_that_dies_says_so() -> None:
    """The review's note: a thread ended by an unexpected error renews nothing more, and the worker must know."""
    failed: list[BaseException] = []
    closed = threading.Event()
    rounds: list[list[tuple[str, int]]] = [[("job-1", 1)]]

    def claims() -> list[tuple[str, int]]:
        if not rounds:
            raise LookupError("claims vanished")  # an error the loop doesn't expect
        return rounds.pop()

    async def open_repository():
        async def close() -> None:
            closed.set()

        class _Ok:
            async def heartbeat_jobs(self, **_kwargs: Any) -> dict[str, bool]:
                return {"job-1": False}

        return _Ok(), close

    heartbeat = Heartbeat(
        open_repository,
        owner="o",
        claims=claims,
        on_renewed=lambda *_: None,
        on_self_fence=lambda: None,
        on_failed=failed.append,
        interval_seconds=0.01,
    )

    heartbeat.start()
    assert closed.wait(5)
    heartbeat.stop()

    assert [type(error) for error in failed] == [LookupError]


# --- The worker's decisions, with scripted repositories ------------------------------


class _IndexingWorker:
    def __init__(self) -> None:
        self.stage_writer_closed = False

    async def close_stage_writer(self) -> None:
        self.stage_writer_closed = True


class _Runtime:
    def __init__(self) -> None:
        self.lifecycle: list = []
        #: The lane this worker's settings route every file to.
        self.lane = "cpu"
        self.routed: list[tuple[Any, ...]] = []

    def lane_for(self, filename, mimetype, indexation_config) -> str:
        self.routed.append((filename, mimetype, indexation_config))
        return self.lane

    def build_worker(self, task_state, *, max_active_tasks: int) -> object:
        self.max_active_tasks = max_active_tasks
        return _IndexingWorker()

    async def start(self, lanes) -> None:
        self.lifecycle.append(("start", list(lanes)))

    async def close(self, grace: float) -> None:
        self.lifecycle.append(("close", grace))


def _queue_worker(**kwargs: Any) -> QueueWorker:
    async def open_repository():
        raise AssertionError("not started")

    options = {"lanes": ["cpu"], "concurrency": 2, **kwargs}
    return QueueWorker(
        runtime=_Runtime(),
        job_repo=object(),
        document_repo=object(),
        vector_store=object(),
        open_heartbeat_repository=open_repository,
        **options,
    )


@pytest.mark.parametrize(("kwargs", "message"), [({"lanes": []}, "lane"), ({"concurrency": 0}, "one job")])
def test_a_worker_needs_a_lane_and_a_slot(kwargs, message) -> None:
    with pytest.raises(ValueError, match=message):
        _queue_worker(**kwargs)


def _job(attempt: int = 2, job_id: str = "job-1") -> IndexationJob:
    return IndexationJob(id=job_id, partition="p", file_id="f1", attempt=attempt, lane="cpu", object_key="k")


def _run_of(attempt: int = 2) -> _Run:
    return _Run(job=_job(attempt))


def _register(worker: QueueWorker, run: _Run) -> _Run:
    worker._runs[(run.job.id, run.job.attempt)] = run
    return run


@pytest.mark.asyncio
async def test_a_cancel_request_marks_the_run_and_a_stale_answer_is_ignored() -> None:
    worker = _queue_worker()
    current = _register(worker, _run_of(2))

    worker._on_renewed([("job-1", 1)], {"job-1": True})  # an answer about an earlier attempt
    assert not current.cancel_requested

    worker._on_renewed([("job-1", 2)], {"job-1": True})
    assert current.cancel_requested


@pytest.mark.asyncio
async def test_self_fencing_stops_every_run() -> None:
    worker = _queue_worker()
    blocker = asyncio.Event()
    runs = []
    for index in (1, 2):
        run = _register(worker, _Run(job=_job(1, f"job-{index}")))
        run.task = asyncio.create_task(blocker.wait())
        runs.append(run)

    worker._on_self_fence()
    await asyncio.gather(*(run.task for run in runs), return_exceptions=True)

    assert [run.stopped_by for run in runs] == ["self_fenced", "self_fenced"]
    assert all(run.task.cancelled() for run in runs)


def _leases_lost() -> float:
    from core.observability.queue_metrics import JOB_LEASE_LOST_TOTAL

    return sum(s.value for m in JOB_LEASE_LOST_TOTAL.collect() for s in m.samples if s.name.endswith("_total"))


@pytest.mark.asyncio
@pytest.mark.parametrize(("reason", "counted"), [("lost", 1), ("self_fenced", 1), ("shutdown", 0)])
async def test_a_stopped_run_counts_one_lost_lease_unless_the_worker_shuts_down(reason: str, counted: int) -> None:
    worker = _queue_worker()
    run = _register(worker, _run_of())
    run.task = asyncio.create_task(asyncio.Event().wait())
    before = _leases_lost()

    worker._stop_run(run, reason)
    worker._stop_run(run, reason)  # already stopped
    await asyncio.gather(run.task, return_exceptions=True)

    assert _leases_lost() - before == counted


@pytest.mark.asyncio
async def test_a_dead_heartbeat_stops_every_run_and_the_worker() -> None:
    worker = _queue_worker()
    worker._shutdown = asyncio.Event()
    run = _register(worker, _run_of())
    run.task = asyncio.create_task(asyncio.Event().wait())

    worker._on_heartbeat_failed(RuntimeError("thread died"))
    await asyncio.gather(run.task, return_exceptions=True)

    assert run.stopped_by == "self_fenced"
    assert worker._shutdown.is_set()


@pytest.mark.asyncio
async def test_a_worker_whose_heartbeat_died_exits_with_an_error(monkeypatch) -> None:
    worker = _queue_worker()
    monkeypatch.setattr(worker._heartbeat, "start", lambda: worker._call_soon(worker._on_heartbeat_failed, OSError()))
    monkeypatch.setattr(worker._heartbeat, "stop", lambda: None)

    async def claim() -> list:
        return []

    worker._claim = claim

    with pytest.raises(RuntimeError, match="heartbeat stopped"):
        await asyncio.wait_for(worker.run(), 5)


@pytest.mark.asyncio
async def test_a_worker_that_fenced_itself_stops_claiming_and_exits_with_an_error(monkeypatch) -> None:
    """Andy on #1614: with the heartbeat's connection failing for good and the main pool working, a worker that
    went on claiming would fence each new job a lease later, and the sweeper would poison healthy files."""
    worker = _queue_worker()
    monkeypatch.setattr(worker._heartbeat, "start", lambda: worker._call_soon(worker._on_self_fence))
    monkeypatch.setattr(worker._heartbeat, "stop", lambda: None)
    claims: list[int] = []

    async def claim() -> list:
        claims.append(1)
        await asyncio.sleep(0)
        return []

    worker._claim = claim

    with pytest.raises(RuntimeError, match="heartbeat stopped") as raised:
        await asyncio.wait_for(worker.run(), 5)

    assert "fenced itself" in str(raised.value.__cause__)
    assert len(claims) <= 2  # the round under way when the fence landed, at most


class _Jobs:
    def __init__(self, row: Any = None, *, renewed: dict[str, bool] | None = None, raises: bool = False) -> None:
        self.row = row
        self.renewed = renewed if renewed is not None else {}
        self.raises = raises
        self.given_back: list[dict[str, Any]] = []
        self.give_back_error: Exception | None = None
        self.give_back_outcome: DocumentStatus | None = DocumentStatus.QUEUED
        #: Another unfinished job uses the upload's key, as ``upload_release`` reads it.
        self.upload_shared = False
        self.inside_release = False
        self.upload_releases: list[dict[str, Any]] = []
        self.callbacks: list[str] = []
        self.claimed: list[IndexationJob] = []
        self.renewals: list[dict[str, Any]] = []

    async def heartbeat_jobs(self, **kwargs: Any) -> dict[str, bool]:
        self.renewals.append(kwargs)
        if self.raises:
            raise ConnectionError("down")
        return self.renewed

    async def claim_jobs(self, **_kwargs: Any) -> list[IndexationJob]:
        return self.claimed

    async def get_job(self, job_id: str) -> Any:
        return self.row

    async def give_back_job(self, **kwargs: Any) -> DocumentStatus | None:
        if self.give_back_error is not None:
            raise self.give_back_error
        self.given_back.append(kwargs)
        return self.give_back_outcome

    @asynccontextmanager
    async def upload_release(self, **kwargs: Any) -> AsyncIterator[bool]:
        self.upload_releases.append(kwargs)
        self.inside_release = True
        try:
            yield not self.upload_shared
        finally:
            self.inside_release = False

    async def get_queue_callback(self, job_id: str) -> Any:
        from core.ports.job_repo import QueueCallback

        self.callbacks.append(job_id)
        return QueueCallback(
            job_id=job_id,
            callback_url="https://client.example/cb",
            partition="p",
            file_id="f1",
            status="success",
            metadata={},
            callback_token=None,
            failure=None,
        )

    async def clear_queue_callback_token(self, job_id: str) -> bool:
        return True


class _Documents:
    def __init__(self, indexed_by_job: str | None = None) -> None:
        self.indexed_by_job = indexed_by_job

    async def get_indexed_by_job(self, file_id: str, partition: str) -> str | None:
        return self.indexed_by_job


class _Vectors:
    def __init__(self, error: Exception | None = None, *, exists: bool = True) -> None:
        self.error = error
        self.exists = exists
        self.deleted: list[dict[str, Any]] = []
        #: Every delete sent, refused ones included: a test that forbids a delete reads this.
        self.attempted: list[dict[str, Any]] = []

    async def collection_exists(self, name: str) -> bool:
        return self.exists

    async def delete_by_filter(self, filters: dict[str, Any]) -> int:
        self.attempted.append(filters)
        if self.error is not None:
            raise self.error
        self.deleted.append(filters)
        return 0


class _Uploads(_Runtime):
    def __init__(self) -> None:
        super().__init__()
        self.settled: list[tuple[Any, bool]] = []

    async def settle_upload(self, object_key, path, *, succeeded: bool) -> None:
        self.settled.append((object_key, succeeded))


def _row(status: str, *, attempt: int = 2, owner: str | None = "me", error_code: str | None = None) -> Any:
    return IndexationJob(
        id="job-1", status=DocumentStatus(status), attempt=attempt, lease_owner=owner, error_code=error_code, lane="cpu"
    )


def _decider(
    jobs: _Jobs,
    *,
    indexed_by_job: str | None = None,
    sender: Any = None,
    vectors: _Vectors | None = None,
    lanes: Sequence[str] = ("cpu",),
) -> tuple[QueueWorker, Any]:
    async def open_repository():
        raise AssertionError("not started")

    runtime = _Uploads()
    worker = QueueWorker(
        runtime=runtime,
        job_repo=jobs,
        document_repo=_Documents(indexed_by_job),
        vector_store=vectors or _Vectors(),
        lanes=list(lanes),
        concurrency=1,
        open_heartbeat_repository=open_repository,
        owner="me",
        callback_sender=sender,
    )
    return worker, runtime


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("renewed", "raises", "stopped"),
    [
        ({"job-1": False}, False, False),  # a transient miss: renewed now
        ({}, False, True),  # expired, ended or requeued by the sweeper, or another worker's attempt
        ({}, True, True),  # can't tell: presumed lost
    ],
    ids=["renewed-now", "not-renewed", "unreadable"],
)
async def test_a_missed_renewal_is_confirmed_by_renewing_once_more(renewed, raises, stopped) -> None:
    """Against the database's clock: a row ended by the sweeper keeps this attempt's token, so it can't tell."""
    worker, _ = _decider(_Jobs(renewed=renewed, raises=raises))
    run = _register(worker, _run_of())
    stops: list[str] = []
    worker._stop_run = lambda _run, reason: stops.append(reason)

    await worker._confirm_lost(run)

    assert stops == (["lost"] if stopped else [])


@pytest.mark.asyncio
async def test_a_renewal_confirmed_with_a_cancel_marks_the_run() -> None:
    worker, _ = _decider(_Jobs(renewed={"job-1": True}))
    run = _register(worker, _run_of())

    await worker._confirm_lost(run)

    assert run.cancel_requested and run.stopped_by is None


@pytest.mark.asyncio
@pytest.mark.parametrize("when", ["before", "during"])
async def test_a_run_reporting_its_outcome_is_not_stopped(when) -> None:
    """Its own settle ends the lease too: stopping it would cut off its callback."""
    jobs = _Jobs(renewed={})
    worker, _ = _decider(jobs)
    run = _register(worker, _run_of())
    if when == "before":
        run.reporting = True
    else:
        renew = jobs.heartbeat_jobs

        async def settling_meanwhile(**kwargs: Any) -> dict[str, bool]:
            run.reporting = True
            return await renew(**kwargs)

        jobs.heartbeat_jobs = settling_meanwhile
    stops: list[str] = []
    worker._stop_run = lambda _run, reason: stops.append(reason)

    await worker._confirm_lost(run)

    assert stops == []
    assert len(jobs.renewals) == (0 if when == "before" else 1)  # reporting already: no renewal is sent


@pytest.mark.asyncio
@pytest.mark.parametrize(("reason", "given_back"), [("shutdown", True), ("lost", False), ("self_fenced", False)])
async def test_a_stopped_run_removes_its_own_chunks_and_on_shutdown_gives_its_lease_back(reason, given_back) -> None:
    jobs = _Jobs(_row("QUEUED", owner=None))
    worker, _ = _decider(jobs)
    run = _run_of()
    run.stopped_by = reason

    await worker._after_stop(run, MagicMock())

    assert [f["_openrag_indexing_attempt"] for f in worker._vectors.deleted] == [2]
    assert jobs.given_back == ([{"job_id": "job-1", "attempt": 2, "owner": "me"}] if given_back else [])
    assert run.ended is None


@pytest.mark.asyncio
async def test_a_stopped_run_that_committed_keeps_its_chunks() -> None:
    """They are the file's vectors: the next attempt finds the commit and finishes the job."""
    worker, _ = _decider(_Jobs(_row("QUEUED", owner=None)), indexed_by_job="job-1")
    run = _run_of()
    run.stopped_by = "shutdown"
    run.catalog_write_started = True

    await worker._after_stop(run, MagicMock())

    assert worker._vectors.deleted == []


@pytest.mark.asyncio
async def test_a_run_stopped_before_its_catalog_write_removes_its_chunks_whatever_the_catalog_says() -> None:
    """Andy on #1614: attempt 2 is stopped as lost with a write in flight; attempt 3 indexes and commits, so the
    catalog names the job; attempt 2's write lands late. Its chunks were never the file's: it removes them, and only
    them (its attempt), leaving attempt 3's."""
    worker, _ = _decider(_Jobs(_row("QUEUED", owner=None)), indexed_by_job="job-1")
    run = _run_of(attempt=2)
    run.stopped_by = "lost"

    await worker._after_stop(run, MagicMock())

    assert [f["_openrag_indexing_attempt"] for f in worker._vectors.deleted] == [2]


@pytest.mark.asyncio
async def test_a_failed_cleanup_still_gives_the_lease_back() -> None:
    """Separate budgets: a vector store that refuses or hangs doesn't keep the lease out until it expires."""
    jobs = _Jobs(_row("QUEUED", owner=None))
    worker, _ = _decider(jobs, vectors=_Vectors(error=RuntimeError("milvus refused")))
    run = _run_of()
    run.stopped_by = "shutdown"

    await worker._after_stop(run, MagicMock())

    assert jobs.given_back == [{"job_id": "job-1", "attempt": 2, "owner": "me"}]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "settled"),
    [(DocumentStatus.CANCELLED, [("k", False)]), (DocumentStatus.QUEUED, []), (None, [])],
    ids=["ended", "requeued", "stale"],
)
async def test_a_give_back_that_ended_the_job_settles_its_upload(monkeypatch, outcome, settled) -> None:
    """A cancel asked before the commit: the give-back ends it CANCELLED under this attempt's token, and says so
    itself (CodeRabbit on #1614). The job's row isn't read: a read failing after the give-back's commit would lose
    the settlement, with the job already ended."""

    class _Unreadable(_Jobs):
        async def get_job(self, job_id: str) -> Any:
            raise ConnectionResetError("connection lost after the give-back's commit")

    counted: list[str] = []
    monkeypatch.setattr(indexing_worker_module, "record_document_terminal", counted.append)
    jobs = _Unreadable()
    jobs.give_back_outcome = outcome
    worker, runtime = _decider(jobs)
    run = _run_of()
    run.stopped_by = "shutdown"

    await worker._after_stop(run, MagicMock())
    await worker._after_run(run, "/data/x", MagicMock())

    assert run.ended == (DocumentStatus.CANCELLED if outcome == DocumentStatus.CANCELLED else None)
    assert runtime.settled == settled
    # #1601: the give-back's own end is counted, once; no task-state actor sees it.
    assert counted == (["CANCELLED"] if outcome == DocumentStatus.CANCELLED else [])


class _Sent:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.statuses: list[str] = []

    async def __call__(self, url, partition, file_id, status, **kwargs) -> None:
        self.statuses.append(status)
        if self.error is not None:
            raise self.error


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("ended", "callback", "settled"),
    [
        (DocumentStatus.COMPLETED, True, [("k", True)]),
        (DocumentStatus.FAILED, True, [("k", False)]),  # a final failure, or this attempt's own poisoning
        (DocumentStatus.CANCELLED, False, [("k", False)]),
        (None, False, []),  # retried, stale, or ended by the sweeper (which calls back what it poisons)
    ],
    ids=["completed", "failed", "cancelled", "not-by-this-attempt"],
)
async def test_only_a_job_this_attempt_ended_is_called_back_and_its_upload_settled(ended, callback, settled) -> None:
    sent = _Sent()
    worker, runtime = _decider(_Jobs(), sender=sent)
    run = _run_of()
    run.ended = ended

    await worker._after_run(run, "/data/x", MagicMock())

    assert sent.statuses == (["success"] if callback else [])
    assert runtime.settled == settled


@pytest.mark.asyncio
async def test_the_upload_is_settled_even_when_the_callback_fails() -> None:
    worker, runtime = _decider(_Jobs(), sender=_Sent(error=RuntimeError("token cleanup failed")))
    run = _run_of()
    run.ended = DocumentStatus.COMPLETED

    await worker._after_run(run, "/data/x", MagicMock())

    assert runtime.settled == [("k", True)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "ended"),
    [
        ("failed", DocumentStatus.FAILED),
        ("poisoned", DocumentStatus.FAILED),
        ("budget_exhausted", DocumentStatus.FAILED),
        ("cancelled", DocumentStatus.CANCELLED),
        ("requeued", None),
        ("stale", None),
    ],
)
async def test_the_worker_learns_how_its_own_failure_report_ended_the_job(outcome, ended) -> None:
    """Andy's poison case: fail_job poisons at the attempt limit, and the worker sends that error callback."""
    from core.utils.failure_kind import classify_failure

    class _Failing(_Jobs):
        async def fail_job(self, **_kwargs: Any) -> str:
            return outcome

    worker, _ = _decider(_Failing())
    run = _register(worker, _run_of())
    task = TaskRef(task_id="job-1", partition="p", file_id="f1", user_id=1, attempt=2, lease_owner="me")

    await worker._task_state.fail(task, classify_failure(RuntimeError("x")), "tb", "RuntimeError: x")

    assert run.reporting and run.ended == ended


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "ended"),
    [
        ("settled", DocumentStatus.COMPLETED),
        ("stale", None),
        ("committed", None),
        ("deleted", DocumentStatus.CANCELLED),
    ],
)
async def test_the_worker_learns_how_its_own_completion_ended_the_job(outcome, ended) -> None:
    class _Settling(_Jobs):
        async def settle_job(self, **_kwargs: Any) -> str:
            return outcome

    worker, _ = _decider(_Settling())
    run = _register(worker, _run_of())
    task = TaskRef(task_id="job-1", partition="p", file_id="f1", user_id=1, attempt=2, lease_owner="me")

    await worker._task_state.complete(task, [])

    assert run.reporting and run.ended == ended


@pytest.mark.asyncio
async def test_a_first_claim_records_how_long_the_job_waited_in_the_queue(monkeypatch) -> None:
    """#1601: from the enqueue to the first claim, both on the database's clock. A retry waited out its backoff,
    not the queue."""
    from datetime import UTC, datetime, timedelta

    waits: list[tuple[str, datetime]] = []
    monkeypatch.setattr(
        indexing_worker_module, "observe_queue_wait_from", lambda created_at, *, now: waits.append((created_at, now))
    )
    created = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    first = _job(1, "job-1").model_copy(update={"created_at": created, "claimed_at": created + timedelta(seconds=7)})
    retry = _job(2, "job-2").model_copy(update={"created_at": created, "claimed_at": created + timedelta(hours=1)})
    jobs = _Jobs()
    jobs.claimed = [first, retry]
    worker, _ = _decider(jobs)
    worker._concurrency = 2
    worker._shutdown = asyncio.Event()
    started: list[str] = []
    worker._start = lambda job: started.append(job.id)

    assert await worker._claim() == [first, retry]

    assert waits == [(created.isoformat(), created + timedelta(seconds=7))]
    assert started == ["job-1", "job-2"]


@pytest.mark.asyncio
async def test_a_worker_starts_its_ingest_counters_at_zero(monkeypatch) -> None:
    """#1601: a series first scraped at 1 loses that event to ``increase()``."""
    started: list[str] = []
    monkeypatch.setattr(indexing_worker_module, "initialize_ingest_counters", lambda: started.append("ingest"))
    monkeypatch.setattr(indexing_worker_module, "initialize_stage_writer_counters", lambda: started.append("stages"))
    worker = _queue_worker()
    monkeypatch.setattr(worker._heartbeat, "start", lambda: None)
    monkeypatch.setattr(worker._heartbeat, "stop", lambda: None)

    async def claim() -> list:
        worker.request_shutdown()
        return []

    worker._claim = claim

    await asyncio.wait_for(worker.run(), 5)

    assert started == ["ingest", "stages"]


@pytest.mark.asyncio
async def test_jobs_claimed_after_a_shutdown_are_given_back_without_starting() -> None:
    jobs = _Jobs()
    jobs.claimed = [_job(1, "job-1"), _job(3, "job-2")]
    worker, _ = _decider(jobs)
    worker._lane_limits = {"cpu": 2}
    worker._shutdown = asyncio.Event()
    claim = jobs.claim_jobs

    async def shutdown_during_the_claim(**kwargs: Any) -> list[IndexationJob]:
        worker.request_shutdown()
        return await claim(**kwargs)

    jobs.claim_jobs = shutdown_during_the_claim

    assert await worker._claim() == []
    await worker._finish_held()
    assert worker._runs == {}
    assert jobs.given_back == [
        {"job_id": "job-1", "attempt": 1, "owner": "me"},
        {"job_id": "job-2", "attempt": 3, "owner": "me"},
    ]


@pytest.mark.asyncio
async def test_a_claim_that_commits_as_the_run_is_cancelled_gives_its_jobs_back() -> None:
    """Started by nothing, in neither the claims nor the runs: left alone, they wait for their leases to expire."""
    jobs = _Jobs()
    jobs.claimed = [_job(1, "job-1")]
    worker, _ = _decider(jobs)
    worker._lane_limits = {"cpu": 1}
    worker._shutdown = asyncio.Event()
    claiming = asyncio.Event()

    async def claim_that_commits_first(**_kwargs: Any) -> list[IndexationJob]:
        claiming.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            pass  # committed before the cancel reached it
        return jobs.claimed

    jobs.claim_jobs = claim_that_commits_first
    running = asyncio.create_task(worker._claim())
    await asyncio.wait_for(claiming.wait(), 5)
    running.cancel()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(running, 5)

    assert worker._runs == {}
    assert jobs.given_back == [{"job_id": "job-1", "attempt": 1, "owner": "me"}]


@pytest.mark.asyncio
async def test_a_claim_still_waiting_when_the_run_is_cancelled_is_cancelled_too() -> None:
    jobs = _Jobs()
    worker, _ = _decider(jobs)
    worker._lane_limits = {"cpu": 1}
    worker._shutdown = asyncio.Event()
    claiming = asyncio.Event()
    claim_cancelled = asyncio.Event()

    async def claim_waiting_for_a_connection(**_kwargs: Any) -> list[IndexationJob]:
        claiming.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            claim_cancelled.set()
            raise
        return []

    jobs.claim_jobs = claim_waiting_for_a_connection
    running = asyncio.create_task(worker._claim())
    await asyncio.wait_for(claiming.wait(), 5)
    running.cancel()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(running, 5)

    assert claim_cancelled.is_set()
    assert jobs.given_back == []
    assert not worker._pending


@pytest.mark.asyncio
async def test_a_claim_slow_to_unwind_from_a_cancel_does_not_hold_up_the_run(monkeypatch) -> None:
    """The wait is bounded; the claim's jobs go back once it ends."""
    import services.workers.indexing_worker as indexing_worker

    monkeypatch.setattr(indexing_worker, "CLEANUP_TIMEOUT_SECONDS", 0.05)
    jobs = _Jobs()
    jobs.claimed = [_job(1, "job-1")]
    worker, _ = _decider(jobs)
    worker._lane_limits = {"cpu": 1}
    worker._shutdown = asyncio.Event()
    claiming = asyncio.Event()
    unwound = asyncio.Event()

    async def claim_slow_to_unwind(**_kwargs: Any) -> list[IndexationJob]:
        claiming.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await unwound.wait()  # a rollback that takes its time, then the commit's answer
        return jobs.claimed

    jobs.claim_jobs = claim_slow_to_unwind
    running = asyncio.create_task(worker._claim())
    await asyncio.wait_for(claiming.wait(), 5)
    running.cancel()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(running, 5)
    assert jobs.given_back == []

    unwound.set()
    await worker._finish_held()
    assert worker._runs == {}
    assert jobs.given_back == [{"job_id": "job-1", "attempt": 1, "owner": "me"}]


@pytest.mark.asyncio
async def test_a_claim_whose_bounded_wait_is_cancelled_again_still_gives_its_jobs_back() -> None:
    jobs = _Jobs()
    jobs.claimed = [_job(1, "job-1")]
    worker, _ = _decider(jobs)
    worker._lane_limits = {"cpu": 1}
    worker._shutdown = asyncio.Event()
    claiming = asyncio.Event()
    unwinding = asyncio.Event()
    unwound = asyncio.Event()

    async def claim_slow_to_unwind(**_kwargs: Any) -> list[IndexationJob]:
        claiming.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            unwinding.set()
            await unwound.wait()
        return jobs.claimed

    jobs.claim_jobs = claim_slow_to_unwind
    running = asyncio.create_task(worker._claim())
    await asyncio.wait_for(claiming.wait(), 5)
    running.cancel()
    await asyncio.wait_for(unwinding.wait(), 5)
    running.cancel()  # again, while it waits for the claim

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(running, 5)
    unwound.set()
    await worker._finish_held()
    assert jobs.given_back == [{"job_id": "job-1", "attempt": 1, "owner": "me"}]


@pytest.mark.asyncio
async def test_a_cancel_during_the_give_back_of_a_committed_claim_does_not_cut_it_off() -> None:
    jobs = _Jobs()
    jobs.claimed = [_job(1, "job-1")]
    worker, _ = _decider(jobs)
    worker._lane_limits = {"cpu": 1}
    worker._shutdown = asyncio.Event()
    claiming = asyncio.Event()
    giving_back = asyncio.Event()
    release = asyncio.Event()
    give_back = jobs.give_back_job

    async def slow_give_back(**kwargs: Any) -> DocumentStatus | None:
        giving_back.set()
        await release.wait()
        return await give_back(**kwargs)

    async def claim_that_commits(**_kwargs: Any) -> list[IndexationJob]:
        claiming.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            pass  # the commit's answer arrives with the cancel
        return jobs.claimed

    jobs.claim_jobs = claim_that_commits
    jobs.give_back_job = slow_give_back
    running = asyncio.create_task(worker._claim())
    await asyncio.wait_for(claiming.wait(), 5)
    running.cancel()
    await asyncio.wait_for(giving_back.wait(), 5)
    running.cancel()  # again, during the give-back

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(running, 5)
    release.set()
    await worker._finish_held()
    assert jobs.given_back == [{"job_id": "job-1", "attempt": 1, "owner": "me"}]


@pytest.mark.asyncio
async def test_a_stalled_give_back_at_shutdown_does_not_hold_up_the_drain() -> None:
    jobs = _Jobs()
    jobs.claimed = [_job(1)]
    worker, _ = _decider(jobs)
    worker._shutdown = asyncio.Event()
    release = asyncio.Event()

    async def claim(**_kwargs):
        worker.request_shutdown()
        return jobs.claimed

    async def give_back(**_kwargs):
        await release.wait()
        return DocumentStatus.QUEUED

    jobs.claim_jobs = claim
    jobs.give_back_job = give_back

    assert await asyncio.wait_for(worker._claim(), 1) == []
    assert worker._pending
    release.set()
    await worker._finish_held()


@pytest.mark.asyncio
async def test_an_older_attempt_finishing_leaves_the_newer_one_registered() -> None:
    """The sweeper requeued attempt 1 while it ran here, and this worker claimed attempt 2."""
    worker = _queue_worker()
    worker._wake = asyncio.Event()
    release = asyncio.Event()

    async def run_job(run: _Run) -> None:
        await release.wait()

    worker._run_job = run_job
    worker._start(_job(1))
    older = worker._runs[("job-1", 1)]
    await asyncio.sleep(0)  # attempt 1 is running
    worker._start(_job(2))
    newer = worker._runs[("job-1", 2)]

    await asyncio.wait_for(asyncio.gather(older.task, return_exceptions=True), 5)
    await asyncio.sleep(0)  # the done callbacks

    assert older.stopped_by == "lost" and older.task.cancelled()
    assert list(worker._runs) == [("job-1", 2)]
    assert worker._claim_snapshot() == [("job-1", 2)]
    release.set()
    await newer.task


@pytest.mark.asyncio
async def test_a_job_cancelled_while_it_waited_runs_no_check_and_no_preparation() -> None:
    """The start comes first: a refused start (cancelled, or lost) costs no embed call and no registry load."""
    worker, runtime = _decider(_Jobs())
    calls: list[str] = []

    class _Refused:
        async def start(self, task) -> bool:
            calls.append("start")
            return False

    async def check_dependencies(**_kwargs) -> None:
        calls.append("check")

    async def prepare(**_kwargs) -> dict:
        calls.append("prepare")
        return {}

    runtime.check_dependencies = check_dependencies
    runtime.prepare = prepare
    worker._task_state = _Refused()

    await worker._run_attempt(_run_of(attempt=1), {}, {"file_id": "f1"}, "/data/x", MagicMock())

    assert calls == ["start"]


def _ordered(worker: QueueWorker, runtime: Any, calls: list[str], *, check_errors: list[Exception] | None = None):
    class _Started:
        async def start(self, task) -> bool:
            calls.append("start")
            return True

        async def fail(self, task, failure, traceback_text, error_reason) -> bool:
            calls.append(f"fail:{failure.kind}")
            return False

    errors = list(check_errors or [])

    async def check_dependencies(**_kwargs) -> None:
        calls.append("check")
        if errors:
            raise errors.pop(0)

    async def prepare(**_kwargs) -> dict:
        calls.append("prepare")
        return {}

    runtime.check_dependencies = check_dependencies
    runtime.prepare = prepare
    worker._task_state = _Started()

    class _Stop(Exception):
        pass

    def stop_before_indexing(_config):
        raise _Stop

    runtime.indexation_config_active = stop_before_indexing
    return _Stop


@pytest.mark.asyncio
async def test_the_registry_is_refreshed_and_the_services_checked_before_the_earlier_attempts_cleanup() -> None:
    """An endpoint registered since the start is loaded before the probe embeds through it, and the probe
    runs before the cleanup calls the vector store: an outage reads the same on every attempt."""
    calls: list[str] = []
    vectors = _Vectors()
    worker, runtime = _decider(_Jobs(), vectors=vectors)
    stop = _ordered(worker, runtime, calls)
    original = vectors.delete_by_filter

    async def recorded(filters):
        calls.append("cleanup")
        return await original(filters)

    vectors.delete_by_filter = recorded

    with pytest.raises(stop):
        await worker._run_attempt(_run_of(attempt=2), {}, {"file_id": "f1"}, "/data/x", MagicMock())

    assert calls == ["start", "prepare", "check", "cleanup"]


@pytest.mark.asyncio
async def test_a_cleanup_failing_while_the_store_is_down_is_a_dependency_failure() -> None:
    """Down after the check: the delete's error says nothing a retry can't fix, the second check does."""
    from core.utils.exceptions import VDBConnectionError, VDBDeleteError

    calls: list[str] = []
    worker, runtime = _decider(_Jobs(), vectors=_Vectors(error=VDBDeleteError("delete refused")))
    _ordered(worker, runtime, calls, check_errors=[])
    check = runtime.check_dependencies

    async def down_on_the_second_check(**kwargs) -> None:
        await check(**kwargs)
        if calls.count("check") == 2:
            raise VDBConnectionError("milvus down")

    runtime.check_dependencies = down_on_the_second_check

    await worker._run_attempt(_run_of(attempt=2), {}, {"file_id": "f1"}, "/data/x", MagicMock())

    assert calls == ["start", "prepare", "check", "check", "fail:dependency"]


@pytest.mark.asyncio
async def test_a_cleanup_failing_with_the_store_up_keeps_its_own_failure() -> None:
    from core.utils.exceptions import VDBDeleteError
    from core.utils.failure_kind import classify_failure

    calls: list[str] = []
    error = VDBDeleteError("bad filter")
    worker, runtime = _decider(_Jobs(), vectors=_Vectors(error=error))
    _ordered(worker, runtime, calls)

    await worker._run_attempt(_run_of(attempt=2), {}, {"file_id": "f1"}, "/data/x", MagicMock())

    assert calls == ["start", "prepare", "check", "check", f"fail:{classify_failure(error).kind}"]


@pytest.mark.asyncio
async def test_recovery_with_a_lost_claim_does_not_attach_or_settle():
    from unittest.mock import AsyncMock

    jobs = _Jobs(renewed={})
    worker, runtime = _decider(jobs, indexed_by_job="job-1")
    runtime.attach_to_workspaces = AsyncMock()
    jobs.settle_job = AsyncMock()
    await worker._run_attempt(_run_of(), {"workspace_ids": ["ws"]}, {"file_id": "f1"}, "/data/x", MagicMock())
    assert jobs.renewals[0]["claims"] == [("job-1", 2)]
    runtime.attach_to_workspaces.assert_not_awaited()
    jobs.settle_job.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_recovered_commit_attaches_its_workspaces_under_its_token() -> None:
    """An attempt that finds its job's commit: the attachment carries the attempt's token, checked in each
    insert (#1614 review)."""
    from unittest.mock import AsyncMock

    jobs = _Jobs(renewed={"job-1": False})
    worker, runtime = _decider(jobs, indexed_by_job="job-1")
    runtime.attach_to_workspaces = AsyncMock()
    jobs.settle_job = AsyncMock(return_value="settled")

    await worker._run_attempt(_run_of(), {"workspace_ids": ["ws"]}, {"file_id": "f1"}, "/data/x", MagicMock())

    runtime.attach_to_workspaces.assert_awaited_once()
    assert runtime.attach_to_workspaces.await_args.kwargs["queue_attempt"] == (2, worker.owner)


def _pdf_run(lane: str = "cpu", filename: str = "a.pdf") -> _Run:
    job = IndexationJob(id="job-1", partition="p", file_id="f1", filename=filename, attempt=1, lane=lane)
    return _Run(job=job)


@pytest.mark.asyncio
async def test_a_job_whose_file_now_parses_on_another_lane_is_given_back_there_unstarted() -> None:
    """A PDF queued on cpu before the loader became Marker (#1585): the lane guard would fail it for good."""
    jobs = _Jobs()
    worker, runtime = _decider(jobs)
    calls: list[str] = []
    _ordered(worker, runtime, calls)
    runtime.lane = "gpu-marker"
    preset = {"parsing_strategy": None}

    await worker._run_attempt(
        _pdf_run(),
        {"indexation_config": preset},
        {"file_id": "f1", "mimetype": "application/pdf"},
        "/data/a.pdf",
        MagicMock(),
    )

    assert runtime.routed == [("a.pdf", "application/pdf", preset)]
    assert jobs.given_back == [
        {
            "job_id": "job-1",
            "attempt": 1,
            "owner": "me",
            "lane": "gpu-marker",
            "delay_seconds": REROUTE_DELAY_SECONDS,
        }
    ]
    assert calls == []  # not started, not prepared, no failure reported


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("lanes", "queued_on", "filename", "mimetype", "now_on"),
    [
        # An email routes by its PDF attachments' backend: Docling, which this Marker worker doesn't load.
        (["gpu-marker"], "gpu-marker", "m.eml", "message/rfc822", "gpu-docling"),
        # A worker serving both lanes: the job moves to the one it now parses on, its slot counted there.
        (["gpu-marker", "cpu"], "gpu-marker", "a.pdf", "application/pdf", "cpu"),
    ],
    ids=["email-to-an-engine-this-worker-lacks", "to-this-worker-s-other-lane"],
)
async def test_a_job_goes_to_its_new_lane_when_that_lane_s_engine_is_elsewhere_or_this_worker_serves_it(
    lanes, queued_on, filename, mimetype, now_on
) -> None:
    jobs = _Jobs()
    worker, runtime = _decider(jobs, lanes=lanes)
    calls: list[str] = []
    _ordered(worker, runtime, calls)
    runtime.lane = now_on

    await worker._run_attempt(
        _pdf_run(queued_on, filename), {}, {"file_id": "f1", "mimetype": mimetype}, "/data/f", MagicMock()
    )

    assert runtime.routed == [(filename, mimetype, None)]
    assert [(entry["lane"], entry["delay_seconds"]) for entry in jobs.given_back] == [(now_on, REROUTE_DELAY_SECONDS)]
    assert calls == []


@pytest.mark.asyncio
async def test_a_reroute_whose_give_back_fails_keeps_the_job_and_tries_again(monkeypatch) -> None:
    """Left to its lease, the job would come back through the sweeper, which charges a solo job that never ran."""
    import services.workers.indexing_worker as indexing_worker

    monkeypatch.setattr(indexing_worker, "REROUTE_RETRY_FIRST_SECONDS", 0.01)
    jobs = _Jobs()
    worker, runtime = _decider(jobs)
    calls: list[str] = []
    _ordered(worker, runtime, calls)
    runtime.lane = "gpu-marker"
    failures = [ConnectionError("stalled"), ConnectionError("stalled")]
    give_back = jobs.give_back_job

    async def give_back_after_two_failures(**kwargs: Any) -> DocumentStatus | None:
        if failures:
            raise failures.pop()
        return await give_back(**kwargs)

    jobs.give_back_job = give_back_after_two_failures

    await worker._run_attempt(
        _pdf_run(), {}, {"file_id": "f1", "mimetype": "application/pdf"}, "/data/a.pdf", MagicMock()
    )

    assert [entry["lane"] for entry in jobs.given_back] == ["gpu-marker"]
    assert calls == []


@pytest.mark.asyncio
async def test_a_reroute_whose_give_back_keeps_failing_gives_up_after_a_lease(monkeypatch) -> None:
    """The heartbeat would renew the lease for good: past one lease, it is left to expire for the sweeper."""
    import services.workers.indexing_worker as indexing_worker

    monkeypatch.setattr(indexing_worker, "REROUTE_RETRY_FIRST_SECONDS", 0.01)
    jobs = _Jobs()
    jobs.give_back_error = ConnectionError("stalled")
    worker, runtime = _decider(jobs)
    worker._lease_seconds = 0.05
    calls: list[str] = []
    _ordered(worker, runtime, calls)
    runtime.lane = "gpu-marker"

    await asyncio.wait_for(
        worker._run_attempt(
            _pdf_run(), {}, {"file_id": "f1", "mimetype": "application/pdf"}, "/data/a.pdf", MagicMock()
        ),
        5,
    )

    assert jobs.given_back == []
    assert calls == []


@pytest.mark.asyncio
async def test_a_reroute_retrying_its_give_back_stops_with_its_run(monkeypatch) -> None:
    """A lost lease or the drain cancels it while it waits to retry."""
    import services.workers.indexing_worker as indexing_worker

    monkeypatch.setattr(indexing_worker, "REROUTE_RETRY_FIRST_SECONDS", 60.0)
    jobs = _Jobs()
    jobs.give_back_error = ConnectionError("stalled")
    tried = asyncio.Event()
    give_back = jobs.give_back_job

    async def failing_give_back(**kwargs: Any) -> DocumentStatus | None:
        tried.set()
        return await give_back(**kwargs)

    jobs.give_back_job = failing_give_back
    worker, runtime = _decider(jobs)
    _ordered(worker, runtime, [])
    runtime.lane = "gpu-marker"
    run = asyncio.create_task(
        worker._run_attempt(
            _pdf_run(), {}, {"file_id": "f1", "mimetype": "application/pdf"}, "/data/a.pdf", MagicMock()
        )
    )
    await asyncio.wait_for(tried.wait(), 5)
    await asyncio.sleep(0)
    run.cancel()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(run, 5)


@pytest.mark.asyncio
async def test_a_job_routes_by_the_name_its_parse_reads() -> None:
    """Sanitized, ``.pdf`` is stored as ``pdf``: no extension, though the parse reads it as a PDF."""
    jobs = _Jobs()
    worker, runtime = _decider(jobs)
    calls: list[str] = []
    _ordered(worker, runtime, calls)
    runtime.lane = "gpu-marker"

    await worker._run_attempt(
        _pdf_run(filename="pdf"), {}, {"file_id": "f1", "original_filename": ".pdf"}, "/data/pdf", MagicMock()
    )

    assert runtime.routed == [(".pdf", None, None)]


def test_a_run_whose_report_ended_its_job_frees_its_lane_slot() -> None:
    """Its callback and its upload's settlement are left: its parse and writes are done."""
    worker, _ = _decider(_Jobs(), lanes=["gpu-marker"])
    running, ended = _pdf_run("gpu-marker"), _pdf_run("gpu-marker")
    ended.ended = DocumentStatus.COMPLETED
    worker._runs = {("job-1", 1): running, ("job-2", 1): ended}

    assert worker._running_in("gpu-marker") == 1


@pytest.mark.asyncio
async def test_a_gpu_job_whose_file_now_parses_on_cpu_runs_here() -> None:
    """The cpu lane's parsers need no engine and run on any worker: given back, the job would wait for a cpu worker."""
    jobs = _Jobs()
    worker, runtime = _decider(jobs, lanes=["gpu-marker"])
    calls: list[str] = []
    stop = _ordered(worker, runtime, calls)
    runtime.lane = "cpu"  # the PDF loader became PyMuPDF since the enqueue

    with pytest.raises(stop):
        await worker._run_attempt(_pdf_run("gpu-marker"), {}, {"file_id": "f1"}, "/data/a.pdf", MagicMock())

    assert jobs.given_back == []
    assert calls == ["start", "prepare", "check"]


@pytest.mark.asyncio
async def test_a_job_whose_lane_still_matches_runs_as_before() -> None:
    jobs = _Jobs()
    worker, runtime = _decider(jobs)
    calls: list[str] = []
    stop = _ordered(worker, runtime, calls)

    with pytest.raises(stop):
        await worker._run_attempt(_pdf_run(), {}, {"file_id": "f1"}, "/data/a.pdf", MagicMock())

    assert jobs.given_back == []
    assert calls == ["start", "prepare", "check"]


@pytest.mark.asyncio
async def test_a_job_the_lane_change_give_back_ended_settles_its_upload() -> None:
    """A cancel asked before the give-back: it ends the job, under this attempt's token, as a shutdown's does."""
    jobs = _Jobs()
    jobs.give_back_outcome = DocumentStatus.CANCELLED
    worker, runtime = _decider(jobs)
    _ordered(worker, runtime, [])
    runtime.lane = "gpu-marker"
    run = _pdf_run()

    await worker._run_job(run)

    assert run.ended is DocumentStatus.CANCELLED
    assert runtime.settled == [(None, False)]


@pytest.mark.asyncio
async def test_a_stalled_give_back_does_not_delay_the_other_claims():
    jobs = _Jobs()
    worker, _ = _decider(jobs)
    returned = asyncio.Event()

    async def give_back(*, job_id, **kwargs):
        if job_id == "job-1":
            await asyncio.wait_for(returned.wait(), 1)
        else:
            returned.set()
        jobs.given_back.append(job_id)
        return DocumentStatus.QUEUED

    jobs.give_back_job = give_back
    await worker._give_back_unstarted([_job(1, "job-1"), _job(1, "job-2")])
    assert jobs.given_back == ["job-2", "job-1"]


@pytest.mark.asyncio
async def test_self_fencing_does_not_interrupt_a_terminal_callback():
    worker = _queue_worker()
    run = _register(worker, _run_of())
    run.ended = DocumentStatus.COMPLETED
    run.task = asyncio.create_task(asyncio.sleep(0))
    worker._on_self_fence()
    await run.task
    assert run.stopped_by is None


@pytest.mark.asyncio
async def test_self_fencing_does_not_interrupt_a_report_in_flight():
    """Its settle may have committed: stopped before ``ended`` is set, nothing would send its callback (#1614 review).

    The report is token-guarded, so a stale one is refused anyway.
    """
    worker = _queue_worker()
    run = _register(worker, _run_of())
    run.reporting = True
    run.task = asyncio.create_task(asyncio.sleep(0))
    worker._on_self_fence()
    await run.task
    assert run.stopped_by is None


@pytest.mark.asyncio
@pytest.mark.parametrize("reporting", [True, False], ids=["reporting", "indexing"])
async def test_a_drain_lets_a_run_finish_its_report_and_stops_the_others(reporting):
    """Past the grace, a run still indexing is stopped and given back; one reporting its outcome finishes it, so a
    settle that committed is followed by its callback and its upload's settlement (#1614 review)."""
    worker = _queue_worker(shutdown_grace_seconds=0.01)
    run = _register(worker, _run_of())
    run.reporting = reporting
    finished: list[bool] = []

    async def settle_then_call_back() -> None:
        await asyncio.sleep(0.2)
        finished.append(True)

    run.task = asyncio.create_task(settle_then_call_back())

    await worker._drain()

    if reporting:
        assert run.stopped_by is None and finished == [True]
    else:
        assert run.stopped_by == "shutdown" and finished == [] and run.task.cancelled()


@pytest.mark.asyncio
async def test_a_drain_stops_a_report_that_outlasts_its_finish_window(monkeypatch):
    """A stalled report (its settle, or its callback's database calls) must not use up the stop budget (#1614 review)."""
    import services.workers.indexing_worker as indexing_worker

    monkeypatch.setattr(indexing_worker, "FINISH_TIMEOUT_SECONDS", 0.05)
    worker = _queue_worker(shutdown_grace_seconds=0.01)
    run = _register(worker, _run_of())
    run.reporting = True
    run.task = asyncio.create_task(asyncio.sleep(30))

    await asyncio.wait_for(worker._drain(), timeout=2)

    assert run.stopped_by == "shutdown" and run.task.cancelled()


@pytest.mark.asyncio
async def test_drain_allows_an_outstanding_write_before_giving_back_the_lease(monkeypatch):
    import services.workers.indexing_worker as indexing_worker

    monkeypatch.setattr(indexing_worker, "DRAIN_ABANDON_TIMEOUT_SECONDS", 0.02)
    jobs = _Jobs(_row("QUEUED", owner=None))
    worker, _ = _decider(jobs)
    worker._grace = 0.01
    worker._vector_write_timeout = 0.5
    run = _register(worker, _run_of())

    async def writing():
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await asyncio.sleep(0.06)
            await worker._after_stop(run, MagicMock())

    run.task = asyncio.create_task(writing())
    await worker._drain()
    assert jobs.given_back == [{"job_id": "job-1", "attempt": 2, "owner": "me"}]


@pytest.mark.asyncio
async def test_a_drain_abandons_a_stopped_run_whose_database_call_never_returns(monkeypatch) -> None:
    """The drain's last wait is bounded too: a stopped run stuck on a database call (asyncpg's pool release waits
    for the server's answer to its cancellation, which may never come) is abandoned so `run()` returns, the
    bounded teardown runs, and the stop budget holds (#1614 review). Its lease expires and the sweeper reclaims."""
    import services.workers.indexing_worker as indexing_worker

    monkeypatch.setattr(indexing_worker, "DRAIN_ABANDON_TIMEOUT_SECONDS", 0.05)
    worker = _queue_worker(shutdown_grace_seconds=0.01)
    run = _register(worker, _run_of())

    async def stuck_on_the_database() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await asyncio.Event().wait()  # the server never answers the cancellation
            raise

    run.task = asyncio.create_task(stuck_on_the_database())

    await asyncio.wait_for(worker._drain(), timeout=2)

    await asyncio.sleep(0)  # Deliver the second cancellation to the stalled unwind.
    assert run.task.cancelled()
    assert run.stopped_by == "shutdown"


@pytest.mark.asyncio
async def test_a_run_cancelled_from_outside_ends_at_once_with_nothing_after_it() -> None:
    """Andy on #1614: a cancel no stop asked for (the entrypoint's last pass, at its deadline) ends the run at once.
    No cleanup, give-back, callback or upload settlement runs past that deadline, even for a run whose report ended
    the job."""
    jobs = _Jobs(_row("SERIALIZING"))
    sent = _Sent()
    worker, runtime = _decider(jobs, sender=sent)
    entered = asyncio.Event()

    async def reported_then_held(run: _Run, *_args: Any) -> None:
        run.ended = DocumentStatus.COMPLETED
        entered.set()
        await asyncio.Event().wait()

    worker._run_attempt = reported_then_held
    run = _register(worker, _run_of())
    run.task = asyncio.create_task(worker._run_job(run))
    await asyncio.wait_for(entered.wait(), timeout=5)

    run.task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run.task

    assert run.stopped_by is None
    assert worker._vectors.attempted == []
    assert jobs.given_back == []
    assert sent.statuses == []
    assert runtime.settled == []


@pytest.mark.asyncio
async def test_a_cancelled_callback_still_settles_the_upload():
    """Stopped mid-callback, the run settles its upload, then the stop goes on (#1614 review)."""

    class _Cancelled(_Sent):
        async def __call__(self, *args, **kwargs) -> None:
            raise asyncio.CancelledError

    worker, runtime = _decider(_Jobs(), sender=_Cancelled())
    run = _run_of()
    run.ended = DocumentStatus.COMPLETED

    with pytest.raises(asyncio.CancelledError):
        await worker._after_run(run, "/data/x", MagicMock())

    assert runtime.settled == [("k", True)]


@pytest.mark.asyncio
async def test_a_stop_mid_callback_settles_the_upload_while_the_token_clearing_stalls():
    """CodeRabbit on #1614: stopped during the callback, send_queue_callback still clears the token in its
    ``finally``; a stalled database call there must not keep the upload from being settled, nor the stop."""
    jobs = _Jobs()
    stalled = asyncio.Event()

    async def clear_stalls(job_id: str) -> bool:
        await asyncio.Event().wait()
        return True

    jobs.clear_queue_callback_token = clear_stalls

    class _Blocking(_Sent):
        async def __call__(self, *args, **kwargs) -> None:
            stalled.set()
            await asyncio.Event().wait()

    worker, runtime = _decider(jobs, sender=_Blocking())
    run = _run_of()
    run.ended = DocumentStatus.COMPLETED
    after = asyncio.create_task(worker._after_run(run, "/data/x", MagicMock()))
    await asyncio.wait_for(stalled.wait(), 1)

    after.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(after, 1)

    assert runtime.settled == [("k", True)]


@pytest.mark.asyncio
async def test_a_callback_past_its_deadline_still_lets_the_upload_be_settled(monkeypatch):
    """Settled first, the hanging callback left to its own deadlines."""
    import services.workers.indexing_worker as indexing_worker

    monkeypatch.setattr(indexing_worker, "CALLBACK_TIMEOUT_SECONDS", 0.05)

    class _Hanging(_Sent):
        async def __call__(self, *args, **kwargs) -> None:
            await asyncio.Event().wait()

    worker, runtime = _decider(_Jobs(), sender=_Hanging())
    run = _run_of()
    run.ended = DocumentStatus.FAILED

    await asyncio.wait_for(worker._after_run(run, "/data/x", MagicMock()), 1)

    assert runtime.settled == [("k", False)]


@pytest.mark.asyncio
async def test_a_slow_callback_is_left_to_finish_once_the_upload_is_settled(monkeypatch):
    """The reviewer's case: a slow lookup takes the callback past its deadline. Cancelled, it would clear its token
    unsent and never be sent; it finishes on its own instead, after the upload is settled."""
    import services.workers.indexing_worker as indexing_worker

    monkeypatch.setattr(indexing_worker, "CALLBACK_TIMEOUT_SECONDS", 0.05)
    jobs = _Jobs()
    lookup = jobs.get_queue_callback

    async def slow_lookup(job_id: str):
        await asyncio.sleep(0.12)
        return await lookup(job_id)

    jobs.get_queue_callback = slow_lookup
    sent = _Sent()
    worker, runtime = _decider(jobs, sender=sent)
    run = _run_of()
    run.ended = DocumentStatus.COMPLETED

    await asyncio.wait_for(worker._after_run(run, "/data/x", MagicMock()), 1)
    assert runtime.settled == [("k", True)] and sent.statuses == []

    await asyncio.wait_for(asyncio.gather(*worker._pending), 1)
    assert sent.statuses == ["success"]


@pytest.mark.asyncio
async def test_a_callback_that_times_out_itself_is_reported_as_a_failed_send():
    jobs = _Jobs()

    async def times_out(job_id: str):
        raise TimeoutError

    jobs.get_queue_callback = times_out
    worker, runtime = _decider(jobs, sender=_Sent())
    run = _run_of()
    run.ended = DocumentStatus.COMPLETED
    log = MagicMock()

    await worker._after_run(run, "/data/x", log)

    assert "Could not send" in log.warning.call_args_list[0].args[0]
    assert runtime.settled == [("k", True)] and not worker._pending


@pytest.mark.asyncio
async def test_a_lost_lease_check_is_held_until_it_ends():
    """The event loop keeps only a weak reference to a task: the confirmation is held by the worker."""
    worker, _ = _decider(_Jobs(renewed={"job-1": False}))
    run = _register(worker, _run_of())

    worker._on_renewed([("job-1", run.job.attempt)], {})

    assert len(worker._pending) == 1
    await asyncio.gather(*worker._pending)
    assert not worker._pending


@pytest.mark.asyncio
async def test_returning_an_unstarted_cancelled_claim_settles_its_upload():
    jobs = _Jobs()
    jobs.give_back_outcome = DocumentStatus.CANCELLED
    worker, runtime = _decider(jobs)
    await worker._give_back_unstarted([_job()])
    assert runtime.settled == [("k", False)]


@pytest.mark.asyncio
async def test_a_retry_with_no_collection_yet_removes_nothing_and_goes_on() -> None:
    """Ahmath's case: a new deployment, attempt 1 stored nothing. The cleanup must not fail the job for good."""
    calls: list[str] = []
    vectors = _Vectors(error=AssertionError("no delete against a missing collection"), exists=False)
    worker, runtime = _decider(_Jobs(), vectors=vectors)
    stop = _ordered(worker, runtime, calls)

    with pytest.raises(stop):  # reached the indexing, past the cleanup
        await worker._run_attempt(_run_of(attempt=2), {}, {"file_id": "f1"}, "/data/x", MagicMock())

    assert calls == ["start", "prepare", "check"] and vectors.attempted == []


@pytest.mark.asyncio
async def test_a_stopped_run_with_no_collection_yet_still_gives_its_lease_back() -> None:
    jobs = _Jobs(_row("QUEUED", owner=None))
    worker, _ = _decider(jobs, vectors=_Vectors(error=AssertionError("no delete"), exists=False))
    run = _run_of()
    run.stopped_by = "shutdown"

    await worker._after_stop(run, MagicMock())

    assert worker._vectors.attempted == []
    assert jobs.given_back == [{"job_id": "job-1", "attempt": 2, "owner": "me"}]


def test_a_renewal_whose_cancellation_stalls_does_not_delay_the_fence() -> None:
    """CodeRabbit: wait_for waits for the cancelled call to unwind (asyncpg's rollback, the pool's release).

    The heartbeat gives up at the deadline without waiting, fences, and sends no other renewal on its one
    connection while the abandoned one still unwinds.
    """
    renewed_once = threading.Event()
    calls: list[float] = []
    fenced: list[float] = []

    class _Stuck:
        async def heartbeat_jobs(self, **_kwargs: Any) -> dict[str, bool]:
            calls.append(time.monotonic())
            if not renewed_once.is_set():
                renewed_once.set()
                return {"job-1": False}
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                await asyncio.sleep(30)  # its cleanup stalls too
                raise
            return {}

    async def open_repository():
        async def close() -> None:
            return None

        return _Stuck(), close

    started = time.monotonic()
    heartbeat = Heartbeat(
        open_repository,
        owner="o",
        claims=lambda: [("job-1", 1)],
        on_renewed=lambda *_: None,
        on_self_fence=lambda: fenced.append(time.monotonic() - started),
        lease_seconds=1,
        interval_seconds=0.05,
        self_fence_after_seconds=0.4,
    )

    heartbeat.start()
    deadline = time.monotonic() + 5
    while len(fenced) < 2 and time.monotonic() < deadline:
        time.sleep(0.02)
    heartbeat._stop.set()

    assert fenced and fenced[0] < 1.5
    assert len(calls) == 2  # none sent while the abandoned one unwinds, even past a second fence


def test_renewals_resume_once_an_abandoned_one_has_unwound() -> None:
    """The wait between renewals runs off the heartbeat's loop: an abandoned call unwinds meanwhile, and frees
    the one connection for the next renewal."""
    calls: list[int] = []
    fenced: list[float] = []

    class _OnceHanging:
        async def heartbeat_jobs(self, **_kwargs: Any) -> dict[str, bool]:
            calls.append(len(calls))
            if len(calls) == 2:
                await asyncio.sleep(30)  # cancelled at the deadline, unwinds at once
            return {"job-1": False}

    async def open_repository():
        async def close() -> None:
            return None

        return _OnceHanging(), close

    heartbeat = Heartbeat(
        open_repository,
        owner="o",
        claims=lambda: [("job-1", 1)],
        on_renewed=lambda *_: None,
        on_self_fence=lambda: fenced.append(time.monotonic()),
        lease_seconds=1,
        interval_seconds=0.05,
        self_fence_after_seconds=0.3,
    )

    heartbeat.start()
    deadline = time.monotonic() + 5
    while len(calls) < 5 and time.monotonic() < deadline:
        time.sleep(0.02)
    heartbeat.stop(timeout=5)

    assert len(calls) >= 5  # renewing again after the abandoned one
    assert len(fenced) == 1


def test_a_claim_after_an_idle_stretch_longer_than_a_lease_is_renewed_not_fenced() -> None:
    """Holding nothing keeps the deadline moving: a worker idle for longer than a lease, then handed a job,
    renews it rather than fencing itself and exiting (independent review of #1614)."""
    clock = _Clock()
    repo = _Repo([{"job-1": True}], clock)
    rounds = iter([[], [], [], [], [("job-1", 1)]])
    fenced: list[float] = []

    async def open_repository():
        async def close() -> None:
            pass

        return repo, close

    def held() -> list[tuple[str, int]]:
        clock.now += 30
        return next(rounds, [("job-1", 1)])

    heartbeat = Heartbeat(
        open_repository,
        owner="host-1-abcd",
        claims=held,
        on_renewed=lambda *_: None,
        on_self_fence=lambda: fenced.append(clock.now),
        monotonic=clock,
        lease_seconds=90,
        interval_seconds=0.01,
    )

    heartbeat.start()
    assert repo.done.wait(5)
    heartbeat.stop()

    assert repo.calls[0]["claims"] == [("job-1", 1)]
    assert fenced == []


@pytest.mark.asyncio
async def test_a_drain_is_not_held_by_an_upload_settlement_that_hangs(monkeypatch):
    """A run the drain stopped, whose give-back ended the job, settles its upload in a bounded time: it can't be
    stopped twice, so a pool or an object store that hangs would keep the worker from exiting (#1614 review)."""
    import services.workers.indexing_worker as indexing_worker

    monkeypatch.setattr(indexing_worker, "SETTLE_UPLOAD_TIMEOUT_SECONDS", 0.05)
    jobs = _Jobs()
    jobs.give_back_outcome = DocumentStatus.CANCELLED
    worker, runtime = _decider(jobs)
    worker._grace = 0.01
    hung = asyncio.Event()

    async def settle_upload(object_key, path, *, succeeded: bool) -> None:
        hung.set()
        await asyncio.Event().wait()

    runtime.settle_upload = settle_upload
    run = _register(worker, _run_of())

    async def indexing_then_stopped() -> None:
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            asyncio.current_task().uncancel()
            await worker._after_stop(run, MagicMock())
        await worker._after_run(run, "/data/x", MagicMock())

    run.task = asyncio.create_task(indexing_then_stopped())

    await asyncio.wait_for(worker._drain(), timeout=2)

    assert run.stopped_by == "shutdown" and run.ended == DocumentStatus.CANCELLED
    assert hung.is_set() and run.task.done()


@pytest.mark.asyncio
async def test_a_stopping_worker_waits_a_bounded_time_for_callbacks_left_to_finish(monkeypatch) -> None:
    """Independent review of #1614: a callback left to finish past its deadline was cut off when the worker stopped
    and its pool closed, losing the send. The worker now waits for it, at most CALLBACK_TIMEOUT_SECONDS."""
    import services.workers.indexing_worker as indexing_worker

    monkeypatch.setattr(indexing_worker, "CALLBACK_TIMEOUT_SECONDS", 0.2)
    worker = _queue_worker()
    monkeypatch.setattr(worker._heartbeat, "start", lambda: worker.request_shutdown())
    monkeypatch.setattr(worker._heartbeat, "stop", lambda: None)
    sent: list[str] = []

    async def slow_send() -> None:
        await asyncio.sleep(0.05)
        sent.append("sent")

    async def claim() -> list:
        return []

    worker._claim = claim
    worker._hold(asyncio.ensure_future(slow_send()))
    hung = asyncio.ensure_future(asyncio.Event().wait())
    worker._hold(hung)

    await asyncio.wait_for(worker.run(), 5)

    assert sent == ["sent"]  # finished before the worker stopped
    # One that hangs is waited for a bounded time, then cancelled so it gives its connection back before the pool
    # closes (CodeRabbit on #1614).
    assert hung.cancelled()


@pytest.mark.asyncio
async def test_a_stopped_run_whose_catalog_write_has_an_unknown_outcome_keeps_its_chunks() -> None:
    """CodeRabbit on #1614: a write still going after the stop's wait, or failed after a possible commit, may have
    committed or still commit. The catalog can't tell yet, so the run's chunks stay, whatever it says now."""
    vectors = _Vectors()
    worker, _ = _decider(_Jobs(), indexed_by_job=None, vectors=vectors)
    run = _run_of()
    run.stopped_by = "lost"
    worker._on_catalog_write(run, True)
    worker._on_catalog_write(run, None)

    await worker._after_stop(run, MagicMock())

    assert vectors.attempted == []


# --- Bounds on shutdown and on a lost lease's check (CodeRabbit on #1614) -----------


@pytest.mark.asyncio
async def test_an_upload_settlement_that_ignores_its_cancel_does_not_hold_the_run(monkeypatch):
    """The filesystem store waits for its thread once cancelled: a delete stuck there would hold the run, and the
    drain's wait for it, past the settlement's budget. The run goes on; the settlement is left to finish."""
    import services.workers.indexing_worker as indexing_worker

    monkeypatch.setattr(indexing_worker, "SETTLE_UPLOAD_TIMEOUT_SECONDS", 0.05)
    jobs = _Jobs()
    worker, runtime = _decider(jobs, sender=_Sent())
    released = asyncio.Event()

    async def settle_upload(object_key, path, *, succeeded: bool) -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            # As a store waiting for its thread; bounded, so a regression fails rather than hangs.
            await asyncio.wait_for(released.wait(), 1)
            raise

    runtime.settle_upload = settle_upload
    run = _run_of()
    run.ended = DocumentStatus.COMPLETED

    await asyncio.wait_for(worker._after_run(run, "/data/x", MagicMock()), timeout=2)

    assert len(worker._pending) == 1  # held until its thread lets go
    assert jobs.inside_release
    released.set()
    await asyncio.sleep(0.01)
    assert not worker._pending
    assert not jobs.inside_release


@pytest.mark.asyncio
async def test_a_lost_lease_check_waits_a_bounded_time_and_one_at_a_time(monkeypatch):
    """With the pool full, the check of a missed renewal can't get a connection. It is presumed lost after its
    bound, so the run doesn't keep its slot, and missed renewals meanwhile don't pile up more checks."""
    import services.workers.indexing_worker as indexing_worker

    monkeypatch.setattr(indexing_worker, "LOST_CHECK_TIMEOUT_SECONDS", 0.1)
    jobs = _Jobs()
    checks: list[int] = []

    async def pool_full(**kwargs: Any) -> dict[str, bool]:
        checks.append(1)
        await asyncio.Event().wait()
        return {}

    jobs.heartbeat_jobs = pool_full
    worker, _ = _decider(jobs)
    run = _register(worker, _run_of())
    stops: list[str] = []
    worker._stop_run = lambda _run, reason: stops.append(reason)

    worker._on_renewed([("job-1", 2)], {})
    [check] = list(worker._pending)
    worker._on_renewed([("job-1", 2)], {})
    # Waited for, with a deadline, rather than slept on: a stalled loop can't fail a check that works (CodeRabbit).
    await asyncio.wait_for(check, timeout=5)

    assert checks == [1]
    assert stops == ["lost"]
    assert run.confirming is False


@pytest.mark.asyncio
async def test_a_lost_lease_check_decides_in_time_even_when_its_renewal_is_slow_to_unwind(monkeypatch):
    """CodeRabbit on #1614: a renewal cancelled while it holds a connection still waits for its rollback and the
    connection's return. The decision doesn't wait for that: the run is stopped as lost at the bound, and the
    renewal is left to unwind on its own."""
    import services.workers.indexing_worker as indexing_worker

    monkeypatch.setattr(indexing_worker, "LOST_CHECK_TIMEOUT_SECONDS", 0.05)
    jobs = _Jobs()
    released = asyncio.Event()

    async def holding_a_connection(**kwargs: Any) -> dict[str, bool]:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            # The rollback and the release, slow to come back; bounded, so a regression fails rather than hangs.
            await asyncio.wait_for(released.wait(), 2)
            raise
        return {}

    jobs.heartbeat_jobs = holding_a_connection
    worker, _ = _decider(jobs)
    run = _register(worker, _run_of())
    stops: list[str] = []
    worker._stop_run = lambda _run, reason: stops.append(reason)

    worker._on_renewed([("job-1", 2)], {})
    [check] = list(worker._pending)
    await asyncio.wait_for(asyncio.shield(check), timeout=1)

    assert stops == ["lost"]
    assert run.confirming is False
    assert worker._pending  # the renewal, still unwinding
    released.set()
    await asyncio.sleep(0.01)
    assert not worker._pending


@pytest.mark.asyncio
async def test_a_stopping_worker_drains_its_stage_history_before_it_returns(monkeypatch) -> None:
    """The catalog pool closes once the worker returns: the stage history the runs left buffered is written first."""
    worker = _queue_worker()
    monkeypatch.setattr(worker._heartbeat, "start", lambda: worker.request_shutdown())
    monkeypatch.setattr(worker._heartbeat, "stop", lambda: None)

    async def claim() -> list:
        return []

    worker._claim = claim

    await asyncio.wait_for(worker.run(), 5)

    assert worker._worker.stage_writer_closed


@pytest.mark.asyncio
async def test_a_stage_history_drain_that_hangs_is_left_after_its_bound(monkeypatch):
    import services.workers.indexing_worker as indexing_worker

    monkeypatch.setattr(indexing_worker, "STAGE_WRITER_CLOSE_TIMEOUT_SECONDS", 0.05)
    worker = _queue_worker()

    async def hangs() -> None:
        await asyncio.Event().wait()

    worker._worker.close_stage_writer = hangs

    await asyncio.wait_for(worker._close_stage_writer(), timeout=2)


@pytest.mark.asyncio
async def test_a_shutdown_does_not_wait_for_a_claim_in_flight_and_gives_back_what_it_takes() -> None:
    """A claim waiting for a pool connection when the shutdown comes: the drain starts at once, and the jobs the
    claim takes once it ends go straight back, unstarted."""
    jobs = _Jobs()
    release = asyncio.Event()

    async def slow_claim(**kwargs: Any) -> list[IndexationJob]:
        await release.wait()
        return [_job(1, "job-1")]

    jobs.claim_jobs = slow_claim
    worker, _ = _decider(jobs)
    worker._shutdown = asyncio.Event()
    worker._wake = asyncio.Event()
    claiming = asyncio.create_task(worker._claim())
    await asyncio.sleep(0)

    worker._shutdown.set()
    assert await asyncio.wait_for(claiming, timeout=1) == []
    assert not worker._runs

    release.set()
    await asyncio.wait_for(asyncio.gather(*worker._pending), timeout=1)
    assert [g["job_id"] for g in jobs.given_back] == ["job-1"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("shared", "settled"), [(False, [("k", True)]), (True, [])], ids=["sole", "shared"])
async def test_an_upload_another_unfinished_job_uses_is_left_to_that_job(shared, settled) -> None:
    """A replacement can be admitted with the same upload key while this job runs. Deleting the
    object when this job ends would leave the replacement nothing to read, and no retry brings it back: the job asks
    first, under the key's lock, and leaves the upload to the last job using it."""
    jobs = _Jobs()
    jobs.upload_shared = shared
    worker, runtime = _decider(jobs, sender=_Sent())
    settle = runtime.settle_upload

    async def checked_settle(*args, **kwargs):
        assert jobs.inside_release
        await settle(*args, **kwargs)

    runtime.settle_upload = checked_settle
    run = _run_of()
    run.ended = DocumentStatus.COMPLETED

    await worker._after_run(run, "/data/x", MagicMock())

    assert jobs.upload_releases == [{"job_id": "job-1", "object_key": "k"}]
    assert runtime.settled == settled


@pytest.mark.asyncio
async def test_time_spent_finishing_reports_counts_towards_the_write_deadline(monkeypatch):
    from types import SimpleNamespace

    import services.workers.indexing_worker as module

    worker = _queue_worker(shutdown_grace_seconds=1, vector_write_timeout=73)
    run = _register(worker, _run_of())
    run.reporting = True
    run.task = asyncio.create_task(asyncio.sleep(0))
    clock = iter([100, 120])
    waits = []

    async def wait(tasks, *, timeout):
        waits.append(timeout)
        return (set(), set(tasks)) if len(waits) == 1 else (set(tasks), set())

    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    monkeypatch.setattr(module, "asyncio", SimpleNamespace(wait=wait))
    await worker._drain()
    await run.task

    assert waits == [1, module.FINISH_TIMEOUT_SECONDS, 53 + module.DRAIN_ABANDON_TIMEOUT_SECONDS]


# --- The lanes' engines: started before the first claim, closed on the way out (#1585) ---


def _quiet_heartbeat(worker: QueueWorker, monkeypatch, started: list | None = None) -> None:
    monkeypatch.setattr(worker._heartbeat, "start", lambda: started.append(True) if started is not None else None)
    monkeypatch.setattr(worker._heartbeat, "stop", lambda: None)


def _lane_job(lane: str, job_id: str, attempt: int = 1) -> IndexationJob:
    return IndexationJob(id=job_id, partition="p", file_id=job_id, attempt=attempt, lane=lane, object_key="k")


@pytest.mark.asyncio
async def test_the_lanes_start_before_the_first_claim_and_close_after_the_drain(monkeypatch) -> None:
    worker = _queue_worker(lanes=["gpu-marker"], lane_concurrency={"gpu-marker": 2})
    runtime = worker._runtime
    _quiet_heartbeat(worker, monkeypatch)
    seen_at_claim: list = []

    async def claim() -> list:
        seen_at_claim.append((list(runtime.lifecycle), worker.ready))
        worker.request_shutdown()
        seen_at_claim.append(worker.ready)  # a probe stops routing here before the drain ends
        return []

    worker._claim = claim

    await asyncio.wait_for(worker.run(), 5)

    assert seen_at_claim == [([("start", ["gpu-marker"])], True), False]
    assert runtime.lifecycle == [("start", ["gpu-marker"]), ("close", ENGINE_CLOSE_GRACE_SECONDS)]
    assert not worker.ready


@pytest.mark.asyncio
async def test_a_failed_start_claims_nothing_closes_what_it_started_and_raises(monkeypatch) -> None:
    worker = _queue_worker(lanes=["gpu-docling"])
    runtime = worker._runtime
    started: list = []
    _quiet_heartbeat(worker, monkeypatch, started)

    async def start(lanes) -> None:
        runtime.lifecycle.append(("start", list(lanes)))
        raise RuntimeError("CUDA out of memory")

    async def claim() -> list:
        raise AssertionError("claimed before the lanes started")

    runtime.start = start
    worker._claim = claim

    with pytest.raises(RuntimeError, match="CUDA out of memory"):
        await asyncio.wait_for(worker.run(), 5)

    assert runtime.lifecycle == [("start", ["gpu-docling"]), ("close", ENGINE_CLOSE_GRACE_SECONDS)]
    assert started == []  # no heartbeat: there is no lease to renew
    assert not worker.ready


@pytest.mark.asyncio
async def test_a_shutdown_while_the_lanes_start_closes_them_and_claims_nothing(monkeypatch) -> None:
    worker = _queue_worker(lanes=["gpu-marker"])
    runtime = worker._runtime
    started: list = []
    _quiet_heartbeat(worker, monkeypatch, started)
    loading = asyncio.Event()
    ready_while_loading: list[bool] = []

    async def start(lanes) -> None:
        loading.set()
        await asyncio.Event().wait()  # Marker's models, still loading

    async def claim() -> list:
        raise AssertionError("claimed before the lanes started")

    runtime.start = start
    worker._claim = claim
    running = asyncio.create_task(worker.run())
    await asyncio.wait_for(loading.wait(), 5)
    ready_while_loading.append(worker.ready)
    worker.request_shutdown()

    await asyncio.wait_for(running, 5)

    assert ready_while_loading == [False]
    assert runtime.lifecycle == [("close", ENGINE_CLOSE_GRACE_SECONDS)]
    assert started == []


@pytest.mark.asyncio
async def test_lanes_that_outlast_the_start_timeout_close_and_fail_the_worker(monkeypatch) -> None:
    """A model load that hangs: the worker exits with an error, and its deployment restarts it."""
    worker = _queue_worker(lanes=["gpu-marker"], start_timeout=0.05)
    runtime = worker._runtime
    started: list = []
    _quiet_heartbeat(worker, monkeypatch, started)
    start_cancelled = asyncio.Event()

    async def start(lanes) -> None:
        try:
            await asyncio.Event().wait()  # an initializer that never returns
        except asyncio.CancelledError:
            start_cancelled.set()
            raise

    async def claim() -> list:
        raise AssertionError("claimed before the lanes started")

    runtime.start = start
    worker._claim = claim

    with pytest.raises(TimeoutError, match="did not start within 0.05 s"):
        await asyncio.wait_for(worker.run(), 5)

    assert start_cancelled.is_set()
    assert runtime.lifecycle == [("close", ENGINE_CLOSE_GRACE_SECONDS)]
    assert started == []
    assert not worker.ready


@pytest.mark.asyncio
async def test_a_run_cancelled_while_the_lanes_start_stops_the_start_and_closes_them(monkeypatch) -> None:
    worker = _queue_worker(lanes=["gpu-marker"])
    runtime = worker._runtime
    started: list = []
    _quiet_heartbeat(worker, monkeypatch, started)
    loading = asyncio.Event()
    start_cancelled = asyncio.Event()

    async def start(lanes) -> None:
        loading.set()
        try:
            await asyncio.Event().wait()  # Marker's models, still loading
        except asyncio.CancelledError:
            start_cancelled.set()
            raise

    runtime.start = start
    running = asyncio.create_task(worker.run())
    await asyncio.wait_for(loading.wait(), 5)
    running.cancel()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(running, 5)

    assert start_cancelled.is_set()
    assert runtime.lifecycle == [("close", ENGINE_CLOSE_GRACE_SECONDS)]
    assert started == []


@pytest.mark.asyncio
async def test_a_close_that_fails_while_cancelled_does_not_swallow_the_cancel(monkeypatch) -> None:
    worker = _queue_worker(lanes=["gpu-marker"])
    runtime = worker._runtime
    _quiet_heartbeat(worker, monkeypatch, [])
    loading = asyncio.Event()

    async def start(lanes) -> None:
        loading.set()
        await asyncio.Event().wait()

    async def close(grace) -> None:
        raise RuntimeError("engine already gone")

    runtime.start = start
    runtime.close = close
    running = asyncio.create_task(worker.run())
    await asyncio.wait_for(loading.wait(), 5)
    running.cancel()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(running, 5)


@pytest.mark.asyncio
async def test_a_heartbeat_that_cannot_start_closes_the_lanes(monkeypatch) -> None:
    worker = _queue_worker(lanes=["gpu-marker"])
    runtime = worker._runtime

    def no_connection() -> None:
        raise TimeoutError("The heartbeat could not open its database connection in time.")

    stopped: list = []
    monkeypatch.setattr(worker._heartbeat, "start", no_connection)
    monkeypatch.setattr(worker._heartbeat, "stop", lambda: stopped.append(True))

    with pytest.raises(TimeoutError):
        await asyncio.wait_for(worker.run(), 5)

    assert runtime.lifecycle == [("start", ["gpu-marker"]), ("close", ENGINE_CLOSE_GRACE_SECONDS)]
    assert stopped == [True]  # its thread may have started before the error


@pytest.mark.asyncio
async def test_a_loop_that_fails_stops_its_jobs_before_it_closes_their_engines(monkeypatch) -> None:
    """Closed under a converting job, an engine would fail it as if the file had: an email would skip the attachment."""
    worker = _queue_worker(lanes=["gpu-marker"])
    runtime = worker._runtime
    _quiet_heartbeat(worker, monkeypatch)
    order: list[str] = []
    converting = asyncio.Event()

    async def job() -> None:
        converting.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            order.append("job stopped")
            raise

    run = _register(worker, _Run(job=_lane_job("gpu-marker", "pdf")))

    async def claim() -> list:
        run.task = asyncio.create_task(job())
        await converting.wait()
        raise LookupError("unexpected")

    close = runtime.close

    async def recording_close(grace) -> None:
        order.append("engines closed")
        await close(grace)

    worker._claim = claim
    runtime.close = recording_close

    with pytest.raises(LookupError):
        await asyncio.wait_for(worker.run(), 5)

    assert order == ["job stopped", "engines closed"]
    assert run.stopped_by == "shutdown"


@pytest.mark.asyncio
async def test_a_loop_that_fails_still_closes_the_lanes(monkeypatch) -> None:
    worker = _queue_worker(lanes=["gpu-marker"])
    runtime = worker._runtime
    stopped: list = []
    monkeypatch.setattr(worker._heartbeat, "start", lambda: None)
    monkeypatch.setattr(worker._heartbeat, "stop", lambda: stopped.append(True))

    async def claim() -> list:
        raise LookupError("unexpected")

    worker._claim = claim

    with pytest.raises(LookupError):
        await asyncio.wait_for(worker.run(), 5)

    assert runtime.lifecycle[-1] == ("close", ENGINE_CLOSE_GRACE_SECONDS)
    assert stopped == [True]


@pytest.mark.asyncio
async def test_an_engine_close_that_never_ends_does_not_hold_the_stop_past_its_bound(monkeypatch) -> None:
    """A child that won't die: each slot's kill waits for it in turn, and the stop budget counts the bound."""
    from services.workers import indexing_worker

    monkeypatch.setattr(indexing_worker, "ENGINE_CLOSE_TIMEOUT_SECONDS", 0.05)
    worker = _queue_worker(lanes=["gpu-marker"])
    runtime = worker._runtime
    stopped: list = []
    monkeypatch.setattr(worker._heartbeat, "start", lambda: None)
    monkeypatch.setattr(worker._heartbeat, "stop", lambda: stopped.append(True))
    closing = asyncio.Event()

    async def close(grace: float) -> None:
        closing.set()
        await asyncio.Event().wait()

    async def claim() -> list:
        worker.request_shutdown()
        return []

    runtime.close = close
    worker._claim = claim

    await asyncio.wait_for(worker.run(), 5)

    assert closing.is_set() and stopped == [True]
    [left] = worker._pending  # held, not cancelled: the shared close may still be under way
    assert not left.done()
    left.cancel()


class _LaneJobs(_Jobs):
    def __init__(self) -> None:
        super().__init__()
        self.claims: list[dict[str, Any]] = []
        self.claimed: list[IndexationJob] = []

    async def claim_jobs(self, **kwargs: Any) -> list[IndexationJob]:
        self.claims.append({key: kwargs[key] for key in ("lanes", "limit", "lane_limits")})
        return self.claimed[: kwargs["limit"]]


def _lane_worker(jobs: _LaneJobs, **kwargs: Any) -> QueueWorker:
    async def open_repository():
        raise AssertionError("not started")

    worker = QueueWorker(
        runtime=_Runtime(),
        job_repo=jobs,
        document_repo=object(),
        vector_store=object(),
        open_heartbeat_repository=open_repository,
        owner="me",
        **kwargs,
    )
    worker._shutdown = asyncio.Event()
    return worker


@pytest.mark.asyncio
async def test_every_lane_is_claimed_at_once_up_to_its_own_free_concurrency() -> None:
    """Two GPU lanes on one host: a single limit of 4 could take 4 Marker jobs for 2 Marker slots.

    One claim for both, so the repository keeps one order across them: a solo
    job next in Docling stops the Marker refills too.
    """
    jobs = _LaneJobs()
    worker = _lane_worker(
        jobs, lanes=["gpu-marker", "gpu-docling"], concurrency=4, lane_concurrency={"gpu-marker": 2, "gpu-docling": 1}
    )
    _register(worker, _Run(job=_lane_job("gpu-marker", "running")))

    assert await worker._claim() == []
    assert jobs.claims == [
        {"lanes": ["gpu-marker", "gpu-docling"], "limit": 2, "lane_limits": {"gpu-marker": 1, "gpu-docling": 1}}
    ]


@pytest.mark.asyncio
async def test_a_full_lane_is_still_named_with_no_room_so_its_solo_job_can_stop_the_claim() -> None:
    jobs = _LaneJobs()
    worker = _lane_worker(jobs, lanes=["gpu-marker", "cpu"], concurrency=3, lane_concurrency={"gpu-marker": 1})
    _register(worker, _Run(job=_lane_job("gpu-marker", "running")))
    _register(worker, _Run(job=_lane_job("cpu", "text")))

    await worker._claim()

    assert jobs.claims == [{"lanes": ["gpu-marker", "cpu"], "limit": 2, "lane_limits": {"gpu-marker": 0, "cpu": 2}}]


@pytest.mark.asyncio
async def test_a_worker_with_every_lane_full_does_not_claim() -> None:
    jobs = _LaneJobs()
    worker = _lane_worker(jobs, lanes=["gpu-marker", "gpu-docling"], concurrency=1)
    _register(worker, _Run(job=_lane_job("gpu-marker", "marker")))
    _register(worker, _Run(job=_lane_job("gpu-docling", "docling")))

    assert await worker._claim() == []
    assert jobs.claims == []


@pytest.mark.asyncio
async def test_a_shutdown_during_the_claim_gives_back_what_it_took() -> None:
    jobs = _LaneJobs()
    jobs.claimed = [_lane_job("gpu-marker", "late")]
    worker = _lane_worker(jobs, lanes=["gpu-marker", "gpu-docling"], concurrency=2)
    claim = jobs.claim_jobs

    async def shutdown_during_the_claim(**kwargs: Any) -> list[IndexationJob]:
        worker.request_shutdown()
        return await claim(**kwargs)

    jobs.claim_jobs = shutdown_during_the_claim

    assert await worker._claim() == []
    await asyncio.gather(*list(worker._pending))
    assert [entry["job_id"] for entry in jobs.given_back] == ["late"]
    assert len(jobs.claims) == 1


def test_the_lane_limits_size_the_indexing_worker() -> None:
    worker = _queue_worker(lanes=["cpu", "gpu-marker"], concurrency=4, lane_concurrency={"gpu-marker": 2})

    assert worker._runtime.max_active_tasks == 6


def test_a_lane_without_a_limit_of_its_own_runs_the_worker_s_concurrency() -> None:
    worker = _queue_worker(lanes=["cpu"], concurrency=3)

    assert worker._lane_limits == {"cpu": 3}
    assert worker._runtime.max_active_tasks == 3


@pytest.mark.parametrize(
    ("lane_concurrency", "message"),
    [({"gpu-docling": 1}, "doesn't serve: \\['gpu-docling'\\]"), ({"gpu-marker": 0}, "each lane")],
)
def test_lane_concurrency_must_name_served_lanes_and_allow_a_job(lane_concurrency, message) -> None:
    with pytest.raises(ValueError, match=message):
        _queue_worker(lanes=["gpu-marker"], lane_concurrency=lane_concurrency)
