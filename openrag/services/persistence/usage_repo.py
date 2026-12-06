"""Postgres implementation of :class:`UsageRepository`.

Two statements carry the whole guarantee that a row, once served, never changes
(see ``core.usage.timing`` for the arithmetic). Both read the database's clock
inside the statement, so no process clock, and no delay between a process and
the database, can break it:

* ``add`` puts each sum in its minute, but no earlier than the minute that
  contained now - write grace (a late flush lands in a minute that is still
  open) and no later than the minute that contains now (a process whose clock
  runs ahead is not served late);
* ``list_closed`` serves the minutes that ended more than the close grace ago,
  and reports in the same statement where those end.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence

import asyncpg
from core.ports.usage_repo import UsageRepository
from core.usage.models import ClosedUsage, UsageDelta, UsagePosition, UsageRow
from core.usage.timing import CLOSE_GRACE_SECONDS, FLUSH_TIMEOUT_SECONDS, WRITE_GRACE_SECONDS

# One statement, one row lock per key and in key order, so that two flushes
# cannot wait on each other. The id comes from the key as it is stored, after
# the minute has been decided: the same row is always served under the same id.
_ADD_SQL = """
WITH bounds AS MATERIALIZED (
    SELECT date_trunc('minute', n.now - make_interval(secs => $1::float8)) AS earliest,
           date_trunc('minute', n.now) AS latest
      FROM (SELECT clock_timestamp() AS now) AS n
),
summed AS (
    SELECT t.user_id,
           LEAST(GREATEST(to_timestamp(t.earned), b.earliest), b.latest) AS bucket_start,
           t.operation, t.end_user, t.partition, t.model, t.unit,
           sum(t.input_tokens)::bigint AS input_tokens,
           sum(t.output_tokens)::bigint AS output_tokens,
           sum(t.cached_input_tokens)::bigint AS cached_input_tokens,
           sum(t.reasoning_tokens)::bigint AS reasoning_tokens,
           sum(t.units) AS units
      FROM unnest(
               $2::int[], $3::bigint[], $4::text[], $5::text[], $6::text[], $7::text[], $8::text[],
               $9::bigint[], $10::bigint[], $11::bigint[], $12::bigint[], $13::float8[]
           ) AS t(user_id, earned, operation, end_user, partition, model, unit,
                  input_tokens, output_tokens, cached_input_tokens, reasoning_tokens, units)
     CROSS JOIN bounds AS b
     GROUP BY 1, 2, 3, 4, 5, 6, 7
)
INSERT INTO usage_ledger AS ledger (
    user_id, bucket_start, operation, end_user, partition, model, unit, row_id,
    input_tokens, output_tokens, cached_input_tokens, reasoning_tokens, units
)
SELECT user_id, bucket_start, operation, end_user, partition, model, unit,
       'or-' || substr(md5(concat_ws(chr(31), user_id, extract(epoch FROM bucket_start)::bigint,
                                     operation, end_user, partition, model, unit)), 1, 24),
       input_tokens, output_tokens, cached_input_tokens, reasoning_tokens, units
  FROM summed
 ORDER BY user_id, bucket_start, operation, end_user, partition, model, unit
ON CONFLICT (user_id, bucket_start, operation, end_user, partition, model, unit) DO UPDATE
   SET input_tokens = ledger.input_tokens + EXCLUDED.input_tokens,
       output_tokens = ledger.output_tokens + EXCLUDED.output_tokens,
       cached_input_tokens = ledger.cached_input_tokens + EXCLUDED.cached_input_tokens,
       reasoning_tokens = ledger.reasoning_tokens + EXCLUDED.reasoning_tokens,
       units = ledger.units + EXCLUDED.units
"""

# The page and the end of the closed minutes come from one statement, so they
# are one snapshot: ``closed_before`` is never later than what the rows show.
# A page with no row still yields one result row, with the page columns null.
_LIST_CLOSED_SQL = """
WITH closing AS MATERIALIZED (
    SELECT date_trunc('minute', clock_timestamp() - make_interval(secs => $1::float8)) AS closed_before
),
page AS (
    SELECT l.bucket_start, l.row_id, l.operation, l.end_user, l.partition, l.model, l.unit,
           l.input_tokens, l.output_tokens, l.units
      FROM usage_ledger AS l CROSS JOIN closing AS c
     WHERE l.user_id = $2
       AND l.bucket_start < c.closed_before
       AND (l.bucket_start, l.row_id) > (to_timestamp($3::bigint), $4::text)
     ORDER BY l.bucket_start, l.row_id
     LIMIT $5
)
SELECT extract(epoch FROM c.closed_before)::bigint AS closed_before,
       extract(epoch FROM p.bucket_start)::bigint AS bucket_start,
       p.row_id, p.operation, p.end_user, p.partition, p.model, p.unit,
       p.input_tokens, p.output_tokens, p.units
  FROM closing AS c LEFT JOIN page AS p ON true
 ORDER BY p.bucket_start, p.row_id
"""

_PURGE_SQL = """
WITH deleted AS (
    DELETE FROM usage_ledger
     WHERE bucket_start < now() - make_interval(days => $1)
    RETURNING 1
)
SELECT count(*) FROM deleted
"""


class PgUsageRepository(UsageRepository):
    def __init__(
        self,
        pool_getter: Callable[[], asyncpg.Pool],
        *,
        write_grace_seconds: float = WRITE_GRACE_SECONDS,
        close_grace_seconds: float = CLOSE_GRACE_SECONDS,
        flush_timeout_seconds: float = FLUSH_TIMEOUT_SECONDS,
    ) -> None:
        if close_grace_seconds - write_grace_seconds <= flush_timeout_seconds:
            raise ValueError(
                f"The close grace ({close_grace_seconds}s) must exceed the write grace ({write_grace_seconds}s) "
                f"by more than a flush may take ({flush_timeout_seconds}s), or a served row could still change"
            )
        self._pool_getter = pool_getter
        self._write_grace = float(write_grace_seconds)
        self._close_grace = float(close_grace_seconds)
        self._flush_timeout = float(flush_timeout_seconds)

    @property
    def pool(self) -> asyncpg.Pool:
        return self._pool_getter()

    async def add(self, deltas: Sequence[UsageDelta]) -> None:
        if not deltas:
            return
        keys = [delta.key for delta in deltas]
        totals = [delta.totals for delta in deltas]
        await self.pool.execute(
            _ADD_SQL,
            self._write_grace,
            [key.user_id for key in keys],
            [key.bucket_start for key in keys],
            [key.operation for key in keys],
            [key.end_user for key in keys],
            [key.partition for key in keys],
            [key.model for key in keys],
            [key.unit for key in keys],
            [total.input_tokens for total in totals],
            [total.output_tokens for total in totals],
            [total.cached_input_tokens for total in totals],
            [total.reasoning_tokens for total in totals],
            [float(total.units) for total in totals],
            timeout=self._flush_timeout,
        )

    async def list_closed(
        self,
        *,
        user_id: int,
        after: UsagePosition | None,
        since: int | None,
        limit: int,
    ) -> ClosedUsage:
        start = after if after is not None else UsagePosition(bucket_start=since or 0, row_id="")
        records = await self.pool.fetch(
            _LIST_CLOSED_SQL,
            self._close_grace,
            user_id,
            start.bucket_start,
            start.row_id,
            limit + 1,
        )
        closed_before = records[0]["closed_before"]
        rows = [_to_row(record) for record in records if record["row_id"] is not None]
        return ClosedUsage(rows=rows[:limit], has_more=len(rows) > limit, closed_before=closed_before)

    async def purge(self, *, retention_days: int) -> int:
        return int(await self.pool.fetchval(_PURGE_SQL, retention_days))


def _to_row(record: asyncpg.Record) -> UsageRow:
    unit = record["unit"] or None
    return UsageRow(
        id=record["row_id"],
        bucket_start=record["bucket_start"],
        operation=record["operation"],
        end_user=record["end_user"] or None,
        partition=record["partition"] or None,
        model=record["model"],
        input_tokens=record["input_tokens"],
        output_tokens=record["output_tokens"],
        units=_units(record["units"], unit),
        unit=unit,
    )


def _units(value: float, unit: str | None) -> int | float | None:
    # Pages are added as whole numbers and seconds as milliseconds: rounding on
    # the way out only removes the error that adding floats leaves behind.
    if unit == "page":
        return int(round(value))
    if unit == "second":
        return round(value, 3)
    return None


__all__ = ["PgUsageRepository"]
