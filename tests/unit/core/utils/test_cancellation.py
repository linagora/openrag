"""wait_out: waiting out work that can't be stopped while the caller is cancelled."""

import asyncio

import anyio
import pytest
from core.utils import cancellation
from core.utils.cancellation import wait_out


def _done_after(delay: float) -> asyncio.Future[str]:
    loop = asyncio.get_running_loop()
    job = loop.create_future()
    loop.call_later(delay, job.set_result, "done")
    return job


@pytest.fixture
def waits(monkeypatch) -> list[asyncio.Future]:
    """Each wait wait_out starts on its job, so each time its caller woke up."""
    started: list[asyncio.Future] = []
    shield = asyncio.shield

    def counting(job):
        started.append(job)
        return shield(job)

    monkeypatch.setattr(cancellation.asyncio, "shield", counting)
    return started


async def test_a_caller_cancelled_twice_waits_for_the_job_and_gets_the_first_cancel():
    job = _done_after(0.05)
    waiter = asyncio.ensure_future(wait_out(job))
    await asyncio.sleep(0)
    waiter.cancel("first")
    await asyncio.sleep(0)
    waiter.cancel("second")

    cancelled = await waiter

    assert job.done()
    assert cancelled is not None and cancelled.args == ("first",)


async def test_a_job_that_fails_ends_the_wait_and_leaves_its_error_to_the_caller():
    job = asyncio.get_running_loop().create_future()
    job.set_exception(OSError("disk"))
    assert await wait_out(job) is None
    assert isinstance(job.exception(), OSError)


async def test_an_expired_anyio_scope_neither_wakes_the_wait_nor_ends_it_early(waits):
    # An anyio scope cancels a waiting task again on every pass of the event
    # loop: an unshielded wait woke up for each one, spinning the CPU.
    job = _done_after(0.2)
    with anyio.move_on_after(0.01) as scope:
        cancelled = await wait_out(job)
        assert job.done()
        await anyio.sleep(5)  # where the scope's cancel lands

    assert scope.cancelled_caught
    assert cancelled is None
    assert len(waits) == 1
