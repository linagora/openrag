"""Usage ledger repository interface.

The ledger keeps one row per minute, OpenRAG user, end user, partition,
operation, model and kind of quantity: the sums of what that user's calls
consumed. Processes add to it (``add``); the usage API reads it back (``list_closed``).

Every time is the database's clock, never a caller's: see ``core.usage.timing``
for the two rules that make a row final once it is served.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Sequence

from core.usage.models import ClosedUsage, UsageDelta, UsagePosition


class UsageRepository(ABC):
    @abstractmethod
    async def add(self, deltas: Sequence[UsageDelta]) -> None:
        """Add *deltas* to the sums of the ledger, in one statement.

        A delta for a minute that may already have been served is added to the
        first minute still open instead, so that a served row never changes.
        Deltas that end up in the same row are added together.
        """

    @abstractmethod
    async def list_closed(
        self,
        *,
        user_id: int,
        after: UsagePosition | None,
        since: int | None,
        limit: int,
    ) -> ClosedUsage:
        """The closed rows of *user_id* that follow *after*, oldest first, at most *limit*.

        Ordered by minute then id, so that *after* (the position of the last row
        a caller was given) leads to the next one whatever has been added since.
        Without *after*, the rows start at *since* (epoch seconds), or at the
        oldest row kept. ``closed_before`` is the first minute that is not
        closed: it is read in the same statement as the rows.
        """

    @abstractmethod
    async def purge(self, *, retention_days: int) -> int:
        """Delete the rows older than *retention_days*; return how many."""
