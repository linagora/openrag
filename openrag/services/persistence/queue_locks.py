"""Transaction locks shared by queue admission and cleanup."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import asyncpg


def _enqueue_key(job_id: str) -> str:
    return f"indexing-enqueue:{job_id}"


async def try_lock_enqueue_on(conn: asyncpg.Connection, job_id: str) -> bool:
    return await conn.fetchval("SELECT pg_try_advisory_xact_lock(hashtextextended($1, 0))", _enqueue_key(job_id))


async def lock_enqueue_on(conn: asyncpg.Connection, job_id: str) -> None:
    """Serialize retries and claim cleanup with a possibly unfinished commit."""
    await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", _enqueue_key(job_id))
