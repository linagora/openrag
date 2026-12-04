"""``FairSlotQueue``: the first-started file keeps a slot, the rest go to the fewest chunks left (#1534)."""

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
    """The production case (#1534): a large PDF's chunks hold both slots and queue up behind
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


async def test_among_files_holding_as_many_the_one_that_started_first_goes_first():
    queue = _queue()
    first, second = object(), object()
    earlier = asyncio.create_task(queue.get(first))
    await _settle()
    later = asyncio.create_task(queue.get(second))
    await _settle()

    queue.put_nowait("s1")
    await _settle()

    assert earlier.done() and earlier.result() == "s1"
    assert not later.done()
    queue.put_nowait("s2")
    await _settle()
    assert later.result() == "s2"


async def _hand_out(queue: FairSlotQueue[str], slot: str, waiters: dict[str, list[asyncio.Task[str]]]) -> str:
    """Free ``slot`` and return the name of the owner whose waiter got it."""
    queue.put_nowait(slot)
    await _settle()
    for name, tasks in waiters.items():
        for task in tasks:
            if task.done():
                tasks.remove(task)
                return name
    raise AssertionError(f"nobody got {slot}")


async def _cancel_all(waiters: dict[str, list[asyncio.Task[str]]]) -> None:
    tasks = [task for group in waiters.values() for task in group]
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


async def test_a_small_file_gets_the_first_slot_the_oldest_file_does_not_keep():
    """Two large PDFs on the default two slots, a small one waiting. The file
    that started first keeps one slot; the other goes to the fewest chunks
    left. Ranked by first arrival, the large files took every slot until one
    finished; ranked by turn, the small file waited for both."""
    queue = _queue("s1", "s2")
    owners = {name: object() for name in ("big1", "big2", "small")}
    assert await queue.get(owners["big1"]) == "s1"
    assert await queue.get(owners["big2"]) == "s2"
    waiters = {name: [asyncio.create_task(queue.get(owners[name])) for _ in range(5)] for name in ("big1", "big2")}
    await _settle()
    waiters["small"] = [asyncio.create_task(queue.get(owners["small"]))]
    await _settle()

    assert [await _hand_out(queue, slot, waiters) for slot in ("s1", "s2", "s1")] == ["big1", "small", "big1"]
    await _cancel_all(waiters)


async def test_a_batch_of_large_files_finishes_one_after_another():
    """The whole-file bound counts the wait for slots: files advanced together
    would reach it together. Three large PDFs on two slots: the first keeps
    one slot, the second keeps the other, and the third gets none until one
    of them is done."""
    queue = _queue("s1", "s2")
    owners = {name: object() for name in ("big1", "big2", "big3")}
    assert await queue.get(owners["big1"]) == "s1"
    assert await queue.get(owners["big2"]) == "s2"
    waiters = {name: [asyncio.create_task(queue.get(owners[name])) for _ in range(3)] for name in ("big1", "big2")}
    await _settle()
    waiters["big3"] = [asyncio.create_task(queue.get(owners["big3"])) for _ in range(4)]
    await _settle()

    served = [await _hand_out(queue, slot, waiters) for slot in ("s1", "s2") * 3]

    assert served == ["big1", "big2"] * 3
    assert not waiters["big1"] and not waiters["big2"]
    assert len(waiters["big3"]) == 4
    await _cancel_all(waiters)


async def test_a_large_file_keeps_one_slot_under_a_stream_of_small_files():
    """Two one-chunk files arrive for every two slots freed, enough to take
    both. Fewest chunks left alone would give them every slot and the large
    file none until they stop; the slot the first-started file keeps lets it
    move one chunk per round."""
    queue = _queue("s1", "s2")
    big = object()
    assert await queue.get(big) == "s1"
    assert await queue.get(big) == "s2"
    waiters = {"big": [asyncio.create_task(queue.get(big)) for _ in range(5)]}
    await _settle()

    rounds = []
    for i in range(4):
        for j in range(2):
            waiters[f"small{i}{j}"] = [asyncio.create_task(queue.get(object()))]
        await _settle()
        rounds.append(
            sorted(
                [
                    "big" if name == "big" else "small"
                    for name in [await _hand_out(queue, slot, waiters) for slot in ("s1", "s2")]
                ]
            )
        )

    assert rounds == [["big", "small"]] * 4
    await _cancel_all(waiters)


async def test_on_one_slot_a_large_file_keeps_its_turn_under_a_stream_of_small_files():
    """One slot cannot keep a slot for the first-started file and still let a
    small one by: files take turns there."""
    queue = _queue("s1")
    big = object()
    assert await queue.get(big) == "s1"
    waiters = {"big": [asyncio.create_task(queue.get(big)) for _ in range(5)]}
    await _settle()

    served = []
    for i in range(6):
        waiters[f"small{i}"] = [asyncio.create_task(queue.get(object()))]
        await _settle()
        served.append(await _hand_out(queue, "s1", waiters))

    # Turns go round in the order they were taken: small2 started waiting
    # before big's last grant, so it goes before big's next turn.
    assert served == ["big", "small0", "big", "small1", "small2", "big"]
    await _cancel_all(waiters)


async def test_a_discarded_slot_uncharges_its_owner_and_is_not_handed_out():
    # The pool drops a slot whose worker it could not recycle: its file must
    # not stay ranked as if it still held it.
    queue = _queue("s1", "s2", "s3")
    big, rival = object(), object()
    assert await queue.get(big) == "s1"
    assert await queue.get(big) == "s2"
    assert await queue.get(rival) == "s3"
    big_waiter = asyncio.create_task(queue.get(big))
    await _settle()
    rival_waiter = asyncio.create_task(queue.get(rival))
    await _settle()

    queue.discard("s1")
    await _settle()
    assert not big_waiter.done() and not rival_waiter.done()
    assert queue.qsize() == 0

    # Both now hold one slot, and big started waiting first. Still charged
    # for the discarded slot, big would hold two and lose to rival.
    queue.put_nowait("s4")
    await _settle()
    assert big_waiter.result() == "s4"
    assert not rival_waiter.done()
    queue.put_nowait("s5")
    await _settle()
    assert rival_waiter.result() == "s5"


async def test_a_slot_put_back_after_its_owner_finished_goes_to_a_current_waiter():
    # The recycle path returns a slot after the chunk's conversion is over.
    queue = _queue("s1")
    finished, current = object(), object()
    assert await queue.get(finished) == "s1"
    waiter = asyncio.create_task(queue.get(current))
    await _settle()

    await queue.put("s1")
    await _settle()

    assert waiter.result() == "s1"
    assert queue.qsize() == 0


async def test_get_nowait_does_not_jump_ahead_of_waiters():
    queue = _queue()
    waiter = asyncio.create_task(queue.get(object()))
    await _settle()

    with pytest.raises(asyncio.QueueEmpty):
        queue.get_nowait(object())

    queue.put_nowait("s1")
    await _settle()
    assert waiter.result() == "s1"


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
    assert owner not in queue._turn
    assert owner not in queue._waiters
