"""``JobsTaskState`` reports a queue attempt on its ``jobs`` row, under the attempt's fencing token."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from core.models.catalog import DocumentStatus
from core.ports.task_state import TaskRef, TaskStatePort
from core.utils.failure_kind import Failure
from services.workers.jobs_task_state import JobsTaskState

TASK = TaskRef(task_id="job-1", partition="p", file_id="f1", user_id=42, attempt=3, lease_owner="host-1-abc")
FAILURE = Failure("fatal", "unexpected", retryable=False)


class _Jobs:
    """Records the job repository calls; answers what each test sets."""

    def __init__(
        self,
        *,
        renewed: dict[str, bool] | None = None,
        settled: str = "settled",
        failed: str = "failed",
        raises: Exception | None = None,
    ) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._renewed = {"job-1": False} if renewed is None else renewed
        self._settled = settled
        self._failed = failed
        self._raises = raises

    def _record(self, name: str, kwargs: dict[str, Any]) -> None:
        self.calls.append((name, kwargs))
        if self._raises is not None:
            raise self._raises

    async def heartbeat_jobs(self, **kwargs: Any) -> dict[str, bool]:
        self._record("heartbeat_jobs", kwargs)
        return self._renewed

    async def start_job(self, **kwargs: Any) -> bool | None:
        self._record("start_job", kwargs)
        return self._renewed.get(kwargs["job_id"])

    async def settle_job(self, **kwargs: Any) -> str:
        self._record("settle_job", kwargs)
        return self._settled

    async def fail_job(self, **kwargs: Any) -> str:
        self._record("fail_job", kwargs)
        return self._failed


def test_it_is_a_task_state_port() -> None:
    assert isinstance(JobsTaskState(_Jobs(), lease_seconds=90), TaskStatePort)


@pytest.mark.asyncio
async def test_start_renews_the_attempts_lease_and_records_its_start_only() -> None:
    jobs = _Jobs()

    assert await JobsTaskState(jobs, lease_seconds=90).start(TASK) is True

    assert jobs.calls == [
        ("start_job", {"job_id": "job-1", "attempt": 3, "owner": "host-1-abc", "lease_seconds": 90}),
    ]


@pytest.mark.asyncio
async def test_start_is_false_for_an_attempt_that_lost_its_claim() -> None:
    jobs = _Jobs(renewed={})

    assert await JobsTaskState(jobs, lease_seconds=90).start(TASK) is False

    assert [name for name, _ in jobs.calls] == ["start_job"]


@pytest.mark.asyncio
async def test_start_ends_a_job_cancelled_while_it_waited() -> None:
    jobs = _Jobs(renewed={"job-1": True})

    assert await JobsTaskState(jobs, lease_seconds=90).start(TASK) is False

    assert jobs.calls[1] == (
        "settle_job",
        {"job_id": "job-1", "attempt": 3, "owner": "host-1-abc", "status": DocumentStatus.CANCELLED},
    )


@pytest.mark.asyncio
async def test_start_raises_when_the_jobs_table_cannot_be_reached() -> None:
    with pytest.raises(ConnectionError):
        await JobsTaskState(_Jobs(raises=ConnectionError("down")), lease_seconds=90).start(TASK)


@pytest.mark.asyncio
async def test_complete_settles_with_the_degraded_stages() -> None:
    jobs = _Jobs()

    assert await JobsTaskState(jobs, lease_seconds=90).complete(TASK, ["captioning"]) == "completed"

    assert jobs.calls == [
        (
            "settle_job",
            {
                "job_id": "job-1",
                "attempt": 3,
                "owner": "host-1-abc",
                "status": DocumentStatus.COMPLETED,
                "degraded_stages": ["captioning"],
            },
        )
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["stale", "committed"])
async def test_complete_by_a_stale_attempt_sends_no_callback(outcome: str) -> None:
    assert await JobsTaskState(_Jobs(settled=outcome), lease_seconds=90).complete(TASK, []) == "cancelled"


@pytest.mark.asyncio
async def test_fail_passes_the_classified_failure_with_the_token() -> None:
    jobs = _Jobs()

    await JobsTaskState(jobs, lease_seconds=90).fail(TASK, FAILURE, "Traceback ...", "RuntimeError: boom")

    assert jobs.calls == [
        (
            "fail_job",
            {
                "job_id": "job-1",
                "attempt": 3,
                "owner": "host-1-abc",
                "error": "Traceback ...",
                "error_reason": "RuntimeError: boom",
                "failure": FAILURE,
            },
        )
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "callback_due"),
    [
        ("failed", True),
        ("poisoned", True),
        ("budget_exhausted", True),
        ("requeued", False),
        ("cancelled", False),
        ("stale", False),
    ],
)
async def test_fail_has_the_callback_sent_only_when_the_job_ended(outcome: str, callback_due: bool) -> None:
    jobs = _Jobs(failed=outcome)

    assert await JobsTaskState(jobs, lease_seconds=90).fail(TASK, FAILURE, "tb", "reason") is callback_due


@pytest.mark.asyncio
async def test_fail_raises_when_the_outcome_is_unknown() -> None:
    """Unlike the Ray adapter: the sweeper settles the job later and sends its callback then."""
    with pytest.raises(ConnectionError):
        await JobsTaskState(_Jobs(raises=ConnectionError("down")), lease_seconds=90).fail(TASK, FAILURE, "tb", "r")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "task",
    [
        TaskRef(task_id="job-1", partition="p"),
        TaskRef(task_id="job-1", partition="p", attempt=3),
        TaskRef(task_id="job-1", partition="p", lease_owner="host-1-abc"),
    ],
    ids=["no-token", "no-owner", "no-attempt"],
)
async def test_every_call_needs_the_whole_fencing_token(task: TaskRef) -> None:
    jobs = _Jobs()
    state = JobsTaskState(jobs, lease_seconds=90)

    for call in (state.start(task), state.complete(task, []), state.fail(task, FAILURE, "tb", "r")):
        with pytest.raises(ValueError, match="fencing token"):
            await call

    assert jobs.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("settled", "ended"), [("settled", [DocumentStatus.CANCELLED]), ("stale", [])])
async def test_the_report_hooks_see_a_cancel_ended_at_the_start(settled: str, ended: list) -> None:
    """The worker settles the upload of a job its own start ended, and only that."""
    reports: list[str] = []
    ends: list[DocumentStatus] = []
    state = JobsTaskState(
        _Jobs(renewed={"job-1": True}, settled=settled),
        lease_seconds=90,
        on_report=lambda task: reports.append(task.task_id),
        on_end=lambda task, status: ends.append(status),
    )

    assert await state.start(TASK) is False

    assert reports == ["job-1"] and ends == ended


@pytest.mark.asyncio
async def test_a_start_that_only_renews_reports_nothing() -> None:
    reports: list[str] = []
    state = JobsTaskState(_Jobs(), lease_seconds=90, on_report=lambda task: reports.append(task.task_id))

    assert await state.start(TASK) is True
    assert reports == []


class _SlowJobs(_Jobs):
    """The report commits after a while; a stop can land before it answers."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.sent = asyncio.Event()

    async def settle_job(self, **kwargs: Any) -> str:
        self.sent.set()
        await asyncio.sleep(0.05)
        return await super().settle_job(**kwargs)

    async def fail_job(self, **kwargs: Any) -> str:
        self.sent.set()
        await asyncio.sleep(0.05)
        return await super().fail_job(**kwargs)


async def _stop_mid_report(jobs: _SlowJobs, report) -> list:
    ended: list = []
    state = JobsTaskState(jobs, lease_seconds=90, on_end=lambda task, status: ended.append(status))
    run = asyncio.create_task(report(state))
    await asyncio.wait_for(jobs.sent.wait(), 1)
    run.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(run, 1)
    return ended


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("report", "jobs", "expected"),
    [
        (lambda state: state.complete(TASK, []), {"settled": "settled"}, [DocumentStatus.COMPLETED]),
        (lambda state: state.complete(TASK, []), {"settled": "deleted"}, [DocumentStatus.CANCELLED]),
        (lambda state: state.complete(TASK, []), {"settled": "stale"}, []),
        (lambda state: state.fail(TASK, FAILURE, "tb", "boom"), {"failed": "failed"}, [DocumentStatus.FAILED]),
        (lambda state: state.fail(TASK, FAILURE, "tb", "boom"), {"failed": "requeued"}, []),
        (lambda state: state.start(TASK), {"renewed": {"job-1": True}}, [DocumentStatus.CANCELLED]),
    ],
    ids=["completed", "deleted", "stale", "failed", "requeued", "cancelled-at-start"],
)
async def test_a_stop_mid_report_still_tells_how_the_report_ended_the_job(report, jobs, expected) -> None:
    """CodeRabbit on #1614: a stop landing after the report committed must not lose its outcome, which the callback
    and the upload's settlement follow; a stale or requeued answer still tells nothing."""
    assert await _stop_mid_report(_SlowJobs(**jobs), report) == expected


@pytest.mark.asyncio
async def test_a_stop_mid_report_whose_report_fails_tells_nothing_and_still_stops() -> None:
    class _Failing(_SlowJobs):
        async def settle_job(self, **kwargs: Any) -> str:
            self.sent.set()
            await asyncio.sleep(0.05)
            raise ConnectionError("database gone")

    assert await _stop_mid_report(_Failing(), lambda state: state.complete(TASK, [])) == []


@pytest.mark.asyncio
async def test_a_stop_mid_report_waits_a_bounded_time_for_a_report_stuck_on_the_pool(monkeypatch) -> None:
    """CodeRabbit on #1614: a report waiting for a pool connection is bounded by nothing but this wait; past it, the
    report is cancelled (it committed nothing), and the stop goes on, so a shutdown can't hang on an exhausted pool."""
    import services.workers.jobs_task_state as jobs_task_state

    monkeypatch.setattr(jobs_task_state, "REPORT_WAIT_SECONDS", 0.05)

    class _Exhausted(_SlowJobs):
        async def settle_job(self, **kwargs: Any) -> str:
            self.sent.set()
            await asyncio.Event().wait()  # never gets a connection
            return "settled"

    ended = await _stop_mid_report(_Exhausted(), lambda state: state.complete(TASK, []))

    assert ended == []


class _AnswerLost(_Jobs):
    """The report commits, then its answer is lost; the job's row says what it did."""

    def __init__(self, row: Any) -> None:
        super().__init__(raises=ConnectionResetError("connection lost after the commit"))
        self.row = row

    async def get_job(self, job_id: str) -> Any:
        return self.row


def _job_row(status: str, *, attempt: int = 3, owner: str = "host-1-abc", error_reason: str | None = None) -> Any:
    from core.models.catalog import IndexationJob

    return IndexationJob(
        id="job-1",
        status=DocumentStatus(status),
        attempt=attempt,
        lease_owner=owner,
        error_reason=error_reason,
        lane="cpu",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("row", "expected"),
    [
        (_job_row("COMPLETED"), [DocumentStatus.COMPLETED]),
        (_job_row("COMPLETED", attempt=4, owner="host-2"), []),  # another attempt's
        (_job_row("SERIALIZING"), []),  # the settle didn't commit
        (_job_row("CANCELLED"), []),  # not this report's doing
        (None, []),
    ],
    ids=["committed", "another-attempt", "not-committed", "cancelled", "gone"],
)
async def test_a_completion_whose_answer_is_lost_is_followed_up_if_its_row_shows_it(row, expected) -> None:
    """Andy's note 4 on #1614: a settle that commits but loses its answer raised, so the job got no callback and its
    upload wasn't settled. The row now tells whether this attempt's settle completed it; the error still raises."""
    ended: list[DocumentStatus] = []
    state = JobsTaskState(_AnswerLost(row), lease_seconds=90, on_end=lambda task, status: ended.append(status))

    with pytest.raises(ConnectionResetError):
        await state.complete(TASK, [])

    assert ended == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("row", "expected"),
    [
        (_job_row("FAILED", error_reason="r"), [DocumentStatus.FAILED]),
        (_job_row("CANCELLED", error_reason="r"), [DocumentStatus.CANCELLED]),
        (_job_row("FAILED", error_reason="the sweeper's reason"), []),  # poisoned by the sweeper
        (_job_row("QUEUED", error_reason="r"), []),  # requeued: nothing ended
        (_job_row("FAILED", attempt=4, error_reason="r"), []),
    ],
    ids=["failed", "cancelled", "sweeper", "requeued", "another-attempt"],
)
async def test_a_failure_whose_answer_is_lost_is_followed_up_if_its_row_shows_it(row, expected) -> None:
    ended: list[DocumentStatus] = []
    state = JobsTaskState(_AnswerLost(row), lease_seconds=90, on_end=lambda task, status: ended.append(status))

    with pytest.raises(ConnectionResetError):
        await state.fail(TASK, FAILURE, "tb", "r")

    assert ended == expected


@pytest.mark.asyncio
async def test_a_stop_mid_report_whose_answer_is_lost_is_followed_up_too() -> None:
    class _LostMidStop(_SlowJobs):
        async def settle_job(self, **kwargs: Any) -> str:
            self.sent.set()
            await asyncio.sleep(0.05)
            raise ConnectionResetError("connection lost after the commit")

        async def get_job(self, job_id: str) -> Any:
            return _job_row("COMPLETED")

    assert await _stop_mid_report(_LostMidStop(), lambda state: state.complete(TASK, [])) == [DocumentStatus.COMPLETED]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("report", "jobs", "counted"),
    [
        ("complete", _Jobs(settled="settled"), ["COMPLETED"]),
        ("complete", _Jobs(settled="stale"), []),
        ("complete", _Jobs(settled="committed"), []),
        ("complete", _Jobs(settled="deleted"), ["CANCELLED"]),
        ("fail", _Jobs(failed="failed"), ["FAILED"]),
        ("fail", _Jobs(failed="poisoned"), ["FAILED"]),
        ("fail", _Jobs(failed="requeued"), []),
        ("fail", _Jobs(failed="cancelled"), ["CANCELLED"]),
        ("fail", _Jobs(failed="stale"), []),
        ("start", _Jobs(renewed={"job-1": True}), ["CANCELLED"]),
        ("start", _Jobs(), []),
    ],
)
async def test_each_end_a_report_makes_is_counted_once(monkeypatch, report: str, jobs: _Jobs, counted: list) -> None:
    """#1601: without Ray there is no task-state actor to count ends; the report that ended the job does."""
    import services.workers.jobs_task_state as module

    seen: list[str] = []
    monkeypatch.setattr(module, "record_document_terminal", seen.append)
    state = JobsTaskState(jobs, lease_seconds=90)

    if report == "complete":
        await state.complete(TASK, [])
    elif report == "fail":
        await state.fail(TASK, FAILURE, "tb", "reason")
    else:
        await state.start(TASK)

    assert seen == counted
