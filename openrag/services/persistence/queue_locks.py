"""Transaction locks shared by queue admission and cleanup."""

from __future__ import annotations

from contextlib import asynccontextmanager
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


@asynccontextmanager
async def enqueue_session_lock(conn: asyncpg.Connection, job_id: str):
    """Serialize a separately committed claim and its enqueue on one connection."""
    key = _enqueue_key(job_id)
    await conn.execute("SELECT pg_advisory_lock(hashtextextended($1, 0))", key)
    try:
        yield
    finally:
        if not conn.is_closed():
            await conn.execute("SELECT pg_advisory_unlock(hashtextextended($1, 0))", key)
