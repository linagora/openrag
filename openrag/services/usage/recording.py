"""What one process does to record usage: keep it in memory, write it to the ledger every few seconds.

The API and each indexer worker are processes of their own, so each runs one
:class:`UsageRecording`. Writing every few seconds, not on every call, keeps the
database out of the hot path and turns thousands of calls into a few rows.

Three rules for the loop:

* it never fails a call: the sink only adds to memory, and a failed write is
  reported once per outage and retried;
* it loses nothing the ledger did not take: what a write could not store goes
  back to memory, to be added to what came since;
* it counts nothing twice that it knows of: batches already written are not
  sent again. A write whose outcome is unknown (the connection broke while
  committing) is sent again, and may be counted twice, which the loop accepts
  against the alternative of losing a call's usage.
"""

from __future__ import annotations

import asyncio
import time

from core.ports.usage_repo import UsageRepository
from core.usage.aggregator import UsageAggregator
from core.usage.recorder import install_usage_sink, remove_usage_sink
from core.usage.timing import FLUSH_INTERVAL_SECONDS, FLUSH_TIMEOUT_SECONDS
from core.utils.logging import get_logger

logger = get_logger()

#: Sums sent in one statement. A flush is usually a handful; this bounds the
#: statement when the ledger has been unreachable for a while.
DEFAULT_BATCH_SIZE = 1000

#: How often the API removes the rows older than the retention.
DEFAULT_PURGE_INTERVAL_SECONDS = 3600.0


class UsageRecording:
    def __init__(
        self,
        repo: UsageRepository,
        *,
        interval_seconds: float = FLUSH_INTERVAL_SECONDS,
        batch_size: int = DEFAULT_BATCH_SIZE,
        retention_days: int | None = None,
        purge_interval_seconds: float = DEFAULT_PURGE_INTERVAL_SECONDS,
        stop_timeout_seconds: float = FLUSH_TIMEOUT_SECONDS,
    ) -> None:
        self._repo = repo
        self._interval = interval_seconds
        self._batch_size = batch_size
        self._retention_days = retention_days
        self._purge_interval = purge_interval_seconds
        self._stop_timeout = stop_timeout_seconds
        self._next_purge = 0.0
        self._task: asyncio.Task[None] | None = None
        self._failing = False
        #: Where the clients record: install it with :meth:`start`.
        self.sink = UsageAggregator()

    def start(self) -> None:
        """Install the sink and start the loop. Needs a running event loop; harmless when started."""
        if self._task is not None:
            return
        install_usage_sink(self.sink)
        self._task = asyncio.get_running_loop().create_task(self._run(), name="usage-recording")

    async def stop(self) -> None:
        """Stop recording, then write what is still pending, for a bounded time."""
        remove_usage_sink(self.sink)
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        try:
            await asyncio.wait_for(self.flush(), timeout=self._stop_timeout)
        except TimeoutError:
            pass
        if len(self.sink):
            # What a write could not store, or had no time to, is back in memory
            # and goes with the process.
            logger.bind(pending_sums=len(self.sink)).warning("Usage sums were still pending at shutdown and are lost")

    async def flush(self) -> None:
        """Write everything pending to the ledger; what could not be written stays pending."""
        deltas = self.sink.drain()
        written = 0
        try:
            while written < len(deltas):
                batch = deltas[written : written + self._batch_size]
                await self._repo.add(batch)
                written += len(batch)
        except BaseException as exc:
            self.sink.restore(deltas[written:])
            if not isinstance(exc, Exception):
                raise
            self._note_failure(exc)
            return
        if deltas:
            self._note_success()

    async def _run(self) -> None:
        await self._purge_if_due()
        while True:
            await asyncio.sleep(self._interval)
            await self.flush()
            await self._purge_if_due()

    async def _purge_if_due(self) -> None:
        if self._retention_days is None or time.monotonic() < self._next_purge:
            return
        self._next_purge = time.monotonic() + self._purge_interval
        try:
            await self._repo.purge(retention_days=self._retention_days)
        except Exception as exc:
            logger.bind(retention_days=self._retention_days, error=_why(exc)).warning(
                "Usage older than the retention was not purged"
            )

    def _note_failure(self, exc: Exception) -> None:
        if not self._failing:
            self._failing = True
            logger.bind(error=_why(exc)).warning("Usage is not reaching the ledger, it is kept and retried")

    def _note_success(self) -> None:
        if self._failing:
            self._failing = False
            logger.info("Usage is reaching the ledger again")


def _why(exc: BaseException) -> str:
    # The type only: a driver's message can carry what was being written, and
    # that names end users.
    return type(exc).__name__


__all__ = ["UsageRecording"]
