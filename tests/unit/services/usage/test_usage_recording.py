"""A process records usage in memory and a loop writes it to the ledger.

The loop must lose nothing the ledger did not take, count nothing twice, and
never get in the way of the calls it measures.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Sequence

import pytest
from core.ports.usage_repo import UsageRepository
from core.usage import (
    Quantity,
    UsageContext,
    UsageDelta,
    bind_usage_context,
    install_usage_sink,
    record_pages,
)
from services.usage.recording import UsageRecording

CONTEXT = UsageContext(user_id=3, operation="question", partition="p", end_user="instance:alice.twake.app")


class FakeRepo(UsageRepository):
    def __init__(self) -> None:
        self.added: list[list[UsageDelta]] = []
        self.purged: list[int] = []
        self.fail_adds = 0
        self.fail_on_call: int | None = None
        self.hang = False
        self.calls = 0
        self.purge_error: Exception | None = None

    async def add(self, deltas: Sequence[UsageDelta]) -> None:
        self.calls += 1
        if self.hang:
            await asyncio.sleep(3600)
        if self.fail_adds > 0:
            self.fail_adds -= 1
            raise ConnectionError("database unreachable")
        if self.fail_on_call == self.calls:
            raise ConnectionError("database unreachable")
        self.added.append(list(deltas))

    async def list_closed(self, *, user_id, after, since, limit):  # pragma: no cover - not used here
        raise NotImplementedError

    async def purge(self, *, retention_days: int) -> int:
        self.purged.append(retention_days)
        if self.purge_error is not None:
            raise self.purge_error
        return 0

    def total(self, field: str = "input_tokens") -> int:
        return sum(getattr(delta.totals, field) for batch in self.added for delta in batch)


@pytest.fixture(autouse=True)
def _no_sink_left_behind():
    yield
    install_usage_sink(None)


def tokens(model: str = "m", input_tokens: int = 10) -> Quantity:
    return Quantity(model=model, input_tokens=input_tokens, output_tokens=1)


def recording(repo: FakeRepo, **kwargs) -> UsageRecording:
    kwargs.setdefault("interval_seconds", 3600.0)
    return UsageRecording(repo, **kwargs)


async def until(condition, *, seconds: float = 20.0) -> None:
    """Wait for *condition* as long as a machine under load may need: it returns the moment it holds."""
    deadline = time.monotonic() + seconds
    while not condition() and time.monotonic() < deadline:
        await asyncio.sleep(0.01)


async def test_what_is_recorded_reaches_the_ledger_on_the_next_flush():
    repo = FakeRepo()
    usage = recording(repo)
    usage.sink.add(CONTEXT, tokens(input_tokens=10))
    usage.sink.add(CONTEXT, tokens(input_tokens=5))

    await usage.flush()

    assert repo.total() == 15
    assert len(repo.added) == 1
    assert len(usage.sink) == 0


async def test_a_flush_with_nothing_pending_does_not_touch_the_ledger():
    repo = FakeRepo()

    await recording(repo).flush()

    assert repo.calls == 0


async def test_a_failed_flush_keeps_what_it_could_not_write_and_adds_the_next_to_it():
    repo = FakeRepo()
    usage = recording(repo)
    usage.sink.add(CONTEXT, tokens(input_tokens=10))
    repo.fail_adds = 1

    await usage.flush()
    assert repo.added == []

    usage.sink.add(CONTEXT, tokens(input_tokens=5))
    await usage.flush()

    assert repo.total() == 15
    assert len(repo.added) == 1


async def test_a_batch_that_was_written_is_not_written_again_when_a_later_one_fails():
    repo = FakeRepo()
    usage = recording(repo, batch_size=2)
    for index in range(5):
        usage.sink.add(CONTEXT, tokens(model=f"m{index}", input_tokens=1))
    repo.fail_on_call = 2

    await usage.flush()
    assert repo.total() == 2

    await usage.flush()

    assert repo.total() == 5
    assert sorted(delta.key.model for batch in repo.added for delta in batch) == ["m0", "m1", "m2", "m3", "m4"]


async def test_a_flush_cancelled_while_writing_keeps_what_it_was_writing():
    repo = FakeRepo()
    repo.hang = True
    usage = recording(repo)
    usage.sink.add(CONTEXT, tokens(input_tokens=10))

    task = asyncio.create_task(usage.flush())
    while repo.calls == 0:
        await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    repo.hang = False
    await usage.flush()
    assert repo.total() == 10


async def test_starting_installs_the_sink_the_clients_record_into():
    repo = FakeRepo()
    usage = recording(repo)
    usage.start()
    try:
        with bind_usage_context(CONTEXT):
            record_pages("marker", 12)
    finally:
        await usage.stop()

    (batch,) = repo.added
    (delta,) = batch
    assert delta.key.model == "marker"
    assert delta.key.unit == "page"
    assert delta.totals.units == 12


async def test_stopping_writes_what_is_pending_and_stops_recording():
    repo = FakeRepo()
    usage = recording(repo)
    usage.start()
    usage.sink.add(CONTEXT, tokens(input_tokens=7))

    await usage.stop()

    assert repo.total() == 7
    with bind_usage_context(CONTEXT):
        record_pages("marker", 3)
    assert len(usage.sink) == 0


async def test_stopping_does_not_wait_for_a_ledger_that_does_not_answer():
    repo = FakeRepo()
    repo.hang = True
    usage = recording(repo, stop_timeout_seconds=0.05)
    usage.start()
    usage.sink.add(CONTEXT, tokens())

    await asyncio.wait_for(usage.stop(), timeout=2)


async def test_the_loop_flushes_by_itself():
    repo = FakeRepo()
    usage = recording(repo, interval_seconds=0.01)
    usage.start()
    try:
        usage.sink.add(CONTEXT, tokens(input_tokens=4))
        await until(lambda: repo.added)
    finally:
        await usage.stop()

    assert repo.total() == 4


async def test_the_loop_survives_a_ledger_that_is_down_and_catches_up():
    repo = FakeRepo()
    repo.fail_adds = 3
    usage = recording(repo, interval_seconds=0.01)
    usage.start()
    try:
        usage.sink.add(CONTEXT, tokens(input_tokens=4))
        await until(lambda: repo.added)
    finally:
        await usage.stop()

    assert repo.total() == 4
    assert repo.calls >= 4


async def test_old_rows_are_purged_at_start_and_then_once_in_a_while():
    repo = FakeRepo()
    usage = recording(repo, interval_seconds=0.01, retention_days=30, purge_interval_seconds=0.05)
    usage.start()
    try:
        await until(lambda: len(repo.purged) >= 2)
    finally:
        await usage.stop()

    assert repo.purged[:2] == [30, 30]


async def test_a_process_that_does_not_purge_never_does():
    repo = FakeRepo()
    usage = recording(repo, interval_seconds=0.01)
    usage.start()
    await asyncio.sleep(0.05)
    await usage.stop()

    assert repo.purged == []


async def test_a_purge_that_fails_does_not_stop_the_flushes():
    repo = FakeRepo()
    repo.purge_error = ConnectionError("database unreachable")
    usage = recording(repo, interval_seconds=0.01, retention_days=30, purge_interval_seconds=0.01)
    usage.start()
    try:
        usage.sink.add(CONTEXT, tokens(input_tokens=2))
        await until(lambda: repo.added)
    finally:
        await usage.stop()

    assert repo.total() == 2


async def test_starting_twice_runs_one_loop():
    repo = FakeRepo()
    usage = recording(repo, interval_seconds=0.01)
    usage.start()
    usage.start()
    usage.sink.add(CONTEXT, tokens(input_tokens=4))
    await asyncio.sleep(0.1)
    await usage.stop()

    assert repo.total() == 4
