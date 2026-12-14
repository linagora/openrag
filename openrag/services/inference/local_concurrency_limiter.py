"""The in-process ``ConcurrencyLimiter``: one ``asyncio.Semaphore`` per budget.

Its budgets bound this process's calls only. A deployment of several pods gives
each its share of the total (#1588, per-pod budgets), so the endpoint sees at
most the total at full scale. A single-host deployment runs it with the whole
budget.

One limiter serves one event loop: an ``asyncio.Semaphore`` is not thread-safe
and binds to the loop that first waits on it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from contextlib import AbstractAsyncContextManager, nullcontext

from core.ports.concurrency_limiter import LIMITER_NAMES, ConcurrencyLimiter, LimiterName, check_limiter_name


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
        self._semaphores: dict[str, asyncio.Semaphore | None] = {}
        for name in LIMITER_NAMES:
            budget = budgets[name]
            if budget is not None and (isinstance(budget, bool) or not isinstance(budget, int) or budget < 1):
                raise ValueError(f"concurrency budget {name}: {budget!r} is not a whole number of at least 1 or None")
            self._semaphores[name] = None if budget is None else asyncio.Semaphore(budget)

    def permit(self, name: LimiterName) -> AbstractAsyncContextManager[None]:
        check_limiter_name(name)
        semaphore = self._semaphores[name]
        if semaphore is None:
            return nullcontext()
        return semaphore


__all__ = ["LocalConcurrencyLimiter"]
