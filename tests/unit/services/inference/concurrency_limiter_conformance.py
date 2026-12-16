"""The ConcurrencyLimiter contract as tests: every implementation must pass all of them.

Not collected on its own (the name doesn't start with ``test_``). An
implementation's test module subclasses :class:`ConcurrencyLimiterConformance`
and provides the ``make_limiter`` fixture, which builds a limiter from a
mapping that names every budget::

    class TestLocalConcurrencyLimiter(ConcurrencyLimiterConformance):
        @pytest.fixture
        def make_limiter(self):
            return LocalConcurrencyLimiter

What only one implementation does is tested in that implementation's own
module, not here. A limiter slower to hand a permit on than an in-process one
raises :attr:`ConcurrencyLimiterConformance.SETTLE`.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable, Mapping

import pytest
from core.ports.concurrency_limiter import LIMITER_NAMES, ConcurrencyLimiter, LimiterName

MakeLimiter = Callable[[Mapping[LimiterName, int | None]], ConcurrencyLimiter]


def budgets(**given: int | None) -> dict[LimiterName, int | None]:
    """Every budget unset but those *given*."""
    return {name: given.get(name) for name in LIMITER_NAMES}


async def enters_now(limiter: ConcurrencyLimiter, name: LimiterName, settle: float) -> bool:
    """Whether a permit of *name* is free: taken, then given back, within *settle* seconds."""
    try:
        async with asyncio.timeout(settle):
            async with limiter.permit(name):
                return True
    except TimeoutError:
        return False


async def assert_budget_is(limiter: ConcurrencyLimiter, name: LimiterName, budget: int, settle: float) -> None:
    """Exactly *budget* permits of *name* are free: that many enter, and then no more."""
    async with contextlib.AsyncExitStack() as stack:
        for _ in range(budget):
            async with asyncio.timeout(settle):
                await stack.enter_async_context(limiter.permit(name))
        assert not await enters_now(limiter, name, settle)
    assert await enters_now(limiter, name, settle)


class Holder:
    """A task holding a permit of *name* until :meth:`leave`."""

    def __init__(self, limiter: ConcurrencyLimiter, name: LimiterName, settle: float) -> None:
        self._settle = settle
        self.entered = asyncio.Event()
        self._leave = asyncio.Event()
        self.task = asyncio.create_task(self._hold(limiter, name))

    async def _hold(self, limiter: ConcurrencyLimiter, name: LimiterName) -> None:
        async with limiter.permit(name):
            self.entered.set()
            await self._leave.wait()

    async def wait_entered(self) -> None:
        await asyncio.wait_for(self.entered.wait(), self._settle * 5)

    async def leave(self) -> None:
        self._leave.set()
        await self.task


class ConcurrencyLimiterConformance:
    """Subclass it and provide ``make_limiter``."""

    #: Long enough for a waiter that could enter to have entered.
    SETTLE = 0.2

    @pytest.fixture
    def make_limiter(self) -> MakeLimiter:
        raise NotImplementedError("provide a make_limiter fixture")

    async def test_never_more_than_the_budget_and_the_whole_budget_is_used(self, make_limiter):
        limiter = make_limiter(budgets(llm_indexing=3))
        in_flight = 0
        peak = 0

        async def call() -> None:
            nonlocal in_flight, peak
            async with limiter.permit("llm_indexing"):
                in_flight += 1
                peak = max(peak, in_flight)
                for _ in range(3):
                    await asyncio.sleep(0)
                in_flight -= 1

        await asyncio.wait_for(asyncio.gather(*(call() for _ in range(30))), self.SETTLE * 25)

        assert peak == 3
        assert in_flight == 0

    async def test_a_waiter_enters_once_a_permit_comes_back(self, make_limiter):
        limiter = make_limiter(budgets(vlm=1))
        holder = Holder(limiter, "vlm", self.SETTLE)
        await holder.wait_entered()
        waiter = Holder(limiter, "vlm", self.SETTLE)
        await asyncio.sleep(self.SETTLE)
        assert not waiter.entered.is_set()

        await holder.leave()

        await waiter.wait_entered()
        await waiter.leave()

    async def test_a_permit_comes_back_when_the_block_succeeds(self, make_limiter):
        limiter = make_limiter(budgets(stt=1))

        async with limiter.permit("stt"):
            pass

        assert await enters_now(limiter, "stt", self.SETTLE)

    async def test_a_permit_comes_back_when_the_block_raises(self, make_limiter):
        limiter = make_limiter(budgets(stt=1))

        with pytest.raises(RuntimeError, match="endpoint failed"):
            async with limiter.permit("stt"):
                raise RuntimeError("endpoint failed")

        await assert_budget_is(limiter, "stt", 1, self.SETTLE)

    async def test_a_permit_comes_back_when_its_holder_is_cancelled(self, make_limiter):
        limiter = make_limiter(budgets(llm_chat=1))
        holder = Holder(limiter, "llm_chat", self.SETTLE)
        await holder.wait_entered()

        holder.task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await holder.task

        await assert_budget_is(limiter, "llm_chat", 1, self.SETTLE)

    async def test_a_waiter_cancelled_while_it_waits_takes_nothing(self, make_limiter):
        limiter = make_limiter(budgets(llm_indexing=1))
        holder = Holder(limiter, "llm_indexing", self.SETTLE)
        await holder.wait_entered()
        cancelled = Holder(limiter, "llm_indexing", self.SETTLE)
        after = Holder(limiter, "llm_indexing", self.SETTLE)
        await asyncio.sleep(self.SETTLE)

        cancelled.task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled.task
        await holder.leave()

        # The permit goes to the next waiter, and comes back whole after it.
        await after.wait_entered()
        await after.leave()
        await assert_budget_is(limiter, "llm_indexing", 1, self.SETTLE)

    async def test_a_waiter_cancelled_as_a_permit_comes_back_to_it_hands_the_permit_on(self, make_limiter):
        limiter = make_limiter(budgets(llm_indexing=1))
        held = limiter.permit("llm_indexing")
        await held.__aenter__()
        cancelled = Holder(limiter, "llm_indexing", self.SETTLE)
        after = Holder(limiter, "llm_indexing", self.SETTLE)
        await asyncio.sleep(self.SETTLE)

        # Given back, then the waiter it went to is cancelled before it resumes.
        await held.__aexit__(None, None, None)
        cancelled.task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled.task

        await after.wait_entered()
        await after.leave()
        await assert_budget_is(limiter, "llm_indexing", 1, self.SETTLE)

    async def test_budgets_are_independent(self, make_limiter):
        """Indexing holding all its LLM permits doesn't hold up chat's."""
        limiter = make_limiter(budgets(llm_indexing=2, llm_chat=1))
        holders = [Holder(limiter, "llm_indexing", self.SETTLE) for _ in range(2)]
        for holder in holders:
            await holder.wait_entered()

        assert not await enters_now(limiter, "llm_indexing", self.SETTLE)
        assert await enters_now(limiter, "llm_chat", self.SETTLE)

        for holder in holders:
            await holder.leave()

    @pytest.mark.parametrize("name", LIMITER_NAMES)
    async def test_an_unset_budget_never_waits(self, make_limiter, name):
        limiter = make_limiter(budgets())
        holders = [Holder(limiter, name, self.SETTLE) for _ in range(50)]

        for holder in holders:
            await holder.wait_entered()
        assert await enters_now(limiter, name, self.SETTLE)

        for holder in holders:
            await holder.leave()

    @pytest.mark.parametrize("name", LIMITER_NAMES)
    async def test_each_name_has_its_own_budget(self, make_limiter, name):
        """A budget set on one name bounds that name, whichever it is."""
        limiter = make_limiter(budgets(**{name: 1}))
        holder = Holder(limiter, name, self.SETTLE)
        await holder.wait_entered()

        assert not await enters_now(limiter, name, self.SETTLE)

        await holder.leave()
        assert await enters_now(limiter, name, self.SETTLE)

    @pytest.mark.parametrize("name", ["llm", "LLM_INDEXING", "embed", ""])
    def test_an_unknown_name_is_refused_before_waiting(self, make_limiter, name):
        limiter = make_limiter(budgets(llm_indexing=1))

        with pytest.raises(ValueError, match="unknown concurrency limiter"):
            limiter.permit(name)

    async def test_each_call_gives_a_permit_of_its_own(self, make_limiter):
        """A caller that kept one permit for many calls would fail on a limiter shared by pods."""
        limiter = make_limiter(budgets(embed_indexing=2))
        first, second = limiter.permit("embed_indexing"), limiter.permit("embed_indexing")

        assert first is not second
        async with first, second:
            assert not await enters_now(limiter, "embed_indexing", self.SETTLE)
        assert await enters_now(limiter, "embed_indexing", self.SETTLE)

    def test_every_budget_must_be_named(self, make_limiter):
        given = budgets(llm_indexing=4)
        del given["stt"]

        with pytest.raises(ValueError, match="stt"):
            make_limiter(given)

    def test_a_name_that_is_no_limiter_is_refused_at_build(self, make_limiter):
        with pytest.raises(ValueError, match="llm"):
            make_limiter({**budgets(), "llm": 4})

    @pytest.mark.parametrize("budget", [0, -1, 2.5, "4", True])
    def test_a_budget_must_be_a_whole_number_of_at_least_one(self, make_limiter, budget):
        """A budget of 0 would make every call wait forever."""
        with pytest.raises(ValueError, match="vlm"):
            make_limiter(budgets(vlm=budget))
