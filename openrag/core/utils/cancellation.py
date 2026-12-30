"""Waiting out work that can't be stopped while its caller is being cancelled."""

from __future__ import annotations

import asyncio
from typing import Any

import anyio


async def wait_out(job: asyncio.Future[Any]) -> asyncio.CancelledError | None:
    """Wait for ``job`` to end, however often the caller is cancelled; return the first cancel.

    The wait is shielded twice: ``asyncio.shield`` against ``Task.cancel()``, and
    a shielded anyio scope against an anyio cancel scope, which cancels a waiting
    task again on every pass of the event loop and would otherwise wake the wait
    for each one. A cancel that comes from such a scope while the job runs isn't
    returned: the scope cancels the caller at its next await.
    """
    cancelled: asyncio.CancelledError | None = None
    while not job.done():
        try:
            with anyio.CancelScope(shield=True):
                await asyncio.shield(job)
        except asyncio.CancelledError as exc:
            if not job.cancelled():
                cancelled = cancelled or exc
        except BaseException:  # noqa: BLE001 - the job failed: its caller reads the error from it
            break
    return cancelled


__all__ = ["wait_out"]
