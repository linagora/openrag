"""Cancel a partition's or a file's queue jobs inside the transaction that deletes it.

A delete calls this in its own transaction, so no job of what it deletes is
left queued once it commits: a stale queued job would otherwise be handed the
fence of a recreated partition's file, or claimed to index a deleted file
(#1604). ``PgJobRepository.cancel_partition_jobs`` uses it too.

A fixed number of statements, whatever the number of jobs: no lock per job or
per file beyond the rows themselves, which Postgres doesn't keep in its shared
lock table. A partition of tens of thousands of queued files fits in one
transaction. That is why the staged uploads are recorded for cleanup without
their keys' advisory locks: the cleanup skips a key whose lock an enqueue holds
(``PgJobRepository.claim_superseded_uploads``).

The caller holds the locks that keep new jobs out first: the partition's row
``FOR UPDATE`` for a whole partition; for one file, the partition's row
``FOR KEY SHARE``, then the fence's creation lock and the fence row, as an
enqueue takes them.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from core.models.catalog import QUEUE_CONTENT_CLAIM_TOKEN_PREFIX
from services.persistence.file_fence_repo import PgFileFenceRepository

if TYPE_CHECKING:
    import asyncpg


async def cancel_queue_jobs_on(
    connection: asyncpg.Connection, *, partition: str, file_id: str | None = None, reason: str = "deleted"
) -> int:
    """End the queued jobs ``CANCELLED`` and ask the running ones to stop; return how many.

    Each queued job ends as a single cancel ends one: its fence, quota slot and
    content claim released, its callback dropped, its earlier attempt's error
    cleared, its staged upload recorded for cleanup, and the removal of its
    chunks recorded when an attempt ran. A committed one ends ``CANCELLED`` too
    (D20): what deletes the file deletes what it wrote, and its chunks wait for
    the catalog row to go. A running job is asked to stop; it ends through its
    worker or the sweeper.
    """
    scope = "partition = $1 AND lane IS NOT NULL" + (" AND file_id = $2" if file_id is not None else "")
    in_jobs = "jobs.partition = $1 AND jobs.lane IS NOT NULL" + (
        " AND jobs.file_id = $2" if file_id is not None else ""
    )
    args: tuple[str, ...] = (partition, file_id) if file_id is not None else (partition,)
    # The users whose slots the queued jobs hold, by id, before any job row:
    # an enqueue locks its users before the jobs it supersedes, and deleting
    # a user locks its row, then its jobs' (``user_id`` is set to NULL).
    await connection.execute(
        f"""
        SELECT 1 FROM users
         WHERE id IN (
               SELECT reservation.user_id FROM file_quota_reservations reservation
                 JOIN jobs ON jobs.id = reservation.id
                WHERE {in_jobs} AND jobs.status = 'QUEUED'
         )
         ORDER BY id
           FOR UPDATE
        """,
        *args,
    )
    # The running jobs' rows by id, the order a heartbeat locks a worker's in.
    running = await connection.fetch(
        f"SELECT id, cancel_requested FROM jobs WHERE {scope} AND status = 'SERIALIZING' ORDER BY id FOR UPDATE",
        *args,
    )
    asked = [row["id"] for row in running if not row["cancel_requested"]]
    if asked:
        await connection.execute(
            "UPDATE jobs SET cancel_requested = true, updated_at = clock_timestamp() WHERE id = ANY($1::text[])",
            asked,
        )
    reason_arg = f"${len(args) + 1}::text"
    ended = await connection.fetch(
        f"""
        UPDATE jobs
           SET status = 'CANCELLED', error_code = {reason_arg}, error_reason = {reason_arg}, error = NULL,
               run_alone = false, vector_removal_pending = attempt > 0,
               payload = (payload - 'callback_token_encrypted') || '{{"callback_done": true}}',
               completed_at = clock_timestamp(), updated_at = clock_timestamp()
         WHERE id IN (SELECT id FROM jobs WHERE {scope} AND status = 'QUEUED' ORDER BY id FOR UPDATE)
        RETURNING id, object_key
        """,
        *args,
        reason,
    )
    ids = [row["id"] for row in ended]
    if ids:
        await connection.execute(
            """
            DELETE FROM file_fences
             WHERE partition_name = $1 AND holder_kind = 'index' AND holder_id = ANY($2::text[])
            """,
            partition,
            ids,
        )
        await connection.execute(
            "DELETE FROM file_content_claims WHERE claim_token = ANY($1::text[])",
            [f"{QUEUE_CONTENT_CLAIM_TOKEN_PREFIX}{job_id}" for job_id in ids],
        )
        # Their slots, in one statement whatever the number of users: the
        # users' rows are locked above, and only the reservations this deletes
        # are given back.
        await connection.execute(
            """
            WITH released AS (
                DELETE FROM file_quota_reservations WHERE id = ANY($1::text[]) RETURNING user_id
            ),
            counted AS (SELECT user_id, count(*)::integer AS slots FROM released GROUP BY user_id)
            UPDATE users SET file_count = GREATEST(users.file_count - counted.slots, 0)
              FROM counted WHERE users.id = counted.user_id
            """,
            ids,
        )
        keyed = [(row["id"], row["object_key"]) for row in ended if row["object_key"] is not None]
        if keyed:
            await connection.execute(
                """
                INSERT INTO queue_superseded_uploads (job_id, object_key)
                SELECT * FROM unnest($1::text[], $2::text[])
                ON CONFLICT (job_id) DO NOTHING
                """,
                [job_id for job_id, _ in keyed],
                [key for _, key in keyed],
            )
    return len(running) + len(ids)


async def lock_file_for_delete_on(connection: asyncpg.Connection, *, partition: str, file_id: str) -> None:
    """The locks an enqueue of the file takes, in its order, before a delete decides.

    The partition's row (``FOR KEY SHARE``), the fence's creation lock, then
    the fence: an enqueue of the file in flight commits first, and a later one
    waits for the delete. Every writer of the file's jobs and catalog row takes
    the fence first, so the delete can read the catalog row before it cancels.
    """
    await connection.execute("SELECT 1 FROM partitions WHERE partition = $1 FOR KEY SHARE", partition)
    await PgFileFenceRepository.lock_creation(connection, partition, file_id)
    await connection.execute(
        "SELECT 1 FROM file_fences WHERE partition_name = $1 AND file_id = $2 FOR UPDATE", partition, file_id
    )


async def cancel_file_queue_jobs_on(connection: asyncpg.Connection, *, partition: str, file_id: str) -> int:
    """``cancel_queue_jobs_on`` for one file being deleted, after ``lock_file_for_delete_on``."""
    await lock_file_for_delete_on(connection, partition=partition, file_id=file_id)
    return await cancel_queue_jobs_on(connection, partition=partition, file_id=file_id)


__all__ = ["cancel_file_queue_jobs_on", "cancel_queue_jobs_on", "lock_file_for_delete_on"]
