"""Port: one process at a time, across every replica, does a job that has no owner row."""

from __future__ import annotations

from abc import ABC, abstractmethod
from contextlib import AbstractAsyncContextManager


class LeaderSession(ABC):
    """The hold on a :class:`LeaderLock`, for as long as its context is open."""

    @abstractmethod
    async def is_held(self) -> bool:
        """Whether the lock is still this process's; never raises for a lost store."""


class LeaderLock(ABC):
    """A lock with no expiry to renew: the store frees it when its holder's session ends.

    A lost session is only noticed at the next :meth:`LeaderSession.is_held`,
    so two holders can overlap until then: the work must tolerate that.
    """

    @abstractmethod
    def try_hold(self) -> AbstractAsyncContextManager[LeaderSession | None]:
        """Take the lock without waiting; ``None`` when another process holds it."""


__all__ = ["LeaderLock", "LeaderSession"]
