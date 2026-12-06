"""UsageService: what a caller reads of its own usage, page by page.

The ledger holds the sums; this chains the pages. A caller keeps the cursor of
the last page it was given and sends it back as ``after``: the next page starts
right behind the last row it received, and an empty page still hands back a
cursor that skips the minutes already known to be closed.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from core.usage.cursor import decode_cursor, encode_cursor
from core.usage.models import UsagePage, UsagePosition

if TYPE_CHECKING:
    from core.ports.usage_repo import UsageRepository


class UsageService:
    def __init__(self, usage_repo: UsageRepository) -> None:
        self._usage_repo = usage_repo

    async def list_records(
        self,
        *,
        user_id: int,
        after: str | None,
        since: int | None,
        limit: int,
    ) -> UsagePage:
        """The closed rows of *user_id* after the cursor *after*, oldest first.

        *since* (epoch seconds) starts the first page, and is ignored once *after*
        is given. Raises ``InvalidUsageCursorError`` for a cursor this API did not
        give, before anything is read.
        """
        position = decode_cursor(after) if after is not None else None
        closed = await self._usage_repo.list_closed(user_id=user_id, after=position, since=since, limit=limit)
        return UsagePage(
            rows=closed.rows,
            next_cursor=encode_cursor(_next_position(closed.rows, closed.has_more, closed.closed_before, position)),
            has_more=closed.has_more,
            closed_before=closed.closed_before,
        )


def _next_position(rows, has_more: bool, closed_before: int, after: UsagePosition | None) -> UsagePosition:
    if has_more:
        return UsagePosition(bucket_start=rows[-1].bucket_start, row_id=rows[-1].id)
    # Everything closed has been read: what follows is the first minute that is not.
    # A cursor that was already past it (this API never gave one) stays where it is.
    reached = UsagePosition(bucket_start=closed_before, row_id="")
    if after is not None and (after.bucket_start, after.row_id) > (reached.bucket_start, reached.row_id):
        return after
    return reached


__all__ = ["UsageService"]
