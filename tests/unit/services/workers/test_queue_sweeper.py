"""``QueueSweeper``: its rounds and the poison callbacks it sends (IDX_03B_SPEC section 3)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest
from core.ports.job_repo import QueueCallback, QueueSweepResult, RayCallbackClaim
from core.utils.failure_kind import failure_for_code
from services.workers.queue_sweeper import QueueSweeper, send_queue_callback

pytestmark = pytest.mark.asyncio


class _Repository:
    def __init__(self, results: list[QueueSweepResult | Exception]) -> None:
        self.results = results
        self.cleared: list[str] = []
        self.abandoned_calls: list[tuple] = []
        self.rounds = 0

    async def sweep_queue(self, *, batch_size: int = 100, retention_days: int = 30) -> QueueSweepResult:
        self.rounds += 1
        result = self.results.pop(0) if self.results else QueueSweepResult(lock_acquired=True)
        if isinstance(result, Exception):
            raise result
        return result

    async def fail_abandoned_ray_jobs(self, *, error: str, before, limit: int = 100) -> int:
        self.abandoned_calls.append((error, before, limit))
        return 2

    async def get_queue_callback(self, job_id: str) -> QueueCallback | None:
        if job_id in self.cleared:
            return None
        return QueueCallback(
            job_id=job_id,
            callback_url="https://client.example/cb",
            partition="p",
            file_id=f"file-{job_id}",
            status="error",
            metadata={"doc_rev": "1"},
            callback_token="secret",
            failure=failure_for_code("poison"),
        )

    async def clear_queue_callback_token(self, job_id: str) -> bool:
        self.cleared.append(job_id)
        return True

    async def claim_ray_failure_callbacks(self, *, limit: int = 32) -> RayCallbackClaim:
        return RayCallbackClaim(claimed=0, callbacks=[])


async def test_a_round_schedules_its_callbacks_without_waiting_for_them():
    release = asyncio.Event()
    calls: list[tuple] = []

    async def slow_sender(url, partition, file_id, status, **kwargs):
        calls.append((url, file_id, status, kwargs["failure"].error_code, kwargs["failure"].retryable))
        await release.wait()

    repository = _Repository([QueueSweepResult(lock_acquired=True, poisoned=("a", "b"))])
    sweeper = QueueSweeper(repository, callback_sender=slow_sender)

    await asyncio.wait_for(sweeper.run_once(), timeout=1)
    await asyncio.sleep(0)
    assert sorted(calls) == [
        ("https://client.example/cb", "file-a", "error", "poison", False),
        ("https://client.example/cb", "file-b", "error", "poison", False),
    ]
    assert repository.cleared == []  # still in flight
    release.set()
    await sweeper.drain()
    assert sorted(repository.cleared) == ["a", "b"]


async def test_the_token_is_cleared_even_when_the_send_fails():
    async def failing_sender(*args, **kwargs):
        raise RuntimeError("never raises in production; cleared anyway")

    repository = _Repository([])
    with pytest.raises(RuntimeError):
        await send_queue_callback(repository, "a", failing_sender)
    assert repository.cleared == ["a"]
    assert not await send_queue_callback(repository, "a", failing_sender)


async def test_a_failed_round_does_not_stop_the_loop(monkeypatch):
    repository = _Repository([ConnectionResetError("postgres went away")])
    sweeper = QueueSweeper(repository, interval_seconds=0.01, callback_sender=lambda *a, **k: None)

    task = asyncio.create_task(sweeper.run_forever())
    while repository.rounds < 3:
        await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_the_interval_must_be_positive():
    with pytest.raises(ValueError):
        QueueSweeper(_Repository([]), interval_seconds=0)


class _RemovalRepository(_Repository):
    def __init__(self, results: list[QueueSweepResult | Exception]) -> None:
        super().__init__(results)
        self.removal_reads = 0

    async def pending_vector_removals(self, *, limit: int = 100) -> list[tuple[str, str, str]]:
        self.removal_reads += 1
        return []


class _VectorStore:
    async def collection_exists(self, name: str) -> bool:
        return True

    async def delete_by_filter(self, filters: dict) -> int:
        return 0


async def test_only_the_process_that_won_the_round_removes_chunks():
    """A process that found the round's lock taken leaves the removals to the one that won it."""
    repository = _RemovalRepository([QueueSweepResult(lock_acquired=False), QueueSweepResult(lock_acquired=True)])
    sweeper = QueueSweeper(repository, vector_store=_VectorStore())

    await sweeper.run_once()
    await sweeper.drain()
    assert repository.removal_reads == 0

    await sweeper.run_once()
    await sweeper.drain()
    assert repository.removal_reads == 1


async def test_a_queue_backend_sweeper_fails_the_ray_tasks_a_switch_left_behind():
    repository = _Repository([])
    sweeper = QueueSweeper(repository, abandoned_ray_grace_seconds=300)

    await sweeper.run_once()

    ((error, before, _limit),) = repository.abandoned_calls
    assert "switched from Ray to the queue" in error
    assert 295 < (datetime.now(UTC) - before).total_seconds() < 310


class _FailingAbandonedStep(_Repository):
    async def fail_abandoned_ray_jobs(self, *, error: str, before, limit: int = 100) -> int:
        raise ConnectionError("postgres went away")


async def test_a_failing_ray_cleanup_does_not_cost_the_rounds_poisoned_jobs_their_callback():
    """The round has committed: those jobs are FAILED and no later round returns them."""
    sent: list[str] = []

    async def sender(url, partition, file_id, status, **kwargs):
        sent.append(file_id)

    repository = _FailingAbandonedStep([QueueSweepResult(lock_acquired=True, poisoned=("a", "b"))])
    sweeper = QueueSweeper(repository, callback_sender=sender, abandoned_ray_grace_seconds=300)

    result = await sweeper.run_once()  # the cleanup's error is logged, not raised
    await sweeper.drain()

    assert result.poisoned == ("a", "b")
    assert sorted(sent) == ["file-a", "file-b"]
    assert sorted(repository.cleared) == ["a", "b"]


async def test_the_ray_cleanup_runs_after_the_rounds_callbacks_are_scheduled():
    scheduled_when_cleanup_ran: list[int] = []

    class _Ordered(_Repository):
        async def fail_abandoned_ray_jobs(self, *, error: str, before, limit: int = 100) -> int:
            scheduled_when_cleanup_ran.append(len(sweeper._sends))
            return 0

    async def sender(url, partition, file_id, status, **kwargs):
        return None

    sweeper = QueueSweeper(
        _Ordered([QueueSweepResult(lock_acquired=True, poisoned=("a", "b"))]),
        callback_sender=sender,
        abandoned_ray_grace_seconds=300,
    )

    await sweeper.run_once()
    await sweeper.drain()

    assert scheduled_when_cleanup_ran == [2]


async def test_the_ray_tasks_it_fails_are_counted_as_failed_documents(monkeypatch):
    import services.workers.queue_sweeper as module

    class _TwoAbandoned(_Repository):
        async def fail_abandoned_ray_jobs(self, *, error: str, before, limit: int = 100) -> int:
            return 2

    seen: list[str] = []
    monkeypatch.setattr(module, "record_document_terminal", seen.append)

    await QueueSweeper(_TwoAbandoned([]), abandoned_ray_grace_seconds=300).run_once()

    assert seen == ["FAILED", "FAILED"]


async def test_a_ray_backend_sweeper_leaves_the_ray_tasks_to_the_ray_tracker():
    class _Watched(_Repository):
        claims = 0

        async def claim_ray_failure_callbacks(self, *, limit: int = 32) -> RayCallbackClaim:
            self.claims += 1
            return RayCallbackClaim(claimed=0, callbacks=[])

    repository = _Watched([])

    sweeper = QueueSweeper(repository)
    await sweeper.run_once()
    await sweeper.drain()

    assert repository.abandoned_calls == []
    assert repository.claims == 0  # their callbacks too


class _AbandonedWithCallbacks(_Repository):
    """Two Ray tasks failed by the switch owe a callback; each is claimed once."""

    def __init__(self, results: list[QueueSweepResult | Exception]) -> None:
        super().__init__(results)
        self.events: list[str] = []
        self.due = [
            QueueCallback(
                job_id=job_id,
                callback_url="https://client.example/cb",
                partition="p",
                file_id=f"file-{job_id}",
                status="error",
                metadata={"doc_rev": "1"},
                callback_token="secret",
                failure=failure_for_code("dependency_unavailable"),
            )
            for job_id in ("ray-1", "ray-2")
        ]

    async def fail_abandoned_ray_jobs(self, *, error: str, before, limit: int = 100) -> int:
        self.events.append("fail")
        return await super().fail_abandoned_ray_jobs(error=error, before=before, limit=limit)

    async def claim_ray_failure_callbacks(self, *, limit: int = 32) -> RayCallbackClaim:
        self.events.append("claim")
        batch, self.due = self.due[:limit], self.due[limit:]
        return RayCallbackClaim(claimed=len(batch), callbacks=batch)


async def test_a_queue_backend_sweeper_sends_the_callbacks_the_ray_tasks_it_failed_owe():
    """#1535: the switch left no worker to send them."""
    sent: list[tuple] = []

    async def sender(url, partition, file_id, status, **kwargs):
        sent.append(
            (file_id, status, kwargs["callback_token"], kwargs["failure"].error_code, kwargs["failure"].retryable)
        )

    repository = _AbandonedWithCallbacks([])
    sweeper = QueueSweeper(repository, callback_sender=sender, abandoned_ray_grace_seconds=300)

    await sweeper.run_once()
    await sweeper._ray_callbacks

    assert repository.events[:2] == ["fail", "claim"]
    assert sorted(sent) == [
        ("file-ray-1", "error", "secret", "dependency_unavailable", True),
        ("file-ray-2", "error", "secret", "dependency_unavailable", True),
    ]

    await sweeper.run_once()
    await sweeper._ray_callbacks
    await sweeper.drain()
    assert repository.events.count("claim") == 2  # the next round claimed again, and found nothing
    assert len(sent) == 2  # claimed once each


async def test_a_round_does_not_wait_for_the_ray_tasks_callbacks():
    release = asyncio.Event()
    sending = asyncio.Event()

    async def slow_sender(url, partition, file_id, status, **kwargs):
        sending.set()
        await release.wait()

    repository = _AbandonedWithCallbacks([])
    sweeper = QueueSweeper(repository, callback_sender=slow_sender, abandoned_ray_grace_seconds=300)

    await asyncio.wait_for(sweeper.run_once(), timeout=1)
    await asyncio.wait_for(sending.wait(), timeout=1)
    # The next round finds the first sender still running and leaves it be.
    await asyncio.wait_for(sweeper.run_once(), timeout=1)
    release.set()
    await sweeper.drain()

    assert repository.events.count("claim") == 1


async def test_with_no_collection_yet_a_pending_removal_completes_without_a_delete():
    """Otherwise it would fail every round, forever, on a deployment that never stored a chunk."""

    class _Pending(_RemovalRepository):
        def __init__(self) -> None:
            super().__init__([QueueSweepResult(lock_acquired=True)])
            self.completed: list[str] = []

        async def pending_vector_removals(self, *, limit: int = 100) -> list[tuple[str, str, str]]:
            return [("job-1", "p", "f1")]

        async def complete_vector_removal(self, job_id: str) -> int:
            self.completed.append(job_id)
            return 1

    class _NoCollection:
        async def collection_exists(self, name: str) -> bool:
            return False

        async def delete_by_filter(self, filters: dict) -> int:
            raise AssertionError("no delete against a missing collection")

    repository = _Pending()
    sweeper = QueueSweeper(repository, vector_store=_NoCollection())

    assert await sweeper.remove_pending_vectors() == 1
    assert repository.completed == ["job-1"]


async def test_a_round_counts_the_jobs_it_ended(monkeypatch):
    """#1601: no worker reports a poisoned or swept-cancelled job, so the round counts them."""
    import services.workers.queue_sweeper as module

    seen: list[str] = []
    monkeypatch.setattr(module, "record_document_terminal", seen.append)
    repository = _Repository(
        [QueueSweepResult(lock_acquired=True, poisoned=("a", "b"), cancelled=1, reclaimed=3, committed=1)]
    )
    sweeper = QueueSweeper(repository, callback_sender=lambda *a, **k: asyncio.sleep(0))

    await sweeper.run_once()
    await sweeper.drain()

    assert sorted(seen) == ["CANCELLED", "FAILED", "FAILED"]


async def test_the_loop_starts_the_ingest_counters_at_zero(monkeypatch):
    import services.workers.queue_sweeper as module

    started: list[bool] = []
    monkeypatch.setattr(module, "initialize_ingest_counters", lambda: started.append(True))
    repository = _Repository([])
    sweeper = QueueSweeper(repository, interval_seconds=0.01, callback_sender=lambda *a, **k: None)

    task = asyncio.create_task(sweeper.run_forever())
    while repository.rounds < 2:
        await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert started == [True]


async def test_drain_finishes_the_ray_callbacks_in_flight_and_claims_no_more():
    """At shutdown: the claimed batch is sent, the rest stays due for the next process."""
    release = asyncio.Event()
    sending = asyncio.Event()
    sent: list[str] = []

    async def slow_sender(url, partition, file_id, status, **kwargs):
        sending.set()
        await release.wait()
        sent.append(file_id)

    repository = _AbandonedWithCallbacks([])
    # Full batches: without the stop, the sender would claim the next one.
    repository.due = repository.due * 50
    sweeper = QueueSweeper(repository, callback_sender=slow_sender, abandoned_ray_grace_seconds=300)

    await sweeper.run_once()
    await asyncio.wait_for(sending.wait(), timeout=1)
    drained = asyncio.create_task(sweeper.drain())
    await asyncio.sleep(0)
    release.set()
    await asyncio.wait_for(drained, timeout=1)

    assert repository.events.count("claim") == 1
    assert len(sent) == 32
    assert len(repository.due) == 100 - 32

    await sweeper.run_once()  # a drained sweeper starts no new sender
    await asyncio.sleep(0)
    assert repository.events.count("claim") == 1
