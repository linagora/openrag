"""``FairSlotQueue``: free slots go to the waiting file holding the fewest (#1534)."""

from __future__ import annotations

import asyncio

import pytest
from services.workers.parsers.fair_slots import FairSlotQueue


def _queue(*slots: str) -> FairSlotQueue[str]:
    queue: FairSlotQueue[str] = FairSlotQueue()
    for slot in slots:
        queue.put_nowait(slot)
    return queue


async def _settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


async def test_a_file_alone_gets_every_free_slot():
    queue = _queue("s1", "s2")
    big = object()

    assert {await queue.get(big), await queue.get(big)} == {"s1", "s2"}
    assert queue.qsize() == 0


async def test_a_freed_slot_goes_to_the_waiting_file_holding_the_fewest():
    """The 27/11 case: a large PDF's chunks hold both slots and queue up behind
    them; a one-page PDF arrives after. The next freed slot is the small file's,
    though the large file has been waiting longer."""
    queue = _queue("s1", "s2")
    big, small = object(), object()
    held = [await queue.get(big), await queue.get(big)]
    big_waiters = [asyncio.create_task(queue.get(big)) for _ in range(5)]
    await _settle()
    small_waiter = asyncio.create_task(queue.get(small))
    await _settle()

    queue.put_nowait(held[0])
    await _settle()

    assert small_waiter.done() and small_waiter.result() == held[0]
    assert not any(task.done() for task in big_waiters)
    for task in big_waiters:
        task.cancel()
    await asyncio.gather(*big_waiters, return_exceptions=True)


async def test_among_files_holding_as_many_the_one_waiting_longest_goes_first():
    queue = _queue()
    first, second = object(), object()
    later = asyncio.create_task(queue.get(second))
    await _settle()
    earlier = asyncio.create_task(queue.get(first))
    await _settle()

    queue.put_nowait("s1")
    await _settle()

    assert later.done() and later.result() == "s1"
    assert not earlier.done()
    queue.put_nowait("s2")
    await _settle()
    assert earlier.result() == "s2"


async def test_a_waiter_cancelled_before_its_turn_takes_no_slot():
    queue = _queue()
    owner, other = object(), object()
    cancelled = asyncio.create_task(queue.get(owner))
    waiting = asyncio.create_task(queue.get(other))
    await _settle()
    cancelled.cancel()
    await _settle()

    queue.put_nowait("s1")
    await _settle()

    assert waiting.result() == "s1"
    with pytest.raises(asyncio.CancelledError):
        await cancelled


async def test_a_slot_granted_to_a_waiter_cancelled_in_the_same_turn_is_handed_on():
    """The slot is set on the waiter's future, and the waiter is cancelled
    before it runs: the slot must not be lost with it."""
    queue = _queue()
    owner, other = object(), object()
    cancelled = asyncio.create_task(queue.get(owner))
    await _settle()
    queue.put_nowait("s1")
    cancelled.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled

    assert await asyncio.wait_for(queue.get(other), timeout=1) == "s1"


async def test_get_nowait_and_qsize_behave_like_asyncio_queue():
    queue = _queue("s1")

    assert queue.qsize() == 1
    assert queue.get_nowait() == "s1"
    assert queue.empty()
    with pytest.raises(asyncio.QueueEmpty):
        queue.get_nowait()


async def test_owners_are_forgotten_once_they_hold_and_wait_for_nothing():
    queue = _queue("s1")
    owner = object()

    queue.put_nowait(await queue.get(owner))

    assert owner not in queue._held
    assert owner not in queue._arrival
    assert owner not in queue._waiters
