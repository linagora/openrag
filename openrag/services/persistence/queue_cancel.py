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

Then, before any file or job row, every user the delete will update or wait
on, in id order, in one pass (``lock_delete_users_on``): an account delete
holds its user's row, then deletes the memberships and sets ``user_id`` and
``created_by`` to NULL on that user's jobs and files, so a transaction that
held one of those rows and then waited on the user would deadlock with it.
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
    """End the queued jobs ``CANCELLED`` and ask the running ones to stop; return how many it did.

    Each queued job ends as a single cancel ends one: its fence, quota slot and
    content claim released, its callback dropped, its earlier attempt's error
    cleared, its staged upload recorded for cleanup, and the removal of its
    chunks recorded when an attempt ran. A committed one ends ``CANCELLED`` too:
    what deletes the file deletes what it wrote, and its chunks wait for
    the catalog row to go. A running job is asked to stop; it ends through its
    worker or the sweeper.
    """
    scope = "partition = $1 AND lane IS NOT NULL" + (" AND file_id = $2" if file_id is not None else "")
    args: tuple[str, ...] = (partition, file_id) if file_id is not None else (partition,)
    # Before any job row; again is a no-op for a caller that took them already.
    await lock_delete_users_on(connection, partition=partition, file_id=file_id)
    # The running jobs' rows by id, the order a heartbeat locks a worker's in.
    running = await connection.fetch(
        f"""
        SELECT id, cancel_requested, cancel_reason FROM jobs
         WHERE {scope} AND status = 'SERIALIZING' ORDER BY id FOR UPDATE
        """,
        *args,
    )
    asked = [row["id"] for row in running if not row["cancel_requested"]]
    # The reason goes with the request, over a user's cancel asked before:
    # once the catalog row is gone, whichever way the job ends (its settle, a
    # failure, a give-back, the sweeper's reclaim) only the row tells why.
    told = [row["id"] for row in running if not row["cancel_requested"] or row["cancel_reason"] != reason]
    if told:
        await connection.execute(
            """
            UPDATE jobs SET cancel_requested = true, cancel_reason = $2, updated_at = clock_timestamp()
             WHERE id = ANY($1::text[])
            """,
            told,
            reason,
        )
    reason_arg = f"${len(args) + 1}::text"
    ended = await connection.fetch(
        f"""
        UPDATE jobs
           SET status = 'CANCELLED', error_code = {reason_arg}, error_reason = {reason_arg}, error = NULL,
               run_alone = false, vector_removal_pending = attempt > 0,
               payload = (payload - 'callback_token_encrypted' - 'callback_url') || '{{"callback_done": true}}',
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
        await release_queue_content_claims_on(connection, ids)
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
    # The jobs this call ended or asked to stop: a running job asked before
    # (a repeated delete) isn't counted again.
    return len(asked) + len(ids)


async def release_queue_content_claims_on(connection: asyncpg.Connection, job_ids: list[str]) -> int:
    """Pass a claim to an unfinished replacement before releasing it."""
    tokens = [f"{QUEUE_CONTENT_CLAIM_TOKEN_PREFIX}{job_id}" for job_id in job_ids]
    transferred = await connection.fetchval(
        """
        WITH moved AS (
            UPDATE file_content_claims AS claim
               SET claim_token = $2 || next_job.id
              FROM jobs AS previous
              CROSS JOIN LATERAL (
                  SELECT candidate.id
                    FROM jobs AS candidate
                   WHERE candidate.partition_id = previous.partition_id
                     AND candidate.partition = previous.partition AND candidate.file_id = previous.file_id
                     AND candidate.lane IS NOT NULL AND candidate.status IN ('QUEUED', 'SERIALIZING')
                     AND candidate.payload -> 'metadata' ->> 'content_sha256'
                         = previous.payload -> 'metadata' ->> 'content_sha256'
                     AND candidate.id <> ALL($3::text[])
                   ORDER BY (candidate.status = 'SERIALIZING') DESC, candidate.created_at DESC, candidate.id DESC
                   LIMIT 1
              ) AS next_job
             WHERE claim.claim_token = $2 || previous.id AND claim.claim_token = ANY($1::text[])
               AND claim.partition_name = previous.partition AND claim.file_id = previous.file_id
               AND claim.content_sha256 = previous.payload -> 'metadata' ->> 'content_sha256'
            RETURNING 1
        )
        SELECT count(*)::integer FROM moved
        """,
        tokens,
        QUEUE_CONTENT_CLAIM_TOKEN_PREFIX,
        job_ids,
    )
    released = await connection.fetchval(
        """
        WITH removed AS (
            DELETE FROM file_content_claims WHERE claim_token = ANY($1::text[]) RETURNING 1
        )
        SELECT count(*)::integer FROM removed
        """,
        tokens,
    )
    return transferred + released


async def lock_delete_users_on(connection: asyncpg.Connection, *, partition: str, file_id: str | None = None) -> None:
    """Lock every user a delete of the partition, or of one of its files, updates or waits on.

    In id order, in one pass, before any file or job row:

    - the uploaders of the files it deletes, whose ``file_count`` it lowers;
    - the users of its queued and running jobs: an account delete sets their
      ``user_id`` to NULL, and a partition delete's cascade then waits on that
      user's membership;
    - the owners of its queued jobs' quota slots, which it gives back.

    Two passes, each in id order, could still cross with another
    transaction's; one pass over the union can't. An enqueue and a cancel
    take their users the same way, after the file's locks.

    ``FOR NO KEY UPDATE``, not ``FOR UPDATE``: it still waits for an account
    delete and for the counter and slot updates, but not for a foreign-key
    check on the user, such as a file row that takes this user as its
    uploader while the delete waits on that file's row. Every later write to
    these users in a delete is a plain ``UPDATE users``, which this lock
    already covers.
    """
    file_scope = " AND file_id = $2" if file_id is not None else ""
    job_scope = "jobs.partition = $1 AND jobs.lane IS NOT NULL" + (
        " AND jobs.file_id = $2" if file_id is not None else ""
    )
    args: tuple[str, ...] = (partition, file_id) if file_id is not None else (partition,)
    await connection.execute(
        f"""
        SELECT 1 FROM users
         WHERE id IN (
               SELECT created_by FROM files WHERE partition_name = $1{file_scope}
               UNION
               SELECT user_id FROM jobs WHERE {job_scope} AND status IN ('QUEUED', 'SERIALIZING')
               UNION
               SELECT reservation.user_id FROM file_quota_reservations reservation
                 JOIN jobs ON jobs.id = reservation.id
                WHERE {job_scope} AND jobs.status = 'QUEUED'
         )
         ORDER BY id
           FOR NO KEY UPDATE
        """,
        *args,
    )


async def lock_file_for_delete_on(connection: asyncpg.Connection, *, partition: str, file_id: str) -> bool:
    """The locks an enqueue of the file takes, in its order, before a delete decides.

    The partition's row (``FOR KEY SHARE``), the fence's creation lock, then
    the fence: an enqueue of the file in flight commits first, and a later one
    waits for the delete. Every writer of the file's jobs and catalog row takes
    the fence first, so the delete can read the catalog row before it cancels.

    ``False``, with no other lock taken, when the partition doesn't exist:
    nothing locked keeps it from being recreated meanwhile, so the caller
    must then neither cancel nor delete, or it could take the recreated
    partition's new upload or file for the deleted one's. A deleted
    partition's leftover jobs are left to the sweeper.
    """
    if not await connection.fetchval("SELECT 1 FROM partitions WHERE partition = $1 FOR KEY SHARE", partition):
        return False
    await PgFileFenceRepository.lock_creation(connection, partition, file_id)
    await connection.execute(
        "SELECT 1 FROM file_fences WHERE partition_name = $1 AND file_id = $2 FOR UPDATE", partition, file_id
    )
    return True


async def lock_job_users_on(connection: asyncpg.Connection, job_id: str) -> None:
    """Lock a queue job's users before its row, in id order, after the file's locks.

    The job's own user, which an account delete sets to NULL holding that
    user's row, and its slot's owner, whose row releasing the slot updates
    (a slot is only handed to a waiting replace of that same user). Under
    the file's locks the slot can't move to another user meanwhile.

    Every queue write takes users before job rows (``lock_delete_users_on``
    for a delete, this for a settle, a failure, a give-back, a cancel and a
    commit): a worker's heartbeat locks its job rows across files, so a
    settle that held its row and then waited on the user could close a cycle
    with a delete of another file holding that user and waiting on a row the
    heartbeat holds.

    ``FOR NO KEY UPDATE``: it waits for an account delete and for the slot
    updates, not for a foreign-key check on the user, such as a commit's
    file row that takes it as uploader.
    """
    await connection.execute(
        """
        SELECT 1 FROM users
         WHERE id IN (
               SELECT user_id FROM jobs WHERE id = $1
               UNION
               SELECT user_id FROM file_quota_reservations WHERE id = $1
         )
         ORDER BY id
           FOR NO KEY UPDATE
        """,
        job_id,
    )


__all__ = ["cancel_queue_jobs_on", "lock_delete_users_on", "lock_file_for_delete_on", "lock_job_users_on"]
