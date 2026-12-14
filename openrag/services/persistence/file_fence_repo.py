"""Postgres implementation of :class:`FileFenceRepository` (#1430)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import asyncpg
from core.models.catalog import TERMINAL_TASK_STATES, FileFence, FileFenceKind
from core.ports.file_fence_repo import FileFenceRepository
from services.persistence.errors import translates_postgres_errors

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
            WHERE jobs.id = file_fences.holder_id AND jobs.status = ANY($7::text[])
       ))
   )
RETURNING partition_name, file_id, holder_kind, holder_id, acquired_at, expires_at
"""

_HOLDER_SQL = """
SELECT partition_name, file_id, holder_kind, holder_id, acquired_at, expires_at
  FROM file_fences
 WHERE partition_name = $1 AND file_id = $2
"""

# Hands a released fence to the file's oldest QUEUED queue job. A file's or a
# partition's delete cancels its queued jobs in its own transaction (T12, T13,
# #1604), so none is left to take it. ``jobs`` has no foreign key to
# ``partitions``, though: a job of a partition deleted by a path that doesn't
# cancel (a crash, a manual delete) outlives it. The partition id survives on the job to prevent
# handing it the new partition's fence. Only legacy jobs use timestamps.
_HANDOFF_SQL = """
UPDATE file_fences AS fence
   SET holder_kind = 'index', holder_id = pending.id
  FROM (
      SELECT id FROM jobs
       WHERE partition = $1 AND file_id = $2 AND lane IS NOT NULL AND status = 'QUEUED'
         AND EXISTS (
             SELECT 1 FROM partitions p
              WHERE p.partition = jobs.partition
                AND CASE WHEN jobs.partition_id IS NULL
                         THEN p.created_at AT TIME ZONE 'UTC' <= jobs.created_at
                         ELSE p.id = jobs.partition_id END
         )
       ORDER BY created_at, id
       LIMIT 1
  ) AS pending
 WHERE fence.partition_name = $1 AND fence.file_id = $2
   AND (fence.holder_kind <> 'index' OR fence.holder_id <> pending.id)
RETURNING fence.partition_name, fence.file_id, fence.holder_kind, fence.holder_id,
          fence.acquired_at, fence.expires_at
"""

# The fence while its lease runs, or while the queue job holding it is
# unfinished. Unlike _UPDATE_SQL, a terminal job does not free an index fence
# here: a job can turn FAILED while its worker still writes (fail_orphaned_jobs
# at startup), and only the lease is kept fresh by the holder that is actually
# running. The other way round, an expired fence held by a QUEUED or
# SERIALIZING queue job is still live, as _UPDATE_SQL keeps it: a queue job
# waiting for a worker renews nothing, and a copy that read the file meanwhile
# would copy what that job is about to replace.
_LIVE_SQL = """
SELECT partition_name, file_id, holder_kind, holder_id, acquired_at, expires_at
  FROM file_fences
 WHERE partition_name = $1 AND file_id = $2
   AND (
       expires_at > now()
       OR (holder_kind = 'index' AND EXISTS (
           SELECT 1 FROM jobs
            WHERE jobs.id = file_fences.holder_id
              AND jobs.lane IS NOT NULL
              AND jobs.status <> ALL($3::text[])
       ))
   )
"""

# Each retry means the holder released the fence between the two statements;
# a handful bounds a pathological loop without ever being reached in practice.
_ACQUIRE_ATTEMPTS = 5
# Coordinate inserts for a missing fence, where FOR UPDATE cannot lock a row.
_CREATION_LOCK_KEY = "hashtextextended(json_build_array($1::text, $2::text)::text, 876326915)"


@translates_postgres_errors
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
        take_over_finished_task: bool = True,
        _connection: asyncpg.Connection | None = None,
    ) -> FileFence:
        """Use the caller's transaction when acquiring a fence for queue admission."""
        args = (partition, file_id, kind.value, holder_id, float(ttl_seconds))
        # No status matches an empty list: an unexpired INDEX fence then stays
        # with its task whatever its jobs row says.
        finished_statuses = _TERMINAL_JOB_STATUSES if take_over_finished_task else []
        if _connection is not None:
            return await self._acquire_in_transaction(_connection, args, finished_statuses)
        async with self.pool.acquire() as connection, connection.transaction(isolation="read_committed"):
            return await self._acquire_in_transaction(connection, args, finished_statuses)

    @staticmethod
    async def try_lock_creation(connection: asyncpg.Connection, partition: str, file_id: str) -> bool:
        return await connection.fetchval(f"SELECT pg_try_advisory_xact_lock({_CREATION_LOCK_KEY})", partition, file_id)

    @staticmethod
    async def lock_creation(connection: asyncpg.Connection, partition: str, file_id: str) -> None:
        """The lock every fence acquire takes first, waited for: until commit, no new holder of the file."""
        await connection.execute(f"SELECT pg_advisory_xact_lock({_CREATION_LOCK_KEY})", partition, file_id)

    async def _acquire_in_transaction(
        self,
        connection: asyncpg.Connection,
        args: tuple[str, str, str, str, float],
        finished_statuses: list[str],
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
                granted = await connection.fetchrow(_UPDATE_SQL, *args, _TERMINAL_JOB_STATUSES, finished_statuses)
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

    async def renew(self, *, partition: str, file_id: str, holder_id: str, ttl_seconds: float) -> bool:
        renewed = await self.pool.fetchval(
            """
            UPDATE file_fences
               SET expires_at = now() + make_interval(secs => $4)
             WHERE partition_name = $1 AND file_id = $2 AND holder_id = $3
            RETURNING 1
            """,
            partition,
            file_id,
            holder_id,
            float(ttl_seconds),
        )
        return bool(renewed)

    async def renew_all(self, fences: list[tuple[str, str, str]], *, ttl_seconds: float) -> int:
        if not fences:
            return 0
        partitions, file_ids, holder_ids = (list(column) for column in zip(*fences, strict=True))
        renewed = await self.pool.fetchval(
            """
            WITH lockable AS (
                SELECT f.partition_name, f.file_id
                  FROM file_fences f
                  JOIN unnest($1::text[], $2::text[], $3::text[]) AS held(partition_name, file_id, holder_id)
                    ON f.partition_name = held.partition_name
                   AND f.file_id = held.file_id
                   AND f.holder_id = held.holder_id
                   FOR NO KEY UPDATE OF f SKIP LOCKED
            ),
            renewed AS (
                UPDATE file_fences
                   SET expires_at = now() + make_interval(secs => $4)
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
            float(ttl_seconds),
        )
        return int(renewed)

    async def release(self, *, partition: str, file_id: str, holder_id: str) -> bool:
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

    async def get_live(self, *, partition: str, file_id: str) -> FileFence | None:
        row = await self.pool.fetchrow(_LIVE_SQL, partition, file_id, _TERMINAL_JOB_STATUSES)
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
