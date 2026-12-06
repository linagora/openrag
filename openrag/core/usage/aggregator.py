"""In-memory sums of usage, per minute, waiting for the next flush to the ledger."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import replace

from core.usage.context import UsageContext
from core.usage.models import Quantity, UsageDelta, UsageKey, UsageTotals
from core.usage.timing import BUCKET_SECONDS
from core.utils.logging import get_logger

logger = get_logger()

#: Distinct sums held at once. A flush every few seconds empties them, so this
#: is reached only while the ledger stays unreachable; a sum already held keeps
#: adding up past it, a new one is turned away rather than growing without end.
DEFAULT_MAX_KEYS = 50_000


class UsageAggregator:
    """Adds up the quantities of every call, by :class:`UsageKey`.

    A :class:`~core.usage.models.UsageSink`: the recorder adds to it from the
    hot path, and a flush loop :meth:`drain`\\ s it. Thread-safe, because
    clients also run in threads (``asyncio.to_thread``).
    """

    def __init__(self, *, clock: Callable[[], float] = time.time, max_keys: int = DEFAULT_MAX_KEYS) -> None:
        self._clock = clock
        self._max_keys = max_keys
        self._lock = threading.Lock()
        self._pending: dict[UsageKey, UsageTotals] = {}
        #: Quantities turned away because the aggregator was full.
        self.dropped = 0
        self._warned_full = False

    def __len__(self) -> int:
        with self._lock:
            return len(self._pending)

    def add(self, context: UsageContext, quantity: Quantity) -> None:
        key = UsageKey(
            user_id=context.user_id,
            bucket_start=int(self._clock() // BUCKET_SECONDS) * BUCKET_SECONDS,
            operation=context.operation,
            end_user=context.end_user or "",
            partition=context.partition or "",
            model=quantity.model,
            unit=quantity.unit or "",
        )
        totals = UsageTotals(
            input_tokens=quantity.input_tokens,
            output_tokens=quantity.output_tokens,
            cached_input_tokens=quantity.cached_input_tokens,
            reasoning_tokens=quantity.reasoning_tokens,
            units=quantity.units,
        )
        self._merge(key, totals)

    def drain(self) -> list[UsageDelta]:
        """Hand over everything pending, and start again from nothing."""
        with self._lock:
            pending, self._pending = self._pending, {}
            self._warned_full = False
        return [UsageDelta(key, totals) for key, totals in pending.items()]

    def restore(self, deltas: list[UsageDelta]) -> None:
        """Take back what a failed flush could not write; it adds to what came since."""
        for delta in deltas:
            self._merge(delta.key, replace(delta.totals))

    def _merge(self, key: UsageKey, totals: UsageTotals) -> None:
        with self._lock:
            held = self._pending.get(key)
            if held is not None:
                held.add(totals)
                return
            if len(self._pending) < self._max_keys:
                self._pending[key] = totals
                return
            self.dropped += 1
            first_drop = not self._warned_full
            self._warned_full = True
        if first_drop:
            logger.bind(max_sums=self._max_keys).warning(
                "Usage is not reaching the ledger: as many sums are waiting as can be kept; new ones are dropped"
            )
