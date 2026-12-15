"""Concurrency limiter port: how many calls to a shared model endpoint may be in flight.

Indexing shares its model endpoints (the LLM, the VLM, the embedder, speech to
text) with other work. A :class:`ConcurrencyLimiter` holds one budget per use
of an endpoint and hands out permits against it. The implementations live in
``services/inference/``. All of them pass the same conformance suite
(``tests/unit/services/inference/concurrency_limiter_conformance.py``), which
is the executable form of the contract written here.

The contract, for every implementation:

* **One call.** ``async with limiter.permit("llm_indexing"): ...`` waits for a
  permit of that budget, holds it for the block, and gives it back when the
  block ends: on success, on an error and on a cancellation alike.
* **One permit per block.** Each ``permit`` call gives a new permit, for one
  ``async with`` block, entered once. A caller that makes many calls keeps the
  limiter, or ``lambda: limiter.permit(name)`` as ``Summarizer`` takes its
  semaphore, never one permit.
* **Never more than the budget.** At no time are more permits of one budget
  held than the budget allows. Budgets are independent: permits held on one
  never delay another (indexing's ``llm_indexing`` never holds up chat's
  ``llm_chat``).
* **A cancelled waiter takes nothing.** A call cancelled while it waits
  raises ``CancelledError`` and holds no permit, even when one came back to it
  just before: that permit goes to another waiter.
* **An unset budget is no limit.** Its ``permit`` is entered at once, however
  many are held.
* **The names are fixed** (:data:`LIMITER_NAMES`), one per budget. A new
  budget is a code change, not a configuration value, so a typo can't create
  an unbounded limit: ``permit`` refuses any other name with ``ValueError``,
  before waiting.
* **Budgets are read once,** when the limiter is built, from a mapping that
  names every budget: a whole number of at least 1, or ``None`` for no limit.
  A missing or an extra name, or any other value, is refused with
  ``ValueError``.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from contextlib import AbstractAsyncContextManager
from typing import Literal, get_args

LimiterName = Literal["llm_indexing", "llm_chat", "vlm", "embed_indexing", "stt"]
"""One budget per use: indexing's LLM calls, chat's map-reduce LLM calls, image captions, indexing's embedding batches, speech-to-text chunks."""

LIMITER_NAMES: tuple[LimiterName, ...] = get_args(LimiterName)


class ConcurrencyLimiter(ABC):
    """Permits against one budget per :data:`LimiterName`.

    An implementation provides :meth:`_permit`; :meth:`permit` refuses an
    unknown name before asking it.
    """

    def permit(self, name: LimiterName) -> AbstractAsyncContextManager[None]:
        """A new permit of budget *name*, for one ``async with`` block; ``ValueError`` for an unknown name."""
        if name not in LIMITER_NAMES:
            raise ValueError(f"unknown concurrency limiter {name!r}; the limiters are {', '.join(LIMITER_NAMES)}")
        return self._permit(name)

    @abstractmethod
    def _permit(self, name: LimiterName) -> AbstractAsyncContextManager[None]:
        """A new permit of budget *name*, one of :data:`LIMITER_NAMES`."""


__all__ = ["LIMITER_NAMES", "ConcurrencyLimiter", "LimiterName"]
