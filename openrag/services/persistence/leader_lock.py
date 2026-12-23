"""``LeaderLock`` on a Postgres session advisory lock.

The lock lives with a connection of its own, outside the pool, open for as long
as the process leads: Postgres frees it when the connection closes, so also when
the process dies.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

from core.ports.leader_lock import LeaderLock, LeaderSession
from core.utils.logging import get_logger
from services.persistence.errors import translates_postgres_errors

if TYPE_CHECKING:
    import asyncpg

logger = get_logger()

#: Seconds a holder waits for Postgres to answer that its session is alive.
SESSION_CHECK_TIMEOUT_SECONDS = 10.0
#: Seconds a goodbye to Postgres may take before the connection is just dropped.
CLOSE_TIMEOUT_SECONDS = 5.0


class _PgLeaderSession(LeaderSession):
    def __init__(self, connection: asyncpg.Connection) -> None:
        self._connection = connection

    async def is_held(self) -> bool:
        # The query also keeps an idle connection from being dropped on the way.
        try:
            await self._connection.fetchval("SELECT 1", timeout=SESSION_CHECK_TIMEOUT_SECONDS)
        except Exception as exc:  # noqa: BLE001 - any failure means the session can't be relied on
            logger.warning("Leader lock lost: its Postgres session stopped answering", error_type=type(exc).__name__)
            return False
        return True


@translates_postgres_errors
class PgLeaderLock(LeaderLock):
    def __init__(self, connect: Callable[[], Awaitable[asyncpg.Connection]], name: str) -> None:
        self._connect = connect
        self._key = f"openrag-leader:{name}"

    @asynccontextmanager
    async def try_hold(self) -> AsyncIterator[LeaderSession | None]:
        connection = await self._connect()
        try:
            held = await connection.fetchval("SELECT pg_try_advisory_lock(hashtextextended($1, 0))", self._key)
            yield _PgLeaderSession(connection) if held else None
        finally:
            # Closing frees the lock.
            try:
                await connection.close(timeout=CLOSE_TIMEOUT_SECONDS)
            except Exception:  # noqa: BLE001 - a dead connection can't say goodbye
                connection.terminate()


__all__ = ["PgLeaderLock"]
