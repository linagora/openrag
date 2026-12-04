"""Postgres implementation of :class:`FileFenceRepository` (#1430)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import asyncpg
from core.models.catalog import TERMINAL_TASK_STATES, FileFence, FileFenceKind
from core.ports.file_fence_repo import FileFenceRepository

_TERMINAL_JOB_STATUSES = sorted(state.value for state in TERMINAL_TASK_STATES)

_INSERT_SQL = """
INSERT INTO file_fences (partition_name, file_id, holder_kind, holder_id, expires_at)
VALUES ($1, $2, $3, $4, clock_timestamp() + make_interval(secs => $5))
ON CONFLICT (partition_name, file_id) DO NOTHING
RETURNING partition_name, file_id, holder_kind, holder_id, acquired_at, expires_at
"""

_UPDATE_SQL = """
UPDATE file_fences
   SET holder_kind = $3,
       holder_id = $4,
       acquired_at = CASE WHEN holder_id = $4 THEN acquired_at ELSE clock_timestamp() END,
       expires_at = clock_timestamp() + make_interval(secs => $5)
 WHERE partition_name = $1 AND file_id = $2
   AND (
       holder_id = $4
       OR (expires_at <= clock_timestamp() AND NOT EXISTS (
           SELECT 1 FROM jobs
            WHERE jobs.id = file_fences.holder_id
              AND file_fences.holder_kind = 'index'
              AND jobs.lane IS NOT NULL
              AND jobs.status <> ALL($6::text[])
       ))
       OR (holder_kind = 'index' AND EXISTS (
           SELECT 1 FROM jobs
            WHERE jobs.id = file_fences.holder_id AND jobs.status = ANY($6::text[])
       ))
   )
RETURNING partition_name, file_id, holder_kind, holder_id, acquired_at, expires_at
"""

_HOLDER_SQL = """
SELECT partition_name, file_id, holder_kind, holder_id, acquired_at, expires_at
  FROM file_fences
 WHERE partition_name = $1 AND file_id = $2
"""

_HANDOFF_SQL = """
UPDATE file_fences AS fence
   SET holder_kind = 'index', holder_id = pending.id
  FROM (
      SELECT id FROM jobs
       WHERE partition = $1 AND file_id = $2 AND lane IS NOT NULL AND status = 'QUEUED'
       ORDER BY created_at, id
       LIMIT 1
  ) AS pending
 WHERE fence.partition_name = $1 AND fence.file_id = $2
   AND (fence.holder_kind <> 'index' OR fence.holder_id <> pending.id)
RETURNING fence.partition_name, fence.file_id, fence.holder_kind, fence.holder_id,
          fence.acquired_at, fence.expires_at
"""

# Each retry means the holder released the fence between the two statements;
# a handful bounds a pathological loop without ever being reached in practice.
_ACQUIRE_ATTEMPTS = 5
# Coordinate inserts for a missing fence, where FOR UPDATE cannot lock a row.
_CREATION_LOCK_KEY = "hashtextextended(json_build_array($1::text, $2::text)::text, 876326915)"


class PgFileFenceRepository(FileFenceRepository):
    def __init__(self, pool_getter: Callable[[], asyncpg.Pool]) -> None:
        self._pool_getter = pool_getter

    @property
    def pool(self) -> asyncpg.Pool:
        return self._pool_getter()

    async def acquire(
        self,
        *,
        partition: str,
        file_id: str,
        kind: FileFenceKind,
        holder_id: str,
        ttl_seconds: float,
        _connection: asyncpg.Connection | None = None,
    ) -> FileFence:
        """Use the caller's transaction when acquiring a fence for queue admission."""
        args = (partition, file_id, kind.value, holder_id, float(ttl_seconds))
        if _connection is not None:
            return await self._acquire_in_transaction(_connection, args)
        async with self.pool.acquire() as connection, connection.transaction(isolation="read_committed"):
            return await self._acquire_in_transaction(connection, args)

    @staticmethod
    async def try_lock_creation(connection: asyncpg.Connection, partition: str, file_id: str) -> bool:
        return await connection.fetchval(f"SELECT pg_try_advisory_xact_lock({_CREATION_LOCK_KEY})", partition, file_id)

    async def _acquire_in_transaction(
        self, connection: asyncpg.Connection, args: tuple[str, str, str, str, float]
    ) -> FileFence:
        await connection.execute(f"SELECT pg_advisory_xact_lock({_CREATION_LOCK_KEY})", *args[:2])
        for _ in range(_ACQUIRE_ATTEMPTS):
            granted = await connection.fetchrow(_INSERT_SQL, *args)
            if granted is None:
                holder = await connection.fetchrow(_HOLDER_SQL + " FOR UPDATE", *args[:2])
                if holder is None:
                    continue
                # Read job state after locking the fence so a concurrent enqueue's
                # committed job is visible, even if the fence lock made us wait.
                granted = await connection.fetchrow(_UPDATE_SQL, *args, _TERMINAL_JOB_STATUSES)
                if granted is None:
                    return _row_to_fence(holder)
                if holder["holder_id"] == args[3]:
                    return _row_to_fence(granted)

            # Deletes already take priority over indexing.
            if args[2] == FileFenceKind.DELETE.value:
                return _row_to_fence(granted)

            # A waiting replacement can outlive the previous holder and its row.
            # Give it the fence before exposing the new grant to the caller.
            pending = await connection.fetchrow(_HANDOFF_SQL, *args[:2])
            return _row_to_fence(granted if pending is None else pending)
        partition, file_id = args[:2]
        raise RuntimeError(f"Could not read the fence of file {file_id!r} in partition {partition!r}")

    async def take_over(
        self,
        *,
        partition: str,
        file_id: str,
        kind: FileFenceKind,
        holder_id: str,
        expected_holder_id: str,
        ttl_seconds: float,
    ) -> bool:
        taken = await self.pool.fetchval(
            """
            UPDATE file_fences
               SET holder_kind = $3,
                   holder_id = $4,
                   acquired_at = now(),
                   expires_at = now() + make_interval(secs => $6)
             WHERE partition_name = $1 AND file_id = $2 AND holder_id = $5
            RETURNING 1
            """,
            partition,
            file_id,
            kind.value,
            holder_id,
            expected_holder_id,
            float(ttl_seconds),
        )
        return bool(taken)

    async def renew(
        self,
        *,
        partition: str,
        file_id: str,
        holder_id: str,
        ttl_seconds: float,
        queue_attempt: int | None = None,
        queue_owner: str | None = None,
    ) -> bool:
        if (queue_attempt is None) != (queue_owner is None):
            raise ValueError("Queue attempt and owner must be supplied together.")
        queue_guard = ""
        params: list[Any] = [partition, file_id, holder_id, float(ttl_seconds)]
        if queue_attempt is not None and queue_owner is not None:
            params.extend([queue_attempt, queue_owner])
            queue_guard = """
                AND EXISTS (
                    SELECT 1 FROM jobs
                     WHERE id = $3 AND partition = $1 AND file_id = $2 AND lane IS NOT NULL
                       AND attempt = $5 AND lease_owner = $6 AND status = 'SERIALIZING'
                       AND lease_expires_at > clock_timestamp()
                )
            """
        renewed = await self.pool.fetchval(
            f"""
            UPDATE file_fences
               SET expires_at = now() + make_interval(secs => $4)
             WHERE partition_name = $1 AND file_id = $2 AND holder_id = $3
               {queue_guard}
            RETURNING 1
            """,
            *params,
        )
        return bool(renewed)

    async def renew_all(self, fences: list[tuple], *, ttl_seconds: float) -> int:
        if not fences:
            return 0
        normalized = []
        for fence in fences:
            if len(fence) == 3:
                partition, file_id, holder_id = fence
                attempt, owner = None, None
            elif len(fence) == 5:
                partition, file_id, holder_id, attempt, owner = fence
                if (attempt is None) != (owner is None):
                    raise ValueError("Queue attempt and owner must be supplied together.")
            else:
                raise ValueError("Fences must contain three legacy fields or five queue-aware fields.")
            normalized.append((partition, file_id, holder_id, attempt, owner))
        partitions, file_ids, holder_ids, attempts, owners = (list(column) for column in zip(*normalized, strict=True))
        renewed = await self.pool.fetchval(
            """
            WITH lockable AS (
                SELECT f.partition_name, f.file_id
                  FROM file_fences f
                  JOIN unnest($1::text[], $2::text[], $3::text[], $4::int[], $5::text[])
                    AS held(partition_name, file_id, holder_id, queue_attempt, queue_owner)
                    ON f.partition_name = held.partition_name
                   AND f.file_id = held.file_id
                   AND f.holder_id = held.holder_id
                 WHERE held.queue_attempt IS NULL OR EXISTS (
                    SELECT 1 FROM jobs
                     WHERE id = held.holder_id AND partition = held.partition_name AND file_id = held.file_id
                       AND lane IS NOT NULL AND attempt = held.queue_attempt AND lease_owner = held.queue_owner
                       AND status = 'SERIALIZING' AND lease_expires_at > clock_timestamp()
                 )
                   FOR NO KEY UPDATE OF f SKIP LOCKED
            ),
            renewed AS (
                UPDATE file_fences
                   SET expires_at = now() + make_interval(secs => $6)
                  FROM lockable
                 WHERE file_fences.partition_name = lockable.partition_name
                   AND file_fences.file_id = lockable.file_id
                RETURNING 1
            )
            SELECT count(*) FROM renewed
            """,
            partitions,
            file_ids,
            holder_ids,
            attempts,
            owners,
            float(ttl_seconds),
        )
        return int(renewed)

    async def release(
        self,
        *,
        partition: str,
        file_id: str,
        holder_id: str,
        queue_attempt: int | None = None,
        queue_owner: str | None = None,
    ) -> bool:
        if (queue_attempt is None) != (queue_owner is None):
            raise ValueError("Queue attempt and owner must be supplied together.")
        if queue_attempt is None:
            released = await self.pool.fetchval(
                """
                DELETE FROM file_fences
                 WHERE partition_name = $1 AND file_id = $2 AND holder_id = $3
                RETURNING 1
                """,
                partition,
                file_id,
                holder_id,
            )
            return bool(released)

        async with self.pool.acquire() as connection, connection.transaction():
            fence = await connection.fetchrow(
                """
                SELECT holder_id FROM file_fences
                 WHERE partition_name = $1 AND file_id = $2 AND holder_id = $3
                 FOR UPDATE SKIP LOCKED
                """,
                partition,
                file_id,
                holder_id,
            )
            if fence is None:
                return False
            live_attempt = await connection.fetchrow(
                """
                SELECT id FROM jobs
                 WHERE id = $1 AND partition = $2 AND file_id = $3 AND lane IS NOT NULL
                   AND attempt = $4 AND lease_owner = $5 AND status = 'SERIALIZING'
                   AND lease_expires_at > clock_timestamp()
                 FOR UPDATE SKIP LOCKED
                """,
                holder_id,
                partition,
                file_id,
                queue_attempt,
                queue_owner,
            )
            if live_attempt is None:
                return False
            released = await connection.fetchval(
                """
                DELETE FROM file_fences
                 WHERE partition_name = $1 AND file_id = $2 AND holder_id = $3
                RETURNING 1
                """,
                partition,
                file_id,
                holder_id,
            )
            return bool(released)

    async def get(self, *, partition: str, file_id: str) -> FileFence | None:
        row = await self.pool.fetchrow(
            """
            SELECT partition_name, file_id, holder_kind, holder_id, acquired_at, expires_at
              FROM file_fences
             WHERE partition_name = $1 AND file_id = $2
            """,
            partition,
            file_id,
        )
        return _row_to_fence(row) if row is not None else None


def _row_to_fence(row: Any) -> FileFence:
    return FileFence(
        partition=row["partition_name"],
        file_id=row["file_id"],
        kind=FileFenceKind(row["holder_kind"]),
        holder_id=row["holder_id"],
        acquired_at=row["acquired_at"],
        expires_at=row["expires_at"],
    )
