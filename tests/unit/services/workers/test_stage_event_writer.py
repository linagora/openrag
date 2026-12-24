from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from uuid import uuid4

import pytest
import services.workers.stage_event_writer as stage_event_writer_module
from core.models.stage_progress import (
    StageEventStatus,
    StageProgressCoverage,
    StageProgressEvent,
    StageProgressSummary,
    StageProgressWorkerSnapshot,
    StageProgressWriteResult,
    StageTaskPhase,
)
from services.workers.stage_event_writer import StageEventWriter
from services.workers.stage_tracker import StageTracker


def _transition(task_id: str, sequence: int) -> StageProgressEvent:
    return StageProgressEvent(
        task_id=task_id,
        attempt=1,
        sequence=sequence,
        invocation_id=uuid4(),
        stage_id="parse",
        stage_rank=0,
        status=StageEventStatus.STARTED,
        occurred_at=datetime.now(UTC),
    )


def _summary(task_id: str, sequence: int = 0) -> StageProgressSummary:
    return StageProgressSummary(
        task_id=task_id,
        attempt=1,
        latest_sequence=sequence,
        snapshot_revision=sequence,
        phase=StageTaskPhase.PREPARING,
    )


class _Repo:
    def __init__(self, *, error: Exception | None = None) -> None:
        self.error = error
        self.calls = []

    async def write_stage_progress(self, *, events, summaries):
        self.calls.append((list(events), list(summaries)))
        if self.error is not None:
            raise self.error
        return None


class _PostgresError(RuntimeError):
    def __init__(self, sqlstate: str) -> None:
        super().__init__(f"PostgreSQL error {sqlstate}")
        self.sqlstate = sqlstate


@pytest.mark.asyncio
async def test_writer_bounds_event_queue_and_marks_known_drop() -> None:
    repo = _Repo()
    writer = StageEventWriter(repo, queue_capacity=1, flush_interval=10)

    assert writer.publish(_transition("one", 1), _summary("one", 1), ()) is True
    assert writer.publish(_transition("two", 1), _summary("two", 1), ()) is False
    assert writer.queued_event_count == 1
    assert writer.dropped_events == 1
    assert writer.pending_summaries["two"].known_loss is True

    await writer.close()
    assert sum(len(events) for events, _ in repo.calls) == 1


@pytest.mark.asyncio
async def test_writer_batches_transition_events_and_keeps_latest_summary() -> None:
    repo = _Repo()
    writer = StageEventWriter(repo, batch_size=32, flush_interval=10)
    tracker = StageTracker("task-1", deliver=writer.publish)
    writer.register_tracker(tracker)
    tracker.start_stage("parse", 0)
    tracker.finish_stage()
    tracker.start_stage("chunk", 2)
    tracker.finish_stage()

    await writer.close()

    events = [event for batch, _ in repo.calls for event in batch]
    summaries = [summary for _, rows in repo.calls for summary in rows]
    assert [event.sequence for event in events] == [1, 2, 3, 4]
    assert len(summaries) == 1
    assert summaries[0].latest_sequence == 4
    assert summaries[0].phase is StageTaskPhase.BETWEEN_STAGES


@pytest.mark.asyncio
async def test_writer_drops_failed_batch_on_shutdown_without_raising() -> None:
    repo = _Repo(error=RuntimeError("database unavailable"))
    writer = StageEventWriter(repo, flush_interval=10, retry_delay=0.001)
    writer.publish(_transition("task-1", 1), _summary("task-1", 1), ())

    await writer.close()

    assert len(repo.calls) == 3
    assert writer.write_failures == 1
    assert writer.dropped_events == 1
    assert repo.calls[2][0] == []
    assert repo.calls[2][1][0].known_loss is True


@pytest.mark.parametrize("sqlstate", ["22003", "23514"])
@pytest.mark.asyncio
async def test_permanent_data_error_drops_batch_and_marks_history_incomplete(
    monkeypatch: pytest.MonkeyPatch,
    sqlstate: str,
) -> None:
    repo = _Repo(error=_PostgresError(sqlstate))
    writer = StageEventWriter(repo, retry_delay=0)
    drops = []
    monkeypatch.setattr(
        stage_event_writer_module,
        "record_stage_event_drop",
        lambda reason, count=1: drops.append((reason, count)),
    )
    event = _transition("permanent-error", 1)
    summary = _summary("permanent-error", 1)
    writer._pending_ack[(event.task_id, event.attempt)] = None

    handled = await writer._write_batch([event], [summary])

    assert handled is True
    assert len(repo.calls) == 1
    assert writer.write_failures == 1
    assert writer.write_retries == 0
    assert writer.dropped_events == 1
    assert writer._pending_ack == {}
    assert event.task_id in writer._known_incomplete
    assert drops == [("write_failed", 1)]
    assert writer.pending_summaries[event.task_id].known_loss is True

    repo.error = None
    await writer._write_batch([], [writer._summaries.pop(event.task_id)])

    assert len(repo.calls) == 2
    assert repo.calls[1][1][0].known_loss is True
    assert writer.pending_summaries == {}


@pytest.mark.asyncio
async def test_partial_permanent_failure_drops_only_affected_task() -> None:
    class PartialFailureRepo:
        async def write_stage_progress(self, *, events, summaries):
            return StageProgressWriteResult(
                coverage=[StageProgressCoverage(task_id="valid-task", attempt=1, persisted_through_sequence=1)],
                permanent_failed_task_ids=["invalid-task"],
            )

    writer = StageEventWriter(PartialFailureRepo())
    invalid_event = _transition("invalid-task", 1)
    valid_event = _transition("valid-task", 1)
    writer._pending_ack[("invalid-task", 1)] = None
    writer._pending_ack[("valid-task", 1)] = None

    await writer._write_batch(
        [invalid_event, valid_event],
        [_summary("invalid-task", 1), _summary("valid-task", 1)],
    )

    assert writer.dropped_events == 1
    assert writer.write_failures == 1
    assert ("invalid-task", 1) not in writer._pending_ack
    assert "invalid-task" in writer._known_incomplete
    assert "valid-task" not in writer._known_incomplete
    assert writer._acknowledged[("valid-task", 1)] == 1
    assert writer.pending_summaries["invalid-task"].known_loss is True
    assert "valid-task" not in writer.pending_summaries


@pytest.mark.asyncio
async def test_permanent_loss_marker_failure_does_not_requeue_summary() -> None:
    repo = _Repo(error=_PostgresError("23514"))
    writer = StageEventWriter(repo, retry_delay=0)

    handled = await writer._write_batch([], [_summary("unwritable-marker").model_copy(update={"known_loss": True})])

    assert handled is True
    assert len(repo.calls) == 1
    assert writer.write_failures == 1
    assert writer.write_retries == 0
    assert writer.dropped_events == 0
    assert "unwritable-marker" in writer._known_incomplete
    assert writer.pending_summaries == {}


@pytest.mark.asyncio
async def test_permanent_summary_failure_queues_one_sanitized_loss_marker() -> None:
    repo = _Repo(error=_PostgresError("22001"))
    writer = StageEventWriter(repo, retry_delay=0)
    invalid_summary = _summary("summary-data-error", 3).model_copy(update={"current_stage_id": "x" * 65})

    handled = await writer._write_batch([], [invalid_summary])

    assert handled is True
    assert len(repo.calls) == 1
    loss_marker = writer.pending_summaries["summary-data-error"]
    assert loss_marker.known_loss is True
    assert loss_marker.latest_sequence == 3
    assert loss_marker.current_stage_id is None
    assert loss_marker.phase is StageTaskPhase.PREPARING

    repo.error = None
    await writer._write_batch([], [writer._summaries.pop("summary-data-error")])

    assert len(repo.calls) == 2
    persisted_marker = repo.calls[1][1][0]
    assert persisted_marker.known_loss is True
    assert persisted_marker.current_stage_id is None
    assert writer.pending_summaries == {}
    assert writer.write_retries == 0


@pytest.mark.asyncio
async def test_summary_queue_overflow_persists_loss_marker_for_evicted_task() -> None:
    class RecordingRepo(_Repo):
        def __init__(self) -> None:
            super().__init__()
            self.wrote_batch = asyncio.Event()

        async def write_stage_progress(self, *, events, summaries):
            await super().write_stage_progress(events=events, summaries=summaries)
            self.wrote_batch.set()
            return StageProgressWriteResult()

    repo = RecordingRepo()
    writer = StageEventWriter(repo, queue_capacity=1, shutdown_timeout=0.1)
    evicted_summary = _summary("evicted-summary", 5).model_copy(update={"attempt": 2})
    writer._put_latest_summary(evicted_summary)
    writer._put_latest_summary(_summary("incoming-summary", 1))

    marker = writer.pending_summaries["evicted-summary"]
    assert marker.known_loss is True
    assert marker.attempt == evicted_summary.attempt
    assert marker.latest_sequence == evicted_summary.latest_sequence
    assert len(writer._summaries) == 1
    assert len(writer._summary_overflow_markers) == 1

    writer._writer_task = asyncio.create_task(writer._run_writer())
    await asyncio.wait_for(repo.wrote_batch.wait(), timeout=0.1)
    await writer.close()

    persisted_summaries = [summary for _, batch in repo.calls for summary in batch]
    assert marker in persisted_summaries
    assert writer.pending_summaries == {}


def test_summary_marker_capacity_keeps_existing_loss_markers() -> None:
    writer = StageEventWriter(_Repo(), queue_capacity=1)
    first_summary = _summary("first-summary", 1)
    second_summary = _summary("second-summary", 1)
    deferred_summary = _summary("deferred-summary", 1)

    assert writer._put_latest_summary(first_summary) is True
    assert writer._put_latest_summary(second_summary) is True
    assert writer._summary_overflow_markers[first_summary.task_id].known_loss is True

    assert writer._put_latest_summary(deferred_summary) is False

    assert first_summary.task_id in writer._summary_overflow_markers
    assert second_summary.task_id in writer._summaries
    assert deferred_summary.task_id not in writer.pending_summaries
    assert deferred_summary.task_id in writer._known_incomplete


def test_summary_capacity_reserves_room_for_pending_event_loss_markers() -> None:
    writer = StageEventWriter(_Repo(), queue_capacity=1, max_active_tasks=1)
    writer._events.append(_transition("event-may-need-loss-marker", 1))

    assert writer._summary_capacity_saturated() is True


def test_summary_capacity_scales_for_worker_concurrency() -> None:
    writer = StageEventWriter(_Repo(), queue_capacity=1, max_active_tasks=3)

    assert writer._queue_capacity == 3
    assert writer._summary_capacity_limit == 3


@pytest.mark.asyncio
async def test_new_indexing_work_waits_until_summary_capacity_recovers() -> None:
    class RecordingRepo(_Repo):
        def __init__(self) -> None:
            super().__init__()
            self.wrote_batch = asyncio.Event()

        async def write_stage_progress(self, *, events, summaries):
            await super().write_stage_progress(events=events, summaries=summaries)
            self.wrote_batch.set()
            return StageProgressWriteResult()

    repo = RecordingRepo()
    writer = StageEventWriter(
        repo,
        queue_capacity=1,
        batch_size=1,
        flush_interval=10,
        max_active_tasks=1,
    )
    writer._put_latest_summary(_summary("pending-summary", 1))

    waiting_task = asyncio.create_task(writer.wait_for_summary_capacity())
    await asyncio.sleep(0)
    assert not waiting_task.done()

    writer._writer_task = asyncio.create_task(writer._run_writer())
    await asyncio.wait_for(repo.wrote_batch.wait(), timeout=0.1)
    await asyncio.wait_for(waiting_task, timeout=0.1)
    await writer.close()


@pytest.mark.asyncio
async def test_permanent_mixed_batch_queues_a_sanitized_loss_marker() -> None:
    class RejectInvalidSummaryRepo:
        def __init__(self) -> None:
            self.calls = []

        async def write_stage_progress(self, *, events, summaries):
            self.calls.append((list(events), list(summaries)))
            if any(
                summary.current_stage_id is not None and len(summary.current_stage_id) > 64 for summary in summaries
            ):
                raise _PostgresError("22001")
            return StageProgressWriteResult()

    repo = RejectInvalidSummaryRepo()
    writer = StageEventWriter(repo, retry_delay=0)
    task_id = "mixed-summary-data-error"
    event = _transition(task_id, 1)
    invalid_summary = _summary(task_id, 1).model_copy(update={"current_stage_id": "x" * 65})

    handled = await writer._write_batch([event], [invalid_summary])

    assert handled is True
    assert writer.dropped_events == 1
    assert writer.pending_summaries[task_id].known_loss is True
    assert writer.pending_summaries[task_id].current_stage_id is None

    await writer._write_batch([], [writer._summaries.pop(task_id)])

    assert len(repo.calls) == 2
    assert repo.calls[1][1][0].known_loss is True
    assert repo.calls[1][1][0].current_stage_id is None
    assert writer.pending_summaries == {}


@pytest.mark.asyncio
async def test_permanent_event_only_batch_without_snapshot_queues_loss_marker() -> None:
    class EventOnlyPermanentFailureRepo:
        def __init__(self) -> None:
            self.calls = []

        async def write_stage_progress(self, *, events, summaries):
            self.calls.append((list(events), list(summaries)))
            if len(self.calls) == 1:
                return StageProgressWriteResult(permanent_failed_task_ids=[events[0].task_id])
            return StageProgressWriteResult()

    repo = EventOnlyPermanentFailureRepo()
    writer = StageEventWriter(repo)
    event = _transition("expired-terminal", 7).model_copy(update={"attempt": 2})

    handled = await writer._write_batch([event], [])

    assert handled is True
    loss_marker = writer.pending_summaries[event.task_id]
    assert loss_marker.attempt == event.attempt
    assert loss_marker.latest_sequence == 0
    assert loss_marker.known_loss is True

    await writer._write_batch([], [writer._summaries.pop(event.task_id)])

    assert len(repo.calls) == 2
    assert repo.calls[1][1][0].known_loss is True
    assert writer.pending_summaries == {}


@pytest.mark.asyncio
async def test_transaction_error_is_retried_without_dropping_batch() -> None:
    class RecoveringRepo:
        def __init__(self) -> None:
            self.calls = 0

        async def write_stage_progress(self, *, events, summaries):
            self.calls += 1
            if self.calls == 1:
                raise _PostgresError("40001")
            return StageProgressWriteResult()

    repo = RecoveringRepo()
    writer = StageEventWriter(repo, retry_delay=0, retry_max_delay=0)

    handled = await writer._write_batch([_transition("retryable-error", 1)], [_summary("retryable-error", 1)])

    assert handled is True
    assert repo.calls == 2
    assert writer.write_failures == 0
    assert writer.write_retries == 1
    assert writer.dropped_events == 0
    assert "retryable-error" not in writer._known_incomplete


@pytest.mark.asyncio
async def test_failed_batch_is_retried_after_repository_recovers() -> None:
    class RecoveringRepo:
        def __init__(self) -> None:
            self.calls = []
            self.persisted_events = []
            self.persisted_summaries = []
            self.recovered = asyncio.Event()

        async def write_stage_progress(self, *, events, summaries):
            self.calls.append((list(events), list(summaries)))
            if len(self.calls) <= 2:
                raise RuntimeError("database temporarily unavailable")
            self.persisted_events.extend(events)
            self.persisted_summaries.extend(summaries)
            self.recovered.set()
            return StageProgressWriteResult(
                coverage=[
                    StageProgressCoverage(
                        task_id=summary.task_id,
                        attempt=summary.attempt,
                        persisted_through_sequence=summary.latest_sequence,
                    )
                    for summary in summaries
                ]
            )

    repo = RecoveringRepo()
    writer = StageEventWriter(repo, retry_delay=0, retry_max_delay=0, flush_interval=10)
    event = _transition("task-1", 1)
    writer.publish(event, _summary("task-1", 1), ())

    await asyncio.wait_for(repo.recovered.wait(), timeout=1.0)
    await writer.close()

    assert len(repo.calls) == 3
    assert [[event.sequence for event in events] for events, _ in repo.calls] == [[1], [1], [1]]
    assert repo.persisted_events == [event]
    assert repo.persisted_summaries[-1].known_loss is False
    assert writer.dropped_events == 0
    assert writer.write_retries == 2


@pytest.mark.asyncio
async def test_repeated_timeout_splits_batch_before_retrying_older_events() -> None:
    class SlowBatchRepo:
        def __init__(self) -> None:
            self.calls = []
            self.recovered = asyncio.Event()

        async def write_stage_progress(self, *, events, summaries):
            self.calls.append([event.task_id for event in events])
            if len(self.calls) <= 2:
                raise TimeoutError("batch exceeded write deadline")
            if len(self.calls) == 4:
                self.recovered.set()
            return StageProgressWriteResult()

    repo = SlowBatchRepo()
    writer = StageEventWriter(
        repo,
        batch_size=4,
        queue_capacity=8,
        retry_delay=0,
        retry_max_delay=0,
        flush_interval=10,
    )
    older_events = [_transition(f"older-{index}", 1) for index in range(4)]
    newer_event = _transition("newer", 1)
    writer._events.extend([*older_events, newer_event])
    writer._event_ready.set()
    writer._writer_task = asyncio.create_task(writer._run_writer())

    await asyncio.wait_for(repo.recovered.wait(), timeout=1.0)
    await writer.close()

    assert repo.calls == [
        [event.task_id for event in older_events],
        [event.task_id for event in older_events],
        [event.task_id for event in older_events[:2]],
        [event.task_id for event in [*older_events[2:], newer_event]],
    ]
    assert writer._batch_size == writer._max_batch_size == 4


@pytest.mark.asyncio
async def test_single_event_timeout_is_dropped_after_bounded_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    class StuckEventRepo:
        def __init__(self) -> None:
            self.calls = []
            self.newer_event_persisted = asyncio.Event()

        async def write_stage_progress(self, *, events, summaries):
            self.calls.append((list(events), list(summaries)))
            if any(event.task_id == "stuck-event" for event in events):
                await asyncio.Event().wait()
            if any(event.task_id == "newer-event" for event in events):
                self.newer_event_persisted.set()
            return StageProgressWriteResult()

    repo = StuckEventRepo()
    monkeypatch.setattr(stage_event_writer_module, "_MIN_STAGE_WRITE_TIMEOUT", 0.001)
    writer = StageEventWriter(
        repo,
        batch_size=1,
        queue_capacity=4,
        retry_delay=0,
        retry_max_delay=0,
        flush_interval=10,
    )
    stuck_event = _transition("stuck-event", 1)
    writer._events.extend([stuck_event, _transition("newer-event", 1)])
    writer._event_ready.set()
    writer._writer_task = asyncio.create_task(writer._run_writer())

    await asyncio.wait_for(repo.newer_event_persisted.wait(), timeout=1.0)
    await writer.close()

    stuck_writes = [events for events, _ in repo.calls if any(event.task_id == "stuck-event" for event in events)]
    assert len(stuck_writes) == 6
    assert writer.dropped_events == 1
    assert "stuck-event" in writer._known_incomplete
    assert any(
        summary.task_id == "stuck-event" and summary.known_loss
        for events, summaries in repo.calls
        if any(event.task_id == "newer-event" for event in events)
        for summary in summaries
    )


@pytest.mark.asyncio
async def test_writer_scales_write_deadline_with_batch_size(monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _Repo()
    writer = StageEventWriter(repo, batch_size=32, write_timeout=0.075)
    events = [_transition(f"task-{index}", 1) for index in range(32)]
    summaries = [_summary(f"task-{index}", 1) for index in range(32)]
    observed_timeouts = []
    original_wait_for = asyncio.wait_for

    async def observe_wait_for(awaitable, *, timeout):
        observed_timeouts.append(timeout)
        return await original_wait_for(awaitable, timeout=timeout)

    monkeypatch.setattr(stage_event_writer_module.asyncio, "wait_for", observe_wait_for)

    await writer._write_batch(events, summaries)

    assert observed_timeouts == [pytest.approx(2.4)]


@pytest.mark.asyncio
async def test_writer_gives_single_task_a_one_second_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    writer = StageEventWriter(_Repo(), write_timeout=0.075)
    observed_timeouts = []
    original_wait_for = asyncio.wait_for

    async def observe_wait_for(awaitable, *, timeout):
        observed_timeouts.append(timeout)
        return await original_wait_for(awaitable, timeout=timeout)

    monkeypatch.setattr(stage_event_writer_module.asyncio, "wait_for", observe_wait_for)
    await writer._write_batch([_transition("task-1", 1)], [_summary("task-1", 1)])

    assert observed_timeouts == [pytest.approx(1.0)]


@pytest.mark.asyncio
async def test_summary_only_write_failure_is_retained_for_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _Repo(error=RuntimeError("database unavailable"))
    writer = StageEventWriter(repo, retry_delay=0.001)
    drops = []
    monkeypatch.setattr(
        stage_event_writer_module,
        "record_stage_event_drop",
        lambda reason, count=1: drops.append((reason, count)),
    )

    await writer._write_batch([], [_summary("summary-only")])

    assert writer.pending_summaries["summary-only"].known_loss is False
    assert drops == []


@pytest.mark.asyncio
async def test_failed_batch_requeues_older_events_and_marks_overflow_loss() -> None:
    repo = _Repo(error=RuntimeError("database unavailable"))
    writer = StageEventWriter(repo, queue_capacity=2, retry_delay=0)
    writer._events.extend([_transition("retained-task", 1), _transition("newer-task", 1)])

    await writer._write_batch([_transition("older-task", 1)], [_summary("older-task", 1)])

    assert [event.task_id for event in writer._events] == ["older-task", "retained-task"]
    assert writer.dropped_events == 1
    assert "newer-task" in writer._known_incomplete
    assert writer.pending_summaries["newer-task"].known_loss is True
    assert writer.pending_summaries["older-task"].known_loss is False
    assert writer.pending_summaries["newer-task"].latest_sequence == 0
    assert writer.pending_summaries["newer-task"].snapshot_revision == 0

    repo.error = None
    await writer._write_batch([], [writer._summaries.pop("newer-task")])

    assert repo.calls[-1][1][0].task_id == "newer-task"
    assert repo.calls[-1][1][0].known_loss is True


@pytest.mark.asyncio
async def test_failed_terminal_summary_is_retried_after_recovery() -> None:
    task_id = "terminal-retry"

    class RecoveringRepo:
        def __init__(self) -> None:
            self.remaining_failures = 2
            self.persisted_summaries = []

        async def write_stage_progress(self, *, events, summaries):
            if self.remaining_failures:
                self.remaining_failures -= 1
                raise RuntimeError("database unavailable")
            self.persisted_summaries.extend(summaries)
            return StageProgressWriteResult(
                coverage=[
                    StageProgressCoverage(
                        task_id=summary.task_id,
                        attempt=summary.attempt,
                        persisted_through_sequence=summary.expected_final_sequence or 0,
                    )
                    for summary in summaries
                ]
            )

    repo = RecoveringRepo()
    writer = StageEventWriter(repo, retry_delay=0, retry_max_delay=0)
    key = (task_id, 1)
    summary = _summary(task_id, 2).model_copy(update={"expected_final_sequence": 2})
    writer._terminal[task_id] = (
        writer._monotonic() + writer._terminal_ttl,
        StageProgressWorkerSnapshot(summary=summary),
    )
    writer._pending_ack[key] = None

    await writer._write_batch([], [summary])

    retry_summary = writer.pending_summaries[task_id]
    assert retry_summary.known_loss is False
    await writer._write_batch([], [writer._summaries.pop(task_id)])

    assert repo.persisted_summaries[-1].known_loss is False
    assert key not in writer._pending_ack


@pytest.mark.asyncio
async def test_conflicted_persisted_history_counts_as_incomplete_after_coverage_ack(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    task_id = "conflicted-task"

    class ConflictedRepo:
        async def write_stage_progress(self, *, events, summaries):
            return StageProgressWriteResult(
                coverage=[StageProgressCoverage(task_id=task_id, attempt=1, persisted_through_sequence=1)],
                conflicted_task_ids=[task_id],
            )

    writer = StageEventWriter(ConflictedRepo())
    key = (task_id, 1)
    writer._pending_ack[key] = None
    observed_metrics = []
    monkeypatch.setattr(
        stage_event_writer_module,
        "set_stage_history_counts",
        lambda **counts: observed_metrics.append(counts),
    )

    await writer._write_batch([_transition(task_id, 1)], [_summary(task_id, 1)])
    writer._refresh_metrics()

    assert key not in writer._pending_ack
    assert task_id in writer._known_incomplete
    assert observed_metrics[-1] == {"pending": 0, "incomplete": 1}


@pytest.mark.asyncio
async def test_writer_marks_batch_lost_when_cancelled_during_retry_delay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _Repo(error=RuntimeError("database unavailable"))
    writer = StageEventWriter(repo, retry_delay=1.0)
    tracker = StageTracker("task-1")
    tracker.start_stage("parse", 0)
    writer._trackers[tracker.task_id] = tracker
    retry_started = asyncio.Event()
    drops = []

    async def wait_for_retry(_delay):
        retry_started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(stage_event_writer_module.asyncio, "sleep", wait_for_retry)
    monkeypatch.setattr(
        stage_event_writer_module,
        "record_stage_event_drop",
        lambda reason, count=1: drops.append((reason, count)),
    )
    task = asyncio.create_task(writer._write_batch([_transition("task-1", 1)], [_summary("task-1", 1)]))
    await asyncio.wait_for(retry_started.wait(), timeout=1.0)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert writer.dropped_events == 1
    assert writer.write_retries == 1
    assert writer.write_failures == 0
    assert tracker.summary().known_loss is True
    assert "task-1" in writer._known_incomplete
    assert drops == [("shutdown", 1)]


@pytest.mark.asyncio
async def test_shutdown_persists_loss_marker_for_cancelled_event_only_batch() -> None:
    class CancelledWriteRepo:
        def __init__(self) -> None:
            self.started = asyncio.Event()
            self.calls = []

        async def write_stage_progress(self, *, events, summaries):
            self.calls.append((list(events), list(summaries)))
            if events:
                self.started.set()
                await asyncio.Event().wait()
            return StageProgressWriteResult()

    repo = CancelledWriteRepo()
    writer = StageEventWriter(repo, flush_interval=10, shutdown_timeout=0.01)
    event = _transition("cancelled-event-only", 1).model_copy(update={"attempt": 2})
    writer._events.append(event)
    writer._event_ready.set()
    writer._writer_task = asyncio.create_task(writer._run_writer())

    await asyncio.wait_for(repo.started.wait(), timeout=0.1)
    started = asyncio.get_running_loop().time()
    await writer.close()

    assert asyncio.get_running_loop().time() - started < 0.1
    assert len(repo.calls) == 2
    assert repo.calls[1][0] == []
    (loss_marker,) = repo.calls[1][1]
    assert loss_marker.task_id == event.task_id
    assert loss_marker.attempt == event.attempt
    assert loss_marker.known_loss is True
    assert loss_marker.latest_sequence == 0
    assert loss_marker.snapshot_revision == 0
    assert loss_marker.current_stage_id is None
    assert writer.pending_summaries == {}


@pytest.mark.asyncio
async def test_shutdown_retries_cancelled_loss_marker_before_returning() -> None:
    class CancelledMarkerRepo:
        def __init__(self) -> None:
            self.started = asyncio.Event()
            self.calls = []

        async def write_stage_progress(self, *, events, summaries):
            self.calls.append((list(events), list(summaries)))
            if len(self.calls) == 1:
                self.started.set()
                await asyncio.Event().wait()
            return StageProgressWriteResult()

    repo = CancelledMarkerRepo()
    writer = StageEventWriter(repo, flush_interval=10, shutdown_timeout=0.01)
    marker = _summary("cancelled-loss-marker", 1).model_copy(update={"known_loss": True})
    writer._put_latest_summary(marker)
    writer._writer_task = asyncio.create_task(writer._run_writer())

    await asyncio.wait_for(repo.started.wait(), timeout=0.1)
    await writer.close()

    assert len(repo.calls) == 2
    assert repo.calls[1][0] == []
    (persisted_marker,) = repo.calls[1][1]
    assert persisted_marker.task_id == marker.task_id
    assert persisted_marker.known_loss is True
    assert writer.pending_summaries == {}


@pytest.mark.asyncio
async def test_elapsed_sampler_updates_live_snapshot_without_durable_event() -> None:
    repo = _Repo()
    samples = []
    writer = StageEventWriter(repo, live_sink=lambda snapshot: _append(samples, snapshot), flush_interval=10)
    now = [100.0]
    tracker = StageTracker("task-1", deliver=writer.publish, monotonic=lambda: now[0])
    writer.register_tracker(tracker)
    tracker.start_stage("embed", 5)
    now[0] = 101.25

    await writer.sample_active_once()
    await writer.close()

    measured = [sample for sample in samples if sample.elapsed_ms == 1250]
    assert measured
    assert measured[0].active_invocation_id == tracker.summary().current_invocation_id
    assert sum(len(events) for events, _ in repo.calls) == 1


@pytest.mark.asyncio
async def test_an_earlier_attempt_finishing_keeps_the_later_attempts_tracker() -> None:
    """Two attempts of a task share its id: a queue job reclaimed while its earlier attempt unwinds. The earlier one
    finishing must not unregister the later one, which keeps being sampled."""
    repo = _Repo()
    samples = []
    writer = StageEventWriter(repo, live_sink=lambda snapshot: _append(samples, snapshot), flush_interval=10)
    now = [100.0]
    earlier = StageTracker("task-1", attempt=1, deliver=writer.publish, monotonic=lambda: now[0])
    writer.register_tracker(earlier)
    earlier.start_stage("embed", 5)
    later = StageTracker("task-1", attempt=2, deliver=writer.publish, monotonic=lambda: now[0])
    writer.register_tracker(later)
    later.start_stage("parse", 0)

    writer.finish_task(earlier)
    samples.clear()
    now[0] = 101.5
    await writer.sample_active_once()
    await writer.close()

    assert [sample.summary.attempt for sample in samples if sample.elapsed_ms == 1500] == [2]


@pytest.mark.asyncio
async def test_shutdown_drain_is_bounded_when_repository_write_never_returns() -> None:
    class StuckRepo:
        def __init__(self) -> None:
            self.started = asyncio.Event()

        async def write_stage_progress(self, *, events, summaries):
            self.started.set()
            await asyncio.Event().wait()

    repo = StuckRepo()
    writer = StageEventWriter(
        repo,
        flush_interval=10,
        write_timeout=1.0,
        shutdown_timeout=0.01,
    )
    writer.publish(_transition("task-1", 1), _summary("task-1", 1), ())
    await asyncio.wait_for(repo.started.wait(), timeout=0.1)
    started = asyncio.get_running_loop().time()

    await writer.close()

    assert asyncio.get_running_loop().time() - started < 0.1
    assert writer.dropped_events == 1


async def _append(target, value):
    target.append(value)


@pytest.mark.parametrize("failure", ["permanent", "overflow", "shutdown"])
def test_failed_event_marks_only_its_own_attempt(failure: str) -> None:
    writer = StageEventWriter(_Repo(), queue_capacity=1)
    earlier = StageTracker("shared", attempt=1, deliver=writer.publish)
    later = StageTracker("shared", attempt=2, deliver=writer.publish)
    writer.register_tracker(earlier)
    writer.register_tracker(later)
    writer.finish_task(earlier)
    event = _transition("shared", 1)

    if failure == "permanent":
        writer._drop_permanently_failed_tasks({"shared"}, [event], [])
    elif failure == "overflow":
        writer._events.append(event)
        writer._requeue_failed_batch([_transition("other", 1)], [])
    else:
        writer._record_cancelled_batch_loss([event], [])

    marker = writer.pending_summaries["shared"]
    assert marker.attempt == 1
    assert marker.known_loss
    assert not later.snapshot().summary.known_loss
    writer._put_latest_summary(later.snapshot().summary)
    assert not writer.pending_summaries["shared"].known_loss


def test_failed_event_leaves_a_pending_successor_summary_clean() -> None:
    writer = StageEventWriter(_Repo())
    successor = _summary("shared").model_copy(update={"attempt": 2})
    writer._put_latest_summary(successor)
    writer._drop_permanently_failed_tasks({"shared"}, [_transition("shared", 1)], [])
    assert writer.pending_summaries["shared"] == successor


def test_finish_task_keeps_a_newer_attempts_terminal_tail() -> None:
    """The later attempt finishing first leaves its tail; the earlier attempt
    finishing last must not replace it, or a loss found afterwards has no tail
    to build its marker from."""
    writer = StageEventWriter(_Repo())
    earlier = StageTracker("shared", attempt=1, deliver=lambda *_: True)
    later = StageTracker("shared", attempt=2, deliver=lambda *_: True)
    writer.register_tracker(earlier)
    writer.register_tracker(later)
    later.start_stage("parse", 0)
    writer.finish_task(later)
    earlier.start_stage("parse", 0)

    writer.finish_task(earlier)

    tail = writer._terminal["shared"][1]
    assert ("shared", 1) not in writer._pending_ack
    assert ("shared", 2) in writer._pending_ack
    assert not tail.summary.known_loss
    assert tail.summary.attempt == 2
    assert writer._snapshot_for_attempt("shared", 2) == tail
    assert writer._snapshot_for_attempt("shared", 1) is None

    writer._mark_snapshot_loss("shared", 2)
    assert writer._terminal["shared"][1].summary.known_loss


def test_finish_task_replaces_an_older_attempts_terminal_tail() -> None:
    """The normal finish order: the later attempt finishing last wins the tail."""
    writer = StageEventWriter(_Repo())
    earlier = StageTracker("shared", attempt=1, deliver=writer.publish)
    later = StageTracker("shared", attempt=2, deliver=writer.publish)
    writer.register_tracker(earlier)
    writer.register_tracker(later)
    earlier.start_stage("parse", 0)
    earlier.finish_stage()
    writer.finish_task(earlier)
    later.start_stage("parse", 0)
    later.finish_stage()

    writer.finish_task(later)

    assert writer._terminal["shared"][1].summary.attempt == 2
    # The replaced earlier tail's final write was never acknowledged.
    assert writer.unacknowledged_terminal_evictions == 1


def test_finish_task_records_eviction_for_the_displaced_tail() -> None:
    """A finishing attempt whose tail is dropped (a newer attempt already left
    its own) still counts in unacknowledged_terminal_evictions when its final
    write was never acknowledged."""
    writer = StageEventWriter(_Repo())
    earlier = StageTracker("shared", attempt=1, deliver=writer.publish)
    later = StageTracker("shared", attempt=2, deliver=writer.publish)
    writer.register_tracker(earlier)
    writer.register_tracker(later)
    earlier.start_stage("parse", 0)
    earlier.finish_stage()
    writer.finish_task(earlier)
    later.start_stage("parse", 0)
    later.finish_stage()
    writer.finish_task(later)

    assert writer.unacknowledged_terminal_evictions == 1
    assert writer._terminal["shared"][1].summary.attempt == 2
