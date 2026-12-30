"""The in-process ``ConcurrencyLimiter``: one ``asyncio.BoundedSemaphore`` per budget.

Its budgets bound this process's calls only. A deployment of several pods gives
each its share of the total (#1588, per-pod budgets), so the endpoint sees at
most the total at full scale. A single-host deployment runs it with the whole
budget.

One limiter serves one event loop: an ``asyncio.BoundedSemaphore`` is not
thread-safe and binds to the loop that first waits on it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from contextlib import AbstractAsyncContextManager

from core.ports.concurrency_limiter import LIMITER_NAMES, ConcurrencyLimiter, LimiterName


class _Permit:
    """One block's permit: a slot of *semaphore* from entry to exit, none for no limit.

    Entered once, as the port requires: a caller that keeps one permit fails
    here too, not only with a limiter shared by pods. It gives back only the
    slot it holds: a second exit, or an exit with no slot held, raises instead
    of growing the budget. The bounded semaphore alone catches that only while
    every other slot is free.
    """

    def __init__(self, semaphore: asyncio.BoundedSemaphore | None) -> None:
        self._semaphore = semaphore
        self._entered = False
        self._held = False

    async def __aenter__(self) -> None:
        if self._entered:
            raise RuntimeError("a permit is entered once: call permit() for each block")
        self._entered = True
        if self._semaphore is not None:
            await self._semaphore.acquire()
            self._held = True

    async def __aexit__(self, *exc_info: object) -> None:
        if self._semaphore is None:
            return
        if not self._held:
            raise RuntimeError("this permit holds no slot to give back")
        self._held = False
        self._semaphore.release()


class LocalConcurrencyLimiter(ConcurrencyLimiter):
    """Permits from semaphores in this process.

    *budgets* names every limiter: a whole number of at least 1, or ``None``
    for no limit. A missing or an extra name is refused, so a budget is never
    left unbounded by omission.
    """

    def __init__(self, budgets: Mapping[LimiterName, int | None]) -> None:
        missing = [name for name in LIMITER_NAMES if name not in budgets]
        unknown = sorted(str(name) for name in budgets if name not in LIMITER_NAMES)
        if missing or unknown:
            raise ValueError(f"concurrency budgets: missing {missing}, unknown {unknown}")
        self._semaphores: dict[str, asyncio.BoundedSemaphore | None] = {}
        for name in LIMITER_NAMES:
            budget = budgets[name]
            if budget is not None and (isinstance(budget, bool) or not isinstance(budget, int) or budget < 1):
                raise ValueError(f"concurrency budget {name}: {budget!r} is not a whole number of at least 1 or None")
            self._semaphores[name] = None if budget is None else asyncio.BoundedSemaphore(budget)

    def _permit(self, name: LimiterName) -> AbstractAsyncContextManager[None]:
        return _Permit(self._semaphores[name])


__all__ = ["LocalConcurrencyLimiter"]
