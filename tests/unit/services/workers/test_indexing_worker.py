"""The queue worker's heartbeat and identity, without a database (IDX_03, "Lease and heartbeat")."""

from __future__ import annotations

import asyncio
import re
import threading
from typing import Any
from unittest.mock import MagicMock

import pytest
from services.workers.indexing_worker import Heartbeat, QueueWorker, new_lease_owner


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class _Repo:
    """Answers each heartbeat with the next scripted answer: a dict, or an exception to raise."""

    def __init__(self, answers: list[Any], clock: _Clock, step: float) -> None:
        self.answers = answers
        self.clock = clock
        self.step = step
        self.calls: list[dict[str, Any]] = []
        self.done = threading.Event()

    async def heartbeat_jobs(self, **kwargs: Any) -> dict[str, bool]:
        self.calls.append(kwargs)
        self.clock.now += self.step
        answer = self.answers.pop(0) if self.answers else {}
        if not self.answers:
            self.done.set()
        if isinstance(answer, BaseException):
            raise answer
        return answer


def _heartbeat(repo: _Repo, clock: _Clock, claims: list[tuple[str, int]], **kwargs: Any):
    renewed: list[tuple[list[tuple[str, int]], dict[str, bool]]] = []
    fenced: list[float] = []
    closed = threading.Event()

    async def open_repository():
        async def close() -> None:
            closed.set()

        return repo, close

    heartbeat = Heartbeat(
        open_repository,
        owner="host-1-abcd",
        claims=lambda: list(claims),
        on_renewed=lambda sent, answer: renewed.append((sent, answer)),
        on_self_fence=lambda: fenced.append(clock.now),
        lease_seconds=90,
        interval_seconds=0.01,
        monotonic=clock,
        **kwargs,
    )
    return heartbeat, renewed, fenced, closed


def test_the_lease_owner_is_unique_per_process_start() -> None:
    owner = new_lease_owner()

    assert re.fullmatch(r".+-\d+-[0-9a-f]{8}", owner)
    assert new_lease_owner() != owner


def test_it_renews_every_held_claim_in_one_call_and_hands_over_the_answer() -> None:
    clock = _Clock()
    repo = _Repo([{"job-1": False, "job-2": True}], clock, step=30)
    heartbeat, renewed, fenced, closed = _heartbeat(repo, clock, [("job-1", 1), ("job-2", 3)])

    heartbeat.start()
    assert repo.done.wait(5)
    heartbeat.stop()

    assert repo.calls[0] == {"claims": [("job-1", 1), ("job-2", 3)], "owner": "host-1-abcd", "lease_seconds": 90}
    assert renewed[0] == ([("job-1", 1), ("job-2", 3)], {"job-1": False, "job-2": True})
    assert fenced == []
    assert closed.wait(5)


def test_a_full_lease_without_a_renewal_fences_the_worker_once() -> None:
    """IDX_03B_SPEC section 7: 90 s without a successful heartbeat stops every job."""
    clock = _Clock()
    down = ConnectionError("database unreachable")
    repo = _Repo([down, down, down, {"job-1": False}], clock, step=30)
    heartbeat, renewed, fenced, _ = _heartbeat(repo, clock, [("job-1", 1)])

    heartbeat.start()
    assert repo.done.wait(5)
    heartbeat.stop()

    assert fenced == [90]  # the third failure, a full lease after the last success
    assert renewed == [([("job-1", 1)], {"job-1": False})]


def test_failures_shorter_than_a_lease_do_not_fence() -> None:
    clock = _Clock()
    down = ConnectionError("blip")
    repo = _Repo([down, down, {"job-1": False}, down, down, {"job-1": False}], clock, step=30)
    heartbeat, _, fenced, _ = _heartbeat(repo, clock, [("job-1", 1)])

    heartbeat.start()
    assert repo.done.wait(5)
    heartbeat.stop()

    assert fenced == []


def test_holding_nothing_is_never_fenced() -> None:
    clock = _Clock()
    repo = _Repo([], clock, step=30)
    heartbeat, renewed, fenced, _ = _heartbeat(repo, clock, [])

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


class _Runtime:
    def build_worker(self, task_state, *, max_active_tasks: int) -> object:
        return object()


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


@pytest.mark.asyncio
async def test_a_cancel_request_marks_the_run_and_a_stale_answer_is_ignored() -> None:
    from core.models.catalog import IndexationJob
    from services.workers.indexing_worker import _Run

    worker = _queue_worker()
    current = _Run(job=IndexationJob(id="job-1", attempt=2, lane="cpu"))
    worker._runs["job-1"] = current

    worker._on_renewed([("job-1", 1)], {"job-1": True})  # an answer about an earlier attempt
    assert not current.cancel_requested

    worker._on_renewed([("job-1", 2)], {"job-1": True})
    assert current.cancel_requested


@pytest.mark.asyncio
async def test_self_fencing_stops_every_run() -> None:
    from core.models.catalog import IndexationJob
    from services.workers.indexing_worker import _Run

    worker = _queue_worker()
    blocker = asyncio.Event()
    runs = []
    for index in (1, 2):
        run = _Run(job=IndexationJob(id=f"job-{index}", attempt=1, lane="cpu"))
        run.task = asyncio.create_task(blocker.wait())
        worker._runs[run.job.id] = run
        runs.append(run)

    worker._on_self_fence()
    await asyncio.gather(*(run.task for run in runs), return_exceptions=True)

    assert [run.stopped_by for run in runs] == ["self_fenced", "self_fenced"]
    assert all(run.task.cancelled() for run in runs)


# --- The decisions around a run, with a scripted job row -----------------------------


class _Jobs:
    def __init__(self, row: Any = None, *, raises: bool = False) -> None:
        self.row = row
        self.raises = raises
        self.given_back: list[dict[str, Any]] = []
        self.callbacks: list[str] = []

    async def get_job(self, job_id: str) -> Any:
        if self.raises:
            raise ConnectionError("down")
        return self.row

    async def give_back_job(self, **kwargs: Any) -> bool:
        self.given_back.append(kwargs)
        return True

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
    def __init__(self) -> None:
        self.deleted: list[dict[str, Any]] = []

    async def delete_by_filter(self, filters: dict[str, Any]) -> int:
        self.deleted.append(filters)
        return 0


class _Uploads(_Runtime):
    def __init__(self) -> None:
        self.settled: list[tuple[Any, bool]] = []

    async def settle_upload(self, object_key, path, *, succeeded: bool) -> None:
        self.settled.append((object_key, succeeded))


def _row(status: str, *, attempt: int = 2, owner: str = "me", error_code: str | None = None) -> Any:
    from core.models.catalog import DocumentStatus, IndexationJob

    return IndexationJob(
        id="job-1", status=DocumentStatus(status), attempt=attempt, lease_owner=owner, error_code=error_code, lane="cpu"
    )


def _decider(jobs: _Jobs, *, indexed_by_job: str | None = None, sender: Any = None) -> tuple[QueueWorker, Any]:
    async def open_repository():
        raise AssertionError("not started")

    runtime = _Uploads()
    worker = QueueWorker(
        runtime=runtime,
        job_repo=jobs,
        document_repo=_Documents(indexed_by_job),
        vector_store=_Vectors(),
        lanes=["cpu"],
        concurrency=1,
        open_heartbeat_repository=open_repository,
        owner="me",
        callback_sender=sender,
    )
    return worker, runtime


def _run_of(attempt: int = 2) -> Any:
    from core.models.catalog import IndexationJob
    from services.workers.indexing_worker import _Run

    return _Run(job=IndexationJob(id="job-1", partition="p", file_id="f1", attempt=attempt, lane="cpu", object_key="k"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("row", "raises", "stopped"),
    [
        (_row("SERIALIZING"), False, False),  # a transient miss: still this attempt's
        (_row("COMPLETED"), False, False),  # this attempt's own settle won the race
        (_row("QUEUED"), False, True),  # reclaimed by the sweeper
        (_row("SERIALIZING", attempt=3, owner="other"), False, True),  # claimed by another worker
        (None, False, True),  # gone
        (None, True, True),  # can't tell: presumed lost
    ],
    ids=["transient", "own-settle", "requeued", "reclaimed", "gone", "unreadable"],
)
async def test_a_missed_renewal_stops_the_run_only_when_the_attempt_is_lost(row, raises, stopped) -> None:
    worker, _ = _decider(_Jobs(row, raises=raises))
    run = _run_of()
    stops: list[str] = []
    worker._stop_run = lambda _run, reason: stops.append(reason)

    await worker._confirm_lost(run)

    assert stops == (["lost"] if stopped else [])


@pytest.mark.asyncio
@pytest.mark.parametrize(("reason", "given_back"), [("shutdown", True), ("lost", False), ("self_fenced", False)])
async def test_a_stopped_run_removes_its_own_chunks_and_on_shutdown_gives_its_lease_back(reason, given_back) -> None:
    jobs = _Jobs()
    worker, _ = _decider(jobs)
    run = _run_of()
    run.stopped_by = reason

    await worker._after_stop(run, MagicMock())

    assert [f["_openrag_indexing_attempt"] for f in worker._vectors.deleted] == [2]
    assert jobs.given_back == ([{"job_id": "job-1", "attempt": 2, "owner": "me"}] if given_back else [])


@pytest.mark.asyncio
async def test_a_stopped_run_that_committed_keeps_its_chunks() -> None:
    """They are the file's vectors: the next attempt finishes the job (R8)."""
    worker, _ = _decider(_Jobs(), indexed_by_job="job-1")
    run = _run_of()
    run.stopped_by = "shutdown"

    await worker._after_stop(run, MagicMock())

    assert worker._vectors.deleted == []


class _Sent:
    def __init__(self) -> None:
        self.statuses: list[str] = []

    async def __call__(self, url, partition, file_id, status, **kwargs) -> None:
        self.statuses.append(status)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("row", "callback", "settled"),
    [
        (_row("COMPLETED"), True, [("k", True)]),
        (_row("FAILED", error_code="unexpected"), True, [("k", False)]),
        (_row("CANCELLED"), False, [("k", False)]),
        (_row("FAILED", error_code="poison"), False, []),  # the sweeper's, with its own callback
        (_row("COMPLETED", attempt=3), False, []),  # a later attempt's
        (_row("COMPLETED", owner="other"), False, []),  # another worker's
        (_row("QUEUED"), False, []),  # retried: the upload stays for the next attempt
        (_row("SERIALIZING"), False, []),
    ],
    ids=["completed", "failed", "cancelled", "poisoned", "later-attempt", "other-owner", "requeued", "running"],
)
async def test_only_a_job_this_attempt_ended_is_called_back_and_its_upload_settled(row, callback, settled) -> None:
    sent = _Sent()
    worker, runtime = _decider(_Jobs(row), sender=sent)

    await worker._after_run(_run_of(), "/data/x", MagicMock())

    assert sent.statuses == (["success"] if callback else [])
    assert runtime.settled == settled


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
    run = _run_of(attempt=1)

    await worker._run_attempt(run, {}, {"file_id": "f1"}, "/data/x", MagicMock())

    assert calls == ["start"]
