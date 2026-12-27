"""Which index can serve a query, whatever the planner's cost estimates."""

from __future__ import annotations

from collections.abc import Collection

import asyncpg


async def explain_with_only_indexes(
    pool: asyncpg.Pool, table: str, indexes: Collection[str], query: str, *args: object
) -> str:
    """The plan of ``query`` when ``table`` has only ``indexes`` (and its constraints').

    On the nearly empty test tables, several indexes cost about the same and the
    planner's pick follows what earlier tests left in the statistics. With the
    others dropped, the plan shows whether the query matches these indexes. The
    drops are rolled back.
    """
    async with pool.acquire() as conn:
        transaction = conn.transaction()
        await transaction.start()
        try:
            others = await conn.fetch(
                """
                SELECT i.indexrelid::regclass::text AS name
                  FROM pg_index i
                  JOIN pg_class c ON c.oid = i.indexrelid
                 WHERE i.indrelid = $1::text::regclass
                   AND c.relname <> ALL($2::text[])
                   AND NOT EXISTS (SELECT 1 FROM pg_constraint k WHERE k.conindid = i.indexrelid)
                """,
                table,
                list(indexes),
            )
            for row in others:
                await conn.execute(f"DROP INDEX {row['name']}")
            # On a tiny table, a sequential or a bitmap scan can cost less than an index scan.
            await conn.execute("SET LOCAL enable_seqscan = off")
            await conn.execute("SET LOCAL enable_bitmapscan = off")
            return "\n".join(row[0] for row in await conn.fetch(f"EXPLAIN {query}", *args))
        finally:
            await transaction.rollback()
