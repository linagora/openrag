"""asyncpg-backed :class:`JobRepository`.

The durable record of indexing job state. The actor bounds its own retention,
so it stops being able to answer for a task once it evicts it, and a restart
takes the rest with it. These rows are what survives both, and the queue views
union them with whatever the actor still holds: history comes from here, live
sub-state from the actor that is writing it.

Writes stay best-effort by design: a Postgres blip degrades history, it does
not fail indexing.
"""

from __future__ import annotations

import asyncio
import json
import random
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager, nullcontext
from datetime import datetime, timedelta
from typing import Any, Literal

import asyncpg
from core.indexing.file_fences import delete_in_progress, indexing_in_progress, metadata_update_in_progress
from core.models.catalog import (
    FILE_FENCE_TTL_SECONDS,
    INDEXING_CONTENT_CLAIM_TOKEN_PREFIX,
    QUEUE_CONTENT_CLAIM_TOKEN_PREFIX,
    QUEUE_LANES,
    TERMINAL_TASK_STATES,
    DocumentStatus,
    FileFenceKind,
    IndexationJob,
)
from core.models.stage_progress import (
    DurableStageProgress,
    StageEventStatus,
    StageProgressCoverage,
    StageProgressEvent,
    StageProgressEventCursor,
    StageProgressEventPage,
    StageProgressSummary,
    StageProgressWriteResult,
)
from core.models.user import FileSlotGrant
from core.observability.metric_specs import STAGE_VALUES
from core.observability.queue_metrics import (
    record_queue_job_claimed,
    record_queue_job_poisoned,
    record_queue_job_reclaimed,
    record_queue_jobs_superseded,
)
from core.ports.job_repo import (
    JobListSnapshot,
    JobRepository,
    QueueCallback,
    QueueCancelOutcome,
    QueueFailOutcome,
    QueueLaneHealth,
    QueueLaneStats,
    QueueSettleOutcome,
    QueueSweepResult,
    RayCallbackClaim,
    UnservedFailResult,
)
from core.utils.exceptions import (
    AuthError,
    ConfigError,
    ConflictError,
    FileFenceLostError,
    OpenRAGError,
    PostgresError,
    PostgresUnavailableError,
)
from core.utils.failure_kind import CANCELLED as CANCELLED_CODE
from core.utils.failure_kind import DELETED as DELETED_CODE
from core.utils.failure_kind import (
    DEPENDENCY_UNAVAILABLE,
    INTERRUPTED,
    POISON,
    UNEXPECTED,
    Failure,
    failure_for_code,
)
from core.utils.logging import get_logger
from cryptography.fernet import InvalidToken
from services.persistence.errors import session_closed, translate_postgres_error, translates_postgres_errors
from services.persistence.file_fence_repo import PgFileFenceRepository
from services.persistence.queue_callback import queue_callback_cipher
from services.persistence.queue_cancel import (
    cancel_queue_jobs_on,
    lock_file_for_delete_on,
    lock_job_users_on,
    release_queue_content_claims_on,
)
from services.persistence.queue_locks import enqueue_session_lock, lock_enqueue_on
from services.persistence.user_repo import PgUserRepository, SlotReleaseBusyError

logger = get_logger()

_COLUMNS = (
    "id, partition, file_id, filename, user_id, status, error, error_reason, degraded_stages, stage_tracking_version, "
    "created_at, updated_at, started_at, completed_at, lane, object_key, attempt, max_attempts, "
    "lease_owner, lease_expires_at, heartbeat_at, cancel_requested, available_at, priority, superseded_by, "
    "failures, first_failed_at, run_alone, error_code, claimed_at, vector_removal_pending"
)
_QUALIFIED_COLUMNS = ", ".join(f"jobs.{column}" for column in _COLUMNS.split(", "))
_TERMINAL_STATUSES = sorted(state.value for state in TERMINAL_TASK_STATES)

# SQL: the payload of a Ray task failed for want of a worker, marked as owing
# the callback its dispatch kept (record_ray_callback), if it kept one. Only the
# statements that fail such a task set it, so claim_ray_failure_callbacks never
# takes a task its own worker failed, which sent its callback itself.
_RAY_CALLBACK_DUE = """CASE WHEN payload ? 'callback_url' THEN payload || '{"callback_due": true}' ELSE payload END"""
# A Ray task's failure callback goes out within this of the failure, or never:
# later, the client has most likely stopped waiting, and a stale error would
# only mislead it. Past it, a URL and a token still kept on a settled row (an
# owed callback no one sent, or what a settle left behind) are dropped, as the
# queue drops a token its sender left after an hour.
_RAY_FAILURE_CALLBACK_MAX_AGE = timedelta(hours=1)


def _replace_behind_a_fence(job: str, terminal_statuses: str) -> str:
    """SQL: true for the queued job ``job`` a claim would refuse, its fence kept by another holder (I7).

    Shared by the claim and the lane gauges, so a job the claim skips is never
    counted as waiting for a worker. Only a replace can be queued without its
    fence (T1: a first upload takes it or is refused), so only a replace is
    looked up, one probe less per candidate. Only a certain refusal: an
    expired fence, or one whose holder ended, stays for the claim.
    ``terminal_statuses`` is the query's parameter holding the terminal statuses.
    """
    return f"""
        COALESCE(({job}.payload ->> 'replace')::boolean, false)
        AND EXISTS (
            SELECT 1 FROM file_fences f
              LEFT JOIN jobs h ON h.id = f.holder_id
             WHERE f.partition_name = {job}.partition AND f.file_id = {job}.file_id
               AND f.holder_id <> {job}.id
               AND (
                   (h.lane IS NOT NULL AND NOT (h.status = ANY({terminal_statuses}::text[])))
                   OR (
                       f.expires_at > clock_timestamp()
                       AND NOT (
                           f.holder_kind = 'index'
                           AND COALESCE(h.status = ANY({terminal_statuses}::text[]), false)
                       )
                   )
               )
        )
    """


def _partition_of_the_job_exists(job: str) -> str:
    """SQL: true while the job's partition is the one it was queued into.

    A job of a deleted (or deleted and recreated) partition stays ``QUEUED``
    until the sweeper cancels it; no claim takes it. Shared by the claim and
    the lane gauges for the same reason as :func:`_replace_behind_a_fence`.
    """
    return f"EXISTS (SELECT 1 FROM partitions p WHERE p.partition = {job}.partition AND p.id = {job}.partition_id)"


_MAX_ERROR_CHARS = 8_000
_MAX_STAGE_BATCH_EVENTS = 32
_MAX_STAGE_HISTORY_PAGE = 200
_CLAIM_CANDIDATE_WINDOW = 4
# Rows the candidate query returns: few on the first read, which usually
# suffices; more on a refill, which means other claimers took the first ones.
# The query's cost is the walk over the partitions, not the rows it returns,
# so a refill that brings more spares a claim in a burst the reads after it.
_CLAIM_FIRST_CANDIDATE_CAP = 16
_CLAIM_REFILL_CANDIDATE_CAP = 64
#: How far a staged-upload record whose key an enqueue holds goes back, so the
#: cleanup's next pass reaches the records behind it.
_BUSY_UPLOAD_KEY_DEFER_SECONDS = 30.0
# One sweeper round per cluster (IDX_03B_SPEC section 7): a transaction-level
# advisory lock, so a process that dies mid-round lets go of it at once.
_SWEEPER_LOCK_KEY = 0x0B5E_E9E7  # "openrag queue sweeper"

_STAGE_EVENT_COLUMNS = (
    "event_id, task_id, attempt, sequence, invocation_id, stage_id, stage_rank, "
    "status, occurred_at, duration_ms, failure_effect"
)
_STAGE_STATE_COLUMNS = (
    "task_id, attempt, latest_sequence, snapshot_revision, tracking_version, phase, "
    "current_stage_id, current_stage_rank, position_score, stage_started_at, current_invocation_id, "
    "current_substage_id, current_substage_label, current_substage_progress, current_substage_total, "
    "interrupted_invocation_id, persisted_through_sequence, expected_final_sequence, known_loss, known_conflict, "
    "has_open_invocation, history_truncated"
)


class _PgJobListSnapshot:
    def __init__(self, repository: PgJobRepository, connection: asyncpg.Connection) -> None:
        self._repository = repository
        self._connection = connection

    async def get_job_list_metadata_with_actor_rows(
        self,
        *,
        statuses: list[str] | None = None,
        user_id: int | None = None,
        actor_task_ids: list[str],
    ) -> tuple[int, dict[str, int], dict[str, tuple[str, str | None]]]:
        return await self._repository.get_job_list_metadata_with_actor_rows(
            statuses=statuses,
            user_id=user_id,
            actor_task_ids=actor_task_ids,
            _connection=self._connection,
        )

    async def list_task_page_by_stage_order(
        self,
        *,
        statuses: list[str] | None = None,
        user_id: int | None = None,
        actor_overlays: list[tuple[str, str | None, datetime | None]],
        offset: int = 0,
        limit: int = 50,
    ) -> list[tuple[str, IndexationJob | None]]:
        return await self._repository.list_task_page_by_stage_order(
            statuses=statuses,
            user_id=user_id,
            actor_overlays=actor_overlays,
            offset=offset,
            limit=limit,
            _connection=self._connection,
        )


@asynccontextmanager
async def _after_commit() -> AsyncIterator[list[Callable[[], None]]]:
    """The queue events of a transaction, counted once it has committed.

    Entered just outside the transaction, so it exits after the commit: a
    refusal or a rollback inside raises through it, and what was undone is
    never counted.
    """
    events: list[Callable[[], None]] = []
    yield events
    for record in events:
        record()


def _retry_backoff(failures: int) -> float:
    """``min(30 s × 2^(failures − 1), 10 min)``, ±20 %, so a failed batch's retries spread out."""
    return min(30.0 * 2 ** max(failures - 1, 0), 600.0) * random.uniform(0.8, 1.2)


def _dependency_delay(waited_seconds: float) -> float:
    """The next try of a job waiting on a dependency (section 6).

    30 s at first, then about the time already waited, at most 10 min, ±20 %:
    the delay grows with the outage, not with a counter.
    """
    return min(max(30.0, waited_seconds), 600.0) * random.uniform(0.8, 1.2)


# A cleanup record's key nobody uses: no unfinished queue job reads it, no
# catalog row was indexed by a queue job that had it, names it as its
# ``object_key``, or has it as its ``source`` under the data directory.
_UPLOAD_UNREFERENCED = """
    NOT EXISTS (
        SELECT 1 FROM jobs j
         WHERE j.object_key = {key} AND j.lane IS NOT NULL AND j.status IN ('QUEUED', 'SERIALIZING')
    )
    AND NOT EXISTS (
        SELECT 1 FROM jobs indexer
          JOIN files ON files.partition_name = indexer.partition
                    AND files.file_id = indexer.file_id
                    AND files.indexed_by_job = indexer.id
         WHERE indexer.object_key = {key} AND indexer.lane IS NOT NULL
    )
    AND NOT EXISTS (SELECT 1 FROM files WHERE file_metadata ->> 'object_key' = {key})
    AND NOT EXISTS (SELECT 1 FROM files WHERE file_metadata ->> 'source' = {prefix}::text || {key})
"""


async def drop_ray_callbacks_on_conn(
    conn: asyncpg.Connection | asyncpg.Pool, partition: str, file_id: str | None = None
) -> int:
    """``JobRepository.drop_ray_callbacks_for`` on *conn*.

    A partition delete runs it on the connection holding the partition's
    operation lock: another from the pool, while that one is held, could wait
    for ever.
    """
    dropped = await conn.fetch(
        """
        UPDATE jobs
           SET payload = payload - ARRAY['callback_url', 'callback_token_encrypted',
                                         'callback_metadata', 'callback_due']
         WHERE partition = $1 AND ($2::text IS NULL OR file_id = $2)
           AND lane IS NULL
           AND payload ?| ARRAY['callback_url', 'callback_token_encrypted',
                                'callback_metadata', 'callback_due']
        RETURNING 1
        """,
        partition,
        file_id,
    )
    return len(dropped)


#: The fewest pool connections a queue worker's vector write guard works with:
#: one held by each write, and one left for the worker's claims and reports.
MIN_VECTOR_WRITE_POOL_SIZE = 2


@translates_postgres_errors
class PgJobRepository(JobRepository):
    """Store one row per indexing task, keyed by task id."""

    def __init__(
        self,
        pool_getter: Callable[[], asyncpg.Pool],
        *,
        max_unfinished_per_user: int | None = None,
        max_unfinished_per_partition: int | None = None,
        dependency_retry_budget_seconds: float = 24 * 60 * 60,
    ) -> None:
        if dependency_retry_budget_seconds <= 0:
            raise ValueError("The dependency retry budget must be positive.")
        self._pool_getter = pool_getter
        self._vector_write_slots: asyncio.Semaphore | None = None
        self._max_unfinished_per_partition = max_unfinished_per_partition
        self._max_unfinished_per_user = max_unfinished_per_user
        self._dependency_retry_budget_seconds = float(dependency_retry_budget_seconds)
        self._user_repo = PgUserRepository(pool_getter)
        self._file_fence_repo = PgFileFenceRepository(pool_getter)
        # Where this process's next sweep resumes its scans of expired leases,
        # orphans, leftover holds and abandoned Ray tasks: past the jobs it last looked at, so busy
        # ones can't hold back the rest. ``None`` scans from the start, with no
        # bound: an id is any text, the empty string included.
        self._expired_cursor: tuple[datetime, str] | None = None
        self._orphan_cursor: str | None = None
        self._leftover_cursor: str | None = None
        self._abandoned_ray_cursor: str | None = None

    @property
    def pool(self) -> asyncpg.Pool:
        return self._pool_getter()

    @asynccontextmanager
    async def upload_release(self, *, job_id: str, object_key: str | None) -> AsyncIterator[bool]:
        if object_key is None:
            yield True
            return
        async with self.pool.acquire() as connection, connection.transaction():
            # The key's lock, as an enqueue of the key takes it: held through
            # the caller's deletion, so no job adopts the key meanwhile.
            await connection.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", f"indexing-upload-key:{object_key}"
            )
            shared = await connection.fetchval(
                """
                SELECT EXISTS (
                    SELECT 1 FROM jobs
                     WHERE object_key = $1 AND id <> $2
                       AND lane IS NOT NULL AND status IN ('QUEUED', 'SERIALIZING')
                )
                """,
                object_key,
                job_id,
            )
            yield not shared

    @asynccontextmanager
    async def task_list_snapshot(self) -> AsyncIterator[JobListSnapshot]:
        """Keep task-list metadata and page reads on one repeatable-read snapshot."""
        async with self.pool.acquire() as connection:
            async with connection.transaction(isolation="repeatable_read"):
                yield _PgJobListSnapshot(self, connection)

    @staticmethod
    def _row_to_job(row: asyncpg.Record) -> IndexationJob:
        return IndexationJob(**dict(row))

    async def _lock_queue_limits(
        self, conn: asyncpg.Connection, partition: str, user_id: int, default_user_limit: int | None
    ) -> int | None:
        # Count in a separate statement after each lock so READ COMMITTED
        # sees the previous submitter's commit. Always lock partition first.
        if self._max_unfinished_per_partition is not None:
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext('openrag.indexing.enqueue.partition'), hashtext($1))", partition
            )
        override = await conn.fetchval("SELECT unfinished_jobs_limit FROM users WHERE id = $1", user_id)
        user_limit = default_user_limit if override is None else override
        if user_limit is None or user_limit < 0:
            return None
        await conn.execute(
            "SELECT pg_advisory_xact_lock(hashtext('openrag.indexing.enqueue.user'), $1::integer)", user_id
        )
        return user_limit

    async def _check_queue_limits(
        self, conn: asyncpg.Connection, partition: str, user_id: int, user_limit: int | None, *, incoming: int
    ) -> None:
        if self._max_unfinished_per_partition is not None:
            count = await conn.fetchval(
                "SELECT count(*) FROM jobs WHERE partition = $1 AND lane IS NOT NULL AND status IN ('QUEUED', 'SERIALIZING')",
                partition,
            )
            if count + incoming > self._max_unfinished_per_partition:
                raise self._queue_limit_error("partition")

        if user_limit is None:
            return
        count = await conn.fetchval(
            "SELECT count(*) FROM jobs WHERE user_id = $1 AND lane IS NOT NULL AND status IN ('QUEUED', 'SERIALIZING')",
            user_id,
        )
        if count + incoming > user_limit:
            raise self._queue_limit_error("user")

    @staticmethod
    def _queue_limit_error(scope: str) -> OpenRAGError:
        return OpenRAGError(
            f"The {scope} has reached its unfinished indexing job limit.",
            code="INDEXING_QUEUE_LIMIT_REACHED",
            status_code=429,
            retry_after=60,
            limit=scope,
        )

    @asynccontextmanager
    async def queue_admission(self, job_id: str) -> AsyncIterator[asyncpg.Connection]:
        async with self.pool.acquire() as conn, enqueue_session_lock(conn, job_id):
            yield conn

    async def enqueue(
        self,
        job: IndexationJob,
        *,
        default_quota: int,
        max_unfinished_per_user: int | None = None,
        replace: bool = False,
        callback_token: str | None = None,
        _connection: asyncpg.Connection | None = None,
    ) -> IndexationJob:
        """Admit a prepared indexing submission in one Postgres transaction."""
        if job.status != DocumentStatus.QUEUED or not job.lane or not job.file_id or not job.object_key:
            raise ValueError("Enqueue requires a queued job with a lane, file ID, and object key.")
        if job.user_id is None:
            raise ValueError("Enqueue requires a submitting user.")
        if max_unfinished_per_user is None:
            max_unfinished_per_user = self._max_unfinished_per_user
        if max_unfinished_per_user is not None and max_unfinished_per_user < 1:
            raise ValueError("The unfinished-job limit must be positive.")

        payload = job.payload or {}
        reserved_keys = {"callback_token", "callback_token_encrypted", "callback_done", "replace"}
        if reserved_keys.intersection(payload):
            raise ValueError("Pass the callback token and replace flag as enqueue arguments.")
        # Compare the same JSON representation that asyncpg reads back.
        payload = json.loads(json.dumps({**payload, "replace": replace}, allow_nan=False))
        cipher = queue_callback_cipher() if callback_token is not None else None

        async with (
            nullcontext(_connection) if _connection is not None else self.pool.acquire() as conn,
            _after_commit() as events,
            conn.transaction(isolation="read_committed"),
        ):
            # Serialize retries for this job ID, including unlimited users for
            # whom quota admission doesn't take a users-row lock.
            await lock_enqueue_on(conn, job.id)
            row = await conn.fetchrow(
                f"""
                SELECT {_COLUMNS}, payload,
                       payload - 'callback_token_encrypted' - 'callback_done' = $2::jsonb AS same_payload
                FROM jobs WHERE id = $1
                """,
                job.id,
                payload,
            )
            if row is not None:
                existing = self._row_to_job(row)
                stored = existing.payload or {}
                encrypted = stored.get("callback_token_encrypted")
                # Once no callback is left to send (``callback_done``), the
                # server has dropped the token: the retry gets the job's
                # record whatever token it carries.
                same_token = bool(stored.get("callback_done")) or (encrypted is None and callback_token is None)
                if encrypted is not None and cipher is not None:
                    try:
                        same_token = cipher.decrypt(encrypted.encode()).decode() == callback_token
                    except InvalidToken:
                        same_token = False
                if (
                    existing.partition == job.partition
                    and existing.file_id == job.file_id
                    and existing.user_id == job.user_id
                    and existing.filename == job.filename
                    and existing.object_key == job.object_key
                    and existing.lane == job.lane
                    and existing.max_attempts == job.max_attempts
                    and existing.priority == job.priority
                    and row["same_payload"]
                    and same_token
                ):
                    return existing.model_copy(update={"payload": None})
                raise ConflictError("The job ID belongs to a different submission.", code="INDEXING_JOB_ID_CONFLICT")

            # Held until commit: a partition delete waits for this enqueue, and
            # one that committed while this waited leaves no row, so the
            # enqueue can't carry on into a partition recreated after it.
            partition_id = await conn.fetchval(
                "SELECT id FROM partitions WHERE partition = $1 FOR KEY SHARE",
                job.partition,
            )
            if partition_id is None:
                raise OpenRAGError(
                    "The requested partition does not exist.",
                    code="PARTITION_NOT_FOUND",
                    status_code=404,
                )

            user_limit = await self._lock_queue_limits(conn, job.partition, job.user_id, max_unfinished_per_user)
            if not replace:
                await self._check_queue_limits(conn, job.partition, job.user_id, user_limit, incoming=1)

            fence = await self._file_fence_repo.acquire(
                partition=job.partition,
                file_id=job.file_id,
                kind=FileFenceKind.INDEX,
                holder_id=job.id,
                ttl_seconds=FILE_FENCE_TTL_SECONDS,
                _connection=conn,
            )
            if fence.holder_id != job.id and not (replace and fence.kind is FileFenceKind.INDEX):
                codes = {
                    FileFenceKind.INDEX: "DOCUMENT_INDEXING_IN_PROGRESS",
                    FileFenceKind.DELETE: "DOCUMENT_DELETE_IN_PROGRESS",
                    FileFenceKind.METADATA: "DOCUMENT_METADATA_UPDATE_IN_PROGRESS",
                }
                extra = {"existing_task_id": fence.holder_id} if fence.kind is FileFenceKind.INDEX else {}
                raise ConflictError("Another operation holds the file fence.", code=codes[fence.kind], **extra)

            digest = (payload.get("metadata") or {}).get("content_sha256")
            if replace and digest:
                await self._reject_duplicate_replacement(conn, job, payload, digest, callback_token, partition_id)

            # The cleanup sweep deletes a recorded key once no unfinished job
            # has it, and it can't see a job still being enqueued. So this
            # enqueue holds the key's lock until it commits, and the sweep skips
            # a key whose lock is held; a supersession or a single cancel that
            # records a key holds it too, so whichever commits second sees the
            # other. A delete's cancel records its jobs' keys without the locks
            # (one per job would fill Postgres's lock table): the sweep's skip
            # and this enqueue's record check cover it. A replace locks the keys of the jobs it may supersede too,
            # with its own, sorted: the file's unfinished jobs, since a running
            # one can be requeued before the supersede. The file's fence, held
            # above, keeps any new job of the file out until this commits.
            object_keys = {job.object_key}
            if replace:
                object_keys.update(
                    row["object_key"]
                    for row in await conn.fetch(
                        """
                        SELECT object_key FROM jobs
                         WHERE partition = $1 AND file_id = $2 AND lane IS NOT NULL
                           AND status IN ('QUEUED', 'SERIALIZING') AND object_key IS NOT NULL
                        """,
                        job.partition,
                        job.file_id,
                    )
                )
            for object_key in sorted(object_keys):
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", f"indexing-upload-key:{object_key}"
                )

            # Retention can purge a job while its catalog commit still identifies
            # the file. Reusing its ID would skip indexing the new upload:
            # an attempt that finds its job's commit takes the file as indexed.
            if await self._committed_by(conn, job.partition, job.file_id, job.id):
                raise ConflictError("The file still refers to this job ID.", code="INDEXING_JOB_ID_CONFLICT")

            # A cleanup record outlives its job's purge while another job still
            # reads its key, and keeps one key per job ID: a new job reusing
            # that ID would have its own key dropped by a later cancel.
            if await conn.fetchval("SELECT EXISTS (SELECT 1 FROM queue_superseded_uploads WHERE job_id = $1)", job.id):
                raise ConflictError("The job ID still has an upload awaiting cleanup.", code="INDEXING_JOB_ID_CONFLICT")

            # Upload keys identify a single staged revision. A different job
            # cannot adopt a key that has already been handed off for deletion.
            if await conn.fetchval(
                "SELECT EXISTS (SELECT 1 FROM queue_superseded_uploads WHERE object_key = $1)", job.object_key
            ):
                raise ConflictError(
                    "The staged upload has been superseded. Submit a new upload.",
                    code="INDEXING_UPLOAD_CLEANUP_PENDING",
                )

            if replace:
                file_exists = await conn.fetchval(
                    "SELECT EXISTS (SELECT 1 FROM files WHERE partition_name = $1 AND file_id = $2)",
                    job.partition,
                    job.file_id,
                )
                await self._user_repo.lock_replacement_quota_users(
                    conn, job.partition, job.file_id, job.user_id, default_quota, file_exists=file_exists
                )

            if not replace:
                # Match account deletion: lock the user before its reservation.
                await conn.execute("SELECT id FROM users WHERE id = $1 FOR NO KEY UPDATE", job.user_id)

            # The upload route can already own this slot. Do not charge
            # twice or attach a different user's reservation to the job.
            slot_owner = await conn.fetchval(
                "SELECT user_id FROM file_quota_reservations WHERE id = $1 FOR UPDATE", job.id
            )
            if slot_owner is not None and (slot_owner != job.user_id or replace):
                raise ConflictError("The job ID already has a reservation.", code="INDEXING_JOB_ID_CONFLICT")
            if not replace and slot_owner is None:
                grant = await self._user_repo.try_reserve_file_slot(
                    job.user_id, job.id, default_quota=default_quota, _connection=conn
                )
                if grant is FileSlotGrant.DENIED:
                    raise AuthError("The user has reached their file quota.", code="FILE_QUOTA_EXCEEDED")

            if cipher is not None and callback_token is not None:
                payload["callback_token_encrypted"] = cipher.encrypt(callback_token.encode()).decode()
            row = await conn.fetchrow(
                f"""
                INSERT INTO jobs (id, partition, file_id, filename, user_id, status, lane, payload, object_key,
                                  max_attempts, priority, created_at, partition_id)
                VALUES ($1, $2, $3, $4, $5, 'QUEUED', $6, $7, $8, $9, $10, clock_timestamp(), $11)
                RETURNING {_COLUMNS}, payload
                """,
                job.id,
                job.partition,
                job.file_id,
                job.filename,
                job.user_id,
                job.lane,
                payload,
                job.object_key,
                job.max_attempts,
                job.priority,
                partition_id,
            )
            if replace:
                # A replace supersedes the file's older queued jobs:
                # ``superseded`` in ``error_code``, and in ``error_reason`` for
                # admin views that read it. Nothing keys on either:
                # ``superseded_by`` marks a superseded job. One that already ran
                # records its chunk removal, as every other end does.
                # A committed job (``files.indexed_by_job`` is its id) back in
                # QUEUED to finish what follows its commit is not superseded:
                # it can only end COMPLETED (IDX_03B_SPEC I8, P10). It keeps
                # the fence, and this replace gets it when that job ends. A
                # superseded job never sends its callback: its token goes in
                # the same statement and ``callback_done`` records that, so a
                # retry of it still gets its record. The rest of its payload
                # stays.
                superseded = await conn.fetch(
                    """
                    UPDATE jobs
                       SET status = 'CANCELLED', error_reason = 'superseded', error_code = 'superseded', error = NULL,
                           superseded_by = $3, run_alone = false, vector_removal_pending = attempt > 0,
                           payload = (payload - 'callback_token_encrypted') || '{"callback_done": true}',
                           completed_at = clock_timestamp(), updated_at = clock_timestamp()
                     WHERE partition = $1 AND file_id = $2 AND lane IS NOT NULL
                       AND status = 'QUEUED' AND id <> $3
                       AND NOT EXISTS (
                           SELECT 1 FROM files
                            WHERE files.partition_name = jobs.partition AND files.file_id = jobs.file_id
                              AND files.indexed_by_job = jobs.id
                       )
                    RETURNING id
                    """,
                    job.partition,
                    job.file_id,
                    job.id,
                )
                # The new row is already counted. Only rows actually superseded
                # free capacity, and only for their own uploader. A refusal
                # rolls back both the insert and the supersession.
                await self._check_queue_limits(conn, job.partition, job.user_id, user_limit, incoming=0)
                superseded_ids = [old_job["id"] for old_job in superseded]
                events.append(lambda: record_queue_jobs_superseded(len(superseded_ids)))
                if superseded_ids:
                    await release_queue_content_claims_on(conn, superseded_ids)
                    await conn.execute(
                        """
                        INSERT INTO queue_superseded_uploads (job_id, object_key)
                        SELECT id, object_key FROM jobs
                         WHERE id = ANY($1::text[]) AND object_key IS NOT NULL AND object_key <> $2
                        ON CONFLICT (job_id) DO NOTHING
                        """,
                        superseded_ids,
                        job.object_key,
                    )
                shared_existing_slot = await conn.fetchval(
                    """
                    SELECT EXISTS (
                        SELECT 1 FROM jobs charged_job
                        JOIN file_quota_reservations reservation ON reservation.id = charged_job.id
                        WHERE charged_job.partition = $1 AND charged_job.file_id = $2
                          AND charged_job.lane IS NOT NULL AND reservation.user_id = $3
                    )
                    """,
                    job.partition,
                    job.file_id,
                    job.user_id,
                )
                if not superseded_ids and not file_exists and not shared_existing_slot:
                    grant = await self._user_repo.try_reserve_file_slot(
                        job.user_id, job.id, default_quota=default_quota, _connection=conn
                    )
                    if grant is FileSlotGrant.DENIED:
                        raise AuthError("The user has reached their file quota.", code="FILE_QUOTA_EXCEEDED")
                if superseded_ids:
                    await conn.execute(
                        """
                        UPDATE file_fences SET holder_id = $3
                         WHERE partition_name = $1 AND file_id = $2
                           AND holder_kind = 'index' AND holder_id = ANY($4::text[])
                        """,
                        job.partition,
                        job.file_id,
                        job.id,
                        superseded_ids,
                    )
                    grant = await self._user_repo.transfer_replacement_file_slot(
                        conn,
                        superseded_ids,
                        job.id,
                        job.user_id,
                        default_quota,
                        file_exists=file_exists,
                        shared_existing_slot=shared_existing_slot,
                    )
                    if grant is FileSlotGrant.DENIED:
                        raise AuthError("The user has reached their file quota.", code="FILE_QUOTA_EXCEEDED")
            # A waiting replacement can share a running predecessor's
            # same-file claim. Settlement transfers it before deleting it.
            if digest and not await conn.fetchval(
                """
                SELECT 1 FROM file_content_claims AS claim
                 WHERE claim.partition_name = $1 AND claim.file_id = $2 AND claim.content_sha256 = $3
                   AND (claim.claim_token = $4 OR ($5 AND EXISTS (
                       SELECT 1 FROM jobs AS holder
                        WHERE claim.claim_token = $6 || holder.id AND holder.partition_id = $7
                          AND holder.partition = $1 AND holder.file_id = $2 AND holder.lane IS NOT NULL
                          AND holder.status IN ('QUEUED', 'SERIALIZING')
                          AND holder.payload -> 'metadata' ->> 'content_sha256' = $3
                   ))) FOR UPDATE OF claim
                """,
                job.partition,
                job.file_id,
                digest,
                f"{QUEUE_CONTENT_CLAIM_TOKEN_PREFIX}{job.id}",
                replace,
                QUEUE_CONTENT_CLAIM_TOKEN_PREFIX,
                partition_id,
            ):
                raise ConflictError(
                    "Content is already claimed.", code="DOCUMENT_CONTENT_EXISTS", existing_file_id=job.file_id
                )
            return self._row_to_job(row).model_copy(update={"payload": None})

    async def _reject_duplicate_replacement(
        self,
        conn: asyncpg.Connection,
        job: IndexationJob,
        payload: dict,
        digest: str,
        callback_token: str | None,
        partition_id: int,
    ) -> None:
        # The file fence serializes admissions. Ignore fields generated for
        # this upload rather than supplied as document metadata.
        rows = await conn.fetch(
            """
            SELECT id, payload FROM jobs
            WHERE partition = $1 AND file_id = $2 AND lane IS NOT NULL
              AND partition_id = $9
              AND status IN ('QUEUED', 'SERIALIZING')
              AND payload -> 'metadata' ->> 'content_sha256' = $3
              AND (payload -> 'metadata') - 'source' - 'object_key' = $4::jsonb
              AND COALESCE(payload -> 'workspace_ids', 'null'::jsonb) = COALESCE($5::jsonb, 'null'::jsonb)
              AND COALESCE(payload -> 'callback_url', 'null'::jsonb) = COALESCE($6::jsonb, 'null'::jsonb)
              AND COALESCE(payload -> 'indexation_config', 'null'::jsonb) = COALESCE($7::jsonb, 'null'::jsonb)
              AND COALESCE(payload -> 'embedder_name', 'null'::jsonb) = COALESCE($8::jsonb, 'null'::jsonb)
            ORDER BY created_at DESC, id DESC
            """,
            job.partition,
            job.file_id,
            digest,
            {key: value for key, value in payload["metadata"].items() if key not in {"source", "object_key"}},
            payload.get("workspace_ids"),
            payload.get("callback_url"),
            payload.get("indexation_config"),
            payload.get("embedder_name"),
            partition_id,
        )
        for candidate in rows:
            previous = candidate["payload"]
            encrypted = previous.get("callback_token_encrypted")
            if previous.get("callback_done"):
                continue
            if encrypted is None:
                same_token = callback_token is None
            elif callback_token is None:
                same_token = False
            else:
                try:
                    same_token = queue_callback_cipher().decrypt(encrypted.encode()).decode() == callback_token
                except InvalidToken:
                    same_token = False
            if same_token:
                raise indexing_in_progress(job.file_id, job.partition, candidate["id"])

    async def claim_jobs(
        self, *, lanes: Sequence[str], limit: int, owner: str, lease_seconds: int
    ) -> list[IndexationJob]:
        """Claim due jobs in IDX_03B_SPEC I7's order, by partition (P7).

        Per priority: the partition with the fewest running jobs in the lane
        first, counting the ones this claim already took (``running + rn - 1``);
        then a partition this claim has not picked yet (``rn > 1``); then the
        partition's turn, its last claim in the lane or, never claimed, its
        oldest queued job; then the oldest job. Who uploaded a job plays no
        part.

        A solo job (``run_alone``, T2) keeps its place in that order. When it is
        next, a worker with jobs running (counted from its own rows, not from
        what it says) claims nothing more, and a worker with none claims it
        alone. A worker running a solo job claims nothing. The claim never sets
        ``run_alone``: only a shared crash (T8) or a shared whole-file timeout
        (P6) does.
        """
        if lease_seconds <= 0:
            raise ValueError("Queue claim lease_seconds must be positive.")
        if limit <= 0 or not lanes:
            return []
        # Each statement needs a fresh snapshot: the holder re-check, the fence
        # existence check after the creation lock, the refill's running counts.
        async with (
            self.pool.acquire() as connection,
            _after_commit() as events,
            connection.transaction(isolation="read_committed"),
        ):
            await connection.execute("SET LOCAL jit = off")
            own = await connection.fetchrow(
                """
                SELECT count(*)::integer AS running, COALESCE(bool_or(run_alone), false) AS solo
                  FROM jobs
                 WHERE lease_owner = $1 AND status = 'SERIALIZING' AND lane IS NOT NULL
                """,
                owner,
            )
            if own["solo"]:
                return []
            worker_running = own["running"]
            claimed: list[IndexationJob] = []
            selected_counts: dict[tuple[str, str], int] = {}
            selected_ids: set[str] = set()
            partition_lock_results: dict[str, bool] = {}
            candidate_window = max(limit, _CLAIM_CANDIDATE_WINDOW)
            # The partitions with queued jobs in each lane, walked one index
            # probe at a time (ix_jobs_queue_partition_claim), then each one's
            # next jobs, its running count and its turn.
            candidate_sql = (
                """
                    WITH RECURSIVE requested_lanes AS MATERIALIZED (
                        SELECT DISTINCT lane FROM unnest($1::text[]) AS requested(lane)
                    ),
                    queued_partitions(lane, partition) AS (
                        SELECT requested.lane, first_partition.partition
                          FROM requested_lanes requested
                         CROSS JOIN LATERAL (
                               SELECT j.partition
                                 FROM jobs j
                                WHERE j.status = 'QUEUED' AND j.lane = requested.lane
                                ORDER BY j.partition
                                LIMIT 1
                           ) first_partition
                        UNION ALL
                        SELECT queued_partitions.lane, next_partition.partition
                          FROM queued_partitions
                         CROSS JOIN LATERAL (
                               SELECT j.partition
                                 FROM jobs j
                                WHERE j.status = 'QUEUED' AND j.lane = queued_partitions.lane
                                  AND j.partition > queued_partitions.partition
                                ORDER BY j.partition
                                LIMIT 1
                           ) next_partition
                    ),
                    -- Once per partition, not per candidate: its running jobs
                    -- in the lane and its last claim there (ix_jobs_queue_
                    -- running_partition, ix_jobs_queue_partition_turn).
                    partition_state AS MATERIALIZED (
                        SELECT queued_partitions.lane, queued_partitions.partition,
                               (
                                   SELECT count(*)::integer
                                     FROM jobs r
                                    WHERE r.status = 'SERIALIZING' AND r.lane = queued_partitions.lane
                                      AND r.partition = queued_partitions.partition
                                      AND r.lease_expires_at > clock_timestamp()
                                      AND NOT (r.id = ANY($3::text[]))
                               ) AS running,
                               (
                                   SELECT t.claimed_at
                                     FROM jobs t
                                    WHERE t.lane = queued_partitions.lane
                                      AND t.partition = queued_partitions.partition
                                      AND t.claimed_at IS NOT NULL
                                    ORDER BY t.claimed_at DESC
                                    LIMIT 1
                               ) AS last_claim
                          FROM queued_partitions
                         -- A partition this claim found locked (a delete) stays
                         -- locked until it ends: not read again by its refills.
                         WHERE NOT (queued_partitions.partition = ANY($7::varchar[]))
                    )
                    , candidates AS (
                    SELECT state.lane, candidate.id, candidate.partition, candidate.file_id,
                           candidate.priority, candidate.created_at, candidate.run_alone, state.running,
                           row_number() OVER (
                               PARTITION BY state.lane, state.partition
                               ORDER BY candidate.priority DESC, candidate.created_at, candidate.id
                           ) AS rn,
                           -- A partition never claimed in the lane counts its
                           -- turn from its oldest queued job: its first
                           -- candidate, read from the claim index.
                           COALESCE(
                               state.last_claim,
                               first_value(candidate.created_at) OVER (
                                   PARTITION BY state.lane, state.partition
                                   ORDER BY candidate.priority DESC, candidate.created_at, candidate.id
                               )
                           ) AS turn
                      FROM partition_state state
                     CROSS JOIN LATERAL (
                           SELECT j.id, j.partition, j.file_id, j.priority, j.created_at, j.run_alone
                             FROM jobs j
                            WHERE j.status = 'QUEUED' AND j.lane = state.lane
                              AND j.partition = state.partition AND j.available_at <= now()
                              AND NOT j.cancel_requested
                              AND """
                + _partition_of_the_job_exists("j")
                + """
                              AND NOT (j.id = ANY($4::text[]))
                              -- Claimable only (I7): not a job whose fence
                              -- another holder keeps, as the claim statement
                              -- would refuse it. Left in, such jobs would fill
                              -- the window and push the claimable ones behind
                              -- them out of every read.
                              AND NOT ("""
                + _replace_behind_a_fence("j", "$6")
                + """)
                            ORDER BY j.priority DESC, j.created_at, j.id
                            LIMIT $2
                       ) candidate
                    )
                    -- I7's order, so only the best few rows leave the server:
                    -- the claim walks them, and asks again past the ones it
                    -- tried if they all fail.
                    SELECT lane, id, partition, file_id, priority, created_at, run_alone, running, turn
                      FROM candidates
                     ORDER BY priority DESC, running + rn - 1, rn > 1, turn, created_at, id
                     LIMIT $5
            """
            )
            claim_sql = """
                WITH fence_lock AS MATERIALIZED (
                    SELECT holder_id, holder_kind, expires_at <= clock_timestamp() AS expired
                      FROM file_fences
                     WHERE partition_name = $3 AND file_id = $4
                     FOR UPDATE SKIP LOCKED
                ),
                candidate_lock AS MATERIALIZED (
                    SELECT j.id
                      FROM jobs j
                     WHERE j.id = $1 AND j.status = 'QUEUED' AND j.lane = ANY($2::text[])
                       AND j.available_at <= now() AND NOT j.cancel_requested
                       AND j.partition = $3 AND j.file_id = $4
                       AND EXISTS (
                           SELECT 1 FROM partitions p
                            WHERE p.partition = j.partition
                              AND p.id = j.partition_id
                       )
                       AND EXISTS (SELECT 1 FROM fence_lock)
                     FOR UPDATE OF j SKIP LOCKED
                ),
                holder AS MATERIALIZED (
                    SELECT old.id, old.status, old.lane
                      FROM fence_lock fence
                      JOIN jobs old ON old.id = fence.holder_id
                     WHERE fence.holder_id <> $1
                       AND EXISTS (SELECT 1 FROM candidate_lock)
                ),
                eligible AS MATERIALIZED (
                    SELECT candidate.id
                      FROM candidate_lock candidate
                      CROSS JOIN fence_lock fence
                      LEFT JOIN holder old ON TRUE
                     WHERE fence.holder_id = candidate.id
                        OR (fence.holder_kind = 'index' AND old.status = ANY($5::text[]))
                       OR (fence.expired AND old.id IS NOT NULL AND NOT (
                            old.lane IS NOT NULL AND old.status <> ALL($5::text[])
                        ))
                       OR (fence.expired AND old.id IS NULL AND $8::boolean)
                ),
                grant_time AS MATERIALIZED (
                    SELECT clock_timestamp() AS granted_at
                     WHERE EXISTS (SELECT 1 FROM eligible)
                ),
                claimed AS (
                    UPDATE jobs j
                       SET attempt = j.attempt + 1, status = 'SERIALIZING', lease_owner = $6,
                           claimed_at = grant_time.granted_at,
                           lease_expires_at = grant_time.granted_at + make_interval(secs => $7),
                           heartbeat_at = grant_time.granted_at,
                           started_at = COALESCE(j.started_at, grant_time.granted_at),
                           updated_at = grant_time.granted_at
                      FROM eligible, grant_time
                     WHERE j.id = eligible.id AND j.status = 'QUEUED'
                    RETURNING j.*
                ),
                fence_update AS (
                    UPDATE file_fences f
                       SET holder_kind = 'index', holder_id = claimed.id,
                           acquired_at = claimed.heartbeat_at, expires_at = claimed.lease_expires_at
                      FROM claimed
                     WHERE f.partition_name = claimed.partition AND f.file_id = claimed.file_id
                    RETURNING f.holder_id
                ),
                outcome AS MATERIALIZED (
                    SELECT (SELECT count(*)::integer FROM fence_lock) AS fence_locked,
                           (SELECT holder_id FROM fence_lock LIMIT 1) AS fence_holder_id,
                           (SELECT expired FROM fence_lock LIMIT 1) AS fence_expired,
                           EXISTS (
                               SELECT 1 FROM file_fences WHERE partition_name = $3 AND file_id = $4
                           ) AS fence_exists,
                           (SELECT count(*)::integer FROM candidate_lock) AS job_locked,
                           (SELECT count(*)::integer FROM fence_update) AS fence_updates
                )
                SELECT claimed.*, outcome.fence_locked, outcome.fence_holder_id, outcome.fence_expired, outcome.fence_exists,
                       outcome.job_locked, outcome.fence_updates
                  FROM (VALUES (1)) AS one(row_id)
                  LEFT JOIN claimed ON TRUE
                  CROSS JOIN outcome
            """

            tried_ids: set[str] = set()
            fetch_cap = max(4 * limit, _CLAIM_FIRST_CANDIDATE_CAP)

            async def fetch_candidates() -> list[asyncpg.Record]:
                return await connection.fetch(
                    candidate_sql,
                    list(lanes),
                    candidate_window,
                    list(selected_ids),
                    list(tried_ids),
                    fetch_cap,
                    _TERMINAL_STATUSES,
                    [name for name, locked in partition_lock_results.items() if not locked],
                )

            async def claim_candidate(candidate: asyncpg.Record) -> IndexationJob | None:
                args = (
                    candidate["id"],
                    list(lanes),
                    candidate["partition"],
                    candidate["file_id"],
                    _TERMINAL_STATUSES,
                    owner,
                    lease_seconds,
                    False,
                )
                result = await connection.fetchrow(claim_sql, *args)
                if (
                    result["id"] is None
                    and result["fence_expired"]
                    and result["fence_holder_id"] not in {None, candidate["id"]}
                ):
                    # $8 only says whether an expired fence's holder is gone.
                    holder_exists = await connection.fetchval(
                        "SELECT EXISTS (SELECT 1 FROM jobs WHERE id = $1)", result["fence_holder_id"]
                    )
                    result = await connection.fetchrow(claim_sql, *args[:-1], not holder_exists)
                inserted_fence = False
                if result["id"] is None and not result["fence_locked"] and not result["fence_exists"]:
                    partition, file_id = candidate["partition"], candidate["file_id"]
                    if not await self._file_fence_repo.try_lock_creation(connection, partition, file_id):
                        return None
                    if not await connection.fetchval(
                        "SELECT EXISTS (SELECT 1 FROM file_fences WHERE partition_name = $1 AND file_id = $2)",
                        partition,
                        file_id,
                    ):
                        inserted = await connection.fetchrow(
                            """
                            INSERT INTO file_fences (partition_name, file_id, holder_kind, holder_id, expires_at)
                            VALUES ($1, $2, 'index', $3, clock_timestamp() + make_interval(secs => $4))
                            ON CONFLICT (partition_name, file_id) DO NOTHING
                            RETURNING holder_id
                            """,
                            partition,
                            file_id,
                            candidate["id"],
                            lease_seconds,
                        )
                        inserted_fence = inserted is not None
                    if not inserted_fence:
                        return None
                    result = await connection.fetchrow(claim_sql, *args)

                if result["id"] is None:
                    if inserted_fence:
                        await connection.execute(
                            "DELETE FROM file_fences WHERE partition_name = $1 AND file_id = $2 AND holder_id = $3",
                            candidate["partition"],
                            candidate["file_id"],
                            candidate["id"],
                        )
                    return None
                if result["fence_updates"] != 1:
                    raise RuntimeError(f"Claimed job {result['id']} without updating its file fence")
                return self._row_to_job(result)

            candidates_by_group: dict[tuple[str, str], list[asyncpg.Record]] = {}
            running_counts: dict[tuple[str, str], int] = {}
            turns: dict[tuple[str, str], datetime] = {}

            async def load_candidates() -> bool:
                """The next best candidates past those tried; whether more may exist."""
                rows = await fetch_candidates()
                candidates_by_group.clear()
                for row in rows:
                    group = (row["lane"], row["partition"])
                    candidates_by_group.setdefault(group, []).append(row)
                    running_counts[group] = row["running"]
                    turns[group] = row["turn"]
                # Partition deletion locks the partition before cascading to
                # file fences. Take the same first lock without waiting before
                # touching a fence, so a deletion race skips its candidates
                # cleanly: for every new partition of this batch in one
                # statement, not one per candidate tried. Held until this
                # transaction ends, hence cached.
                unlocked = list({row["partition"] for row in rows} - partition_lock_results.keys())
                if unlocked:
                    locked = {
                        record["partition"]
                        for record in await connection.fetch(
                            "SELECT partition FROM partitions WHERE partition = ANY($1::varchar[])"
                            " FOR KEY SHARE SKIP LOCKED",
                            unlocked,
                        )
                    }
                    partition_lock_results.update({name: name in locked for name in unlocked})
                # More may exist past the cap, or past a partition's window.
                return len(rows) == fetch_cap or any(
                    len(group_rows) == candidate_window for group_rows in candidates_by_group.values()
                )

            def order_key(item: tuple[tuple[str, str], asyncpg.Record]) -> tuple:
                group, candidate = item
                picked = selected_counts.get(group, 0)
                return (
                    -candidate["priority"],
                    running_counts.get(group, 0) + picked,
                    picked > 0,
                    turns[group],
                    candidate["created_at"],
                    candidate["id"],
                )

            more = await load_candidates()
            while len(claimed) < limit:
                group_heads = [
                    (group, candidates[0]) for group, candidates in candidates_by_group.items() if candidates
                ]
                if not group_heads:
                    if not more:
                        break
                    # Every fetched candidate was tried (taken, or locked by
                    # another claimer): read the next ones, with fresh counts.
                    fetch_cap = max(4 * limit, _CLAIM_REFILL_CANDIDATE_CAP)
                    more = await load_candidates()
                    continue
                group, candidate = min(group_heads, key=order_key)
                candidates_by_group[group].pop(0)
                tried_ids.add(candidate["id"])
                solo = candidate["run_alone"]
                if solo and (worker_running or claimed):
                    # Next in line, and this worker is busy: drain first.
                    break

                if partition_lock_results[candidate["partition"]]:
                    # The statement locks the fence before the job, then grants
                    # both leases atomically.
                    job = await claim_candidate(candidate)
                    if job is not None:
                        claimed.append(job)
                        selected_counts[group] = selected_counts.get(group, 0) + 1
                        selected_ids.add(job.id)
                        if solo:
                            break
            if not claimed:
                return []
            # Stamp every returned lease after the batch has acquired its locks.
            # Earlier claims must not spend their lease waiting for later ones.
            rows = await connection.fetch(
                """
                WITH grant_time AS MATERIALIZED (SELECT clock_timestamp() AS granted_at),
                renewed AS (
                    UPDATE jobs
                       SET lease_expires_at = granted_at + make_interval(secs => $2),
                           heartbeat_at = granted_at, updated_at = granted_at
                      FROM grant_time
                     WHERE id = ANY($1::text[])
                 RETURNING jobs.*
                ),
                fences AS (
                    UPDATE file_fences f
                       SET acquired_at = j.heartbeat_at, expires_at = j.lease_expires_at
                      FROM renewed j
                     WHERE f.partition_name = j.partition AND f.file_id = j.file_id AND f.holder_id = j.id
                )
                SELECT * FROM renewed
                """,
                [job.id for job in claimed],
                lease_seconds,
            )
            renewed_by_id = {row["id"]: self._row_to_job(row) for row in rows}
            events.extend(lambda lane=job.lane: record_queue_job_claimed(lane) for job in claimed)
            return [renewed_by_id[job.id] for job in claimed]

    async def heartbeat_jobs(
        self, *, claims: Sequence[tuple[str, int]], owner: str, lease_seconds: int
    ) -> dict[str, bool]:
        if lease_seconds <= 0:
            raise ValueError("Queue heartbeat lease_seconds must be positive.")
        if not claims:
            return {}
        task_ids, attempts = (list(column) for column in zip(*claims, strict=True))
        # READ COMMITTED, whatever the server's default: the FOR UPDATE below
        # re-reads a row a concurrent cancel changed, where REPEATABLE READ
        # would fail the heartbeat with a serialization error.
        async with self.pool.acquire() as connection, connection.transaction(isolation="read_committed"):
            rows = await connection.fetch(
                """
                WITH requested AS MATERIALIZED (
                    SELECT DISTINCT id, attempt
                      FROM unnest($1::text[], $2::integer[]) AS claim(id, attempt)
                ),
                locked AS MATERIALIZED (
                    SELECT j.id, j.attempt, j.lease_expires_at
                      FROM jobs j
                      JOIN requested r ON r.id = j.id AND r.attempt = j.attempt
                     WHERE j.lease_owner = $3 AND j.lane IS NOT NULL AND j.status = 'SERIALIZING'
                       AND j.lease_expires_at > statement_timestamp()
                     ORDER BY j.id
                     FOR UPDATE OF j
                ),
                grant_time AS MATERIALIZED (
                    -- Consume every locked row before reading the wall clock.
                    SELECT CASE WHEN count(*) > 0 THEN clock_timestamp() END AS checked_at FROM locked
                ),
                live AS MATERIALIZED (
                    SELECT locked.id, grant_time.checked_at
                      FROM locked CROSS JOIN grant_time
                     WHERE locked.lease_expires_at > grant_time.checked_at
                ),
                renewed AS (
                    UPDATE jobs j
                       SET lease_expires_at = live.checked_at + make_interval(secs => $4),
                           heartbeat_at = live.checked_at, updated_at = live.checked_at
                      FROM live
                     WHERE j.id = live.id
                    RETURNING j.id, j.cancel_requested
                )
                SELECT id, cancel_requested FROM renewed
                """,
                task_ids,
                attempts,
                owner,
                lease_seconds,
            )
        return {row["id"]: row["cancel_requested"] for row in rows}

    # ------------------------------------------------------------------
    # Settle, retry, give back, sweep (IDX_03B_SPEC sections 3, 5 and 6)
    # ------------------------------------------------------------------

    async def _lock_queue_file(self, connection: asyncpg.Connection, job_id: str) -> asyncpg.Record | None:
        """Take a queue job's file locks in the order every queue write uses.

        Partition (``FOR KEY SHARE``, which only a partition delete waits on),
        then the fence's creation lock, then the file's fence, then the job row
        (by the caller's ``UPDATE``): the claim and the catalog commit lock in
        the same order, so a settle racing either never deadlocks with it.
        Returns the job's partition, file, upload key and creation time, as
        read before the locks.

        The creation lock is the one these locks share with a file's cancel
        when neither the partition nor the fence row is left to lock (its
        partition deleted while the job ran): a settle holds the job's row and
        then waits on its slot's user, which the cancel locks before the job
        rows, so without it the two would deadlock.
        """
        row = await connection.fetchrow(
            "SELECT partition, file_id, object_key, created_at FROM jobs WHERE id = $1 AND lane IS NOT NULL",
            job_id,
        )
        if row is None:
            return None
        await connection.execute("SELECT 1 FROM partitions WHERE partition = $1 FOR KEY SHARE", row["partition"])
        if row["file_id"] is not None:
            await self._file_fence_repo.lock_creation(connection, row["partition"], row["file_id"])
            await connection.execute(
                "SELECT 1 FROM file_fences WHERE partition_name = $1 AND file_id = $2 FOR UPDATE",
                row["partition"],
                row["file_id"],
            )
        return row

    @staticmethod
    async def _try_lock_queue_file(connection: asyncpg.Connection, partition: str, file_id: str | None) -> bool:
        """``_lock_queue_file``'s locks, in its order, skipping instead of waiting.

        For the sweeper's repairs, which run after a slot release may have
        locked a user's row: ``False`` when a partition or fence that exists
        is held by someone else.
        """
        if not await connection.fetchval(
            """
            SELECT NOT EXISTS (SELECT 1 FROM partitions WHERE partition = $1)
                OR EXISTS (SELECT 1 FROM partitions WHERE partition = $1 FOR KEY SHARE SKIP LOCKED)
            """,
            partition,
        ):
            return False
        if file_id is None:
            return True
        return bool(
            await connection.fetchval(
                """
                SELECT NOT EXISTS (SELECT 1 FROM file_fences WHERE partition_name = $1 AND file_id = $2)
                    OR EXISTS (
                        SELECT 1 FROM file_fences WHERE partition_name = $1 AND file_id = $2
                           FOR UPDATE SKIP LOCKED
                    )
                """,
                partition,
                file_id,
            )
        )

    async def _release_holds(
        self,
        connection: asyncpg.Connection,
        job_id: str,
        partition: str,
        file_id: str | None,
        *,
        skip_locked: bool = False,
    ) -> tuple[bool, bool, int]:
        """Release a terminal job's fence, quota slot and content claim (I5).

        The slot goes through the user repository's release, which hands it to
        a waiting replace of the same file when that one took none, as an
        enqueue-time handoff would. Returns ``(fence, slot, claims)`` released.
        """
        fence = False
        if file_id is not None:
            fence = (
                await connection.fetchval(
                    """
                    DELETE FROM file_fences
                     WHERE partition_name = $1 AND file_id = $2 AND holder_kind = 'index' AND holder_id = $3
                    RETURNING 1
                    """,
                    partition,
                    file_id,
                    job_id,
                )
                is not None
            )
        # A caller that waits took the file's locks (``_lock_queue_file``) and
        # then the job's users: the release takes nothing before a user again.
        slot = await self._user_repo.release_file_slot_on(
            connection, job_id, skip_locked=skip_locked, file_locked=not skip_locked
        )
        claims = await release_queue_content_claims_on(connection, [job_id])
        return fence, slot, claims

    @staticmethod
    async def _committed_by(connection: asyncpg.Connection, partition: str, file_id: str | None, job_id: str) -> bool:
        """Whether the job's catalog commit happened: its row names the job (section 1, I8)."""
        if file_id is None:
            return False
        return bool(
            await connection.fetchval(
                "SELECT 1 FROM files WHERE partition_name = $1 AND file_id = $2 AND indexed_by_job = $3",
                partition,
                file_id,
                job_id,
            )
        )

    @staticmethod
    async def _deleting(connection: asyncpg.Connection, partition: str, file_id: str | None) -> bool:
        """Whether a delete holds the file's fence: it took the file over from its jobs (I4, T12).

        The one exception to I8 (D20): a committed job whose file is being
        deleted ends ``CANCELLED`` with ``deleted``. Put back in the queue, it
        would lose the delete's cancel and, once the delete removed the
        catalog row, index the deleted file again from scratch.

        Only while the delete's fence is live, as everywhere else a fence is
        read: a running delete renews it, and one that died leaves the file in
        the catalog and its fence to expire.
        """
        if file_id is None:
            return False
        return bool(
            await connection.fetchval(
                """
                SELECT 1 FROM file_fences
                 WHERE partition_name = $1 AND file_id = $2 AND holder_kind = 'delete'
                   AND expires_at > clock_timestamp()
                """,
                partition,
                file_id,
            )
        )

    @staticmethod
    async def _requested_cancel_code(connection: asyncpg.Connection, job_id: str) -> str:
        """The code a job asked to stop ends with: its requester's, ``deleted`` for a delete.

        Stored with the request: once a delete removed the catalog row the job
        committed, nothing else tells its end from a user's cancel. A job asked
        before the column existed ends ``cancelled``.
        """
        return await connection.fetchval("SELECT cancel_reason FROM jobs WHERE id = $1", job_id) or CANCELLED_CODE

    async def _deleted_under(
        self, connection: asyncpg.Connection, located: asyncpg.Record, job_id: str, attempt: int, owner: str
    ) -> bool:
        """Whether a live attempt's file is being, or was, deleted, for its completion.

        A delete holds the fence (``cancel_file_jobs`` with a delete holder),
        or it asked the job to stop and removed the catalog row the job's
        commit wrote: a commit is refused once a cancel is requested, so
        a request on a completing job came after its commit, and with no row
        naming the job left, a delete made it.
        """
        if await self._deleting(connection, located["partition"], located["file_id"]):
            return True
        asked = await connection.fetchval(
            """
            SELECT 1 FROM jobs
             WHERE id = $1 AND attempt = $2 AND lease_owner = $3 AND status = 'SERIALIZING' AND cancel_requested
            """,
            job_id,
            attempt,
            owner,
        )
        return bool(asked) and not await self._committed_by(
            connection, located["partition"], located["file_id"], job_id
        )

    async def _end_job(
        self,
        connection: asyncpg.Connection,
        *,
        job_id: str,
        status: DocumentStatus,
        error: str | None,
        error_reason: str | None,
        error_code: str | None,
        charge: bool,
        token_guard: tuple[int, str] | None,
        skip_locked: bool = False,
        degraded_stages: list[str] | None = None,
    ) -> asyncpg.Record | None:
        """Write a terminal state and release the job's holds, in the caller's transaction.

        ``token_guard`` is ``(attempt, owner)`` for a worker's settle; the
        sweeper passes ``None`` and has checked the expired lease under its
        own row lock. A ``CANCELLED`` job sends no callback, so its token goes
        now, with ``callback_done``: a retry of its enqueue still gets its
        record, as for a superseded job. A ``FAILED`` or ``COMPLETED`` one
        keeps the token for its sender.

        A job that ends ``FAILED`` or ``CANCELLED`` after running has no later
        run to remove its chunks (section 4). Milvus is outside this
        transaction, so the end records the removal (``vector_removal_pending``)
        and the sweeper retries it until done: a crash in between leaves the
        record, not orphan chunks.
        """
        attempt, owner = token_guard if token_guard is not None else (None, None)
        row = await connection.fetchrow(
            """
            UPDATE jobs
               SET status = $2::text, error = $3, error_reason = $4, error_code = $5,
                   failures = failures + $6::integer, run_alone = false,
                   lease_expires_at = NULL, heartbeat_at = NULL,
                   vector_removal_pending = $2::text <> 'COMPLETED' AND attempt > 0,
                   payload = CASE
                       WHEN $2::text = 'CANCELLED'
                       THEN (payload - 'callback_token_encrypted') || '{"callback_done": true}'
                       ELSE payload
                   END,
                   degraded_stages = COALESCE($9::text[], degraded_stages),
                   completed_at = clock_timestamp(), updated_at = clock_timestamp()
             WHERE id = $1 AND status = 'SERIALIZING' AND lane IS NOT NULL
               AND ($7::integer IS NULL OR (attempt = $7 AND lease_owner = $8))
            RETURNING id, partition, file_id
            """,
            job_id,
            status.value,
            error[:_MAX_ERROR_CHARS] if error is not None else None,
            error_reason[:_MAX_ERROR_CHARS] if error_reason is not None else None,
            error_code,
            int(charge),
            attempt,
            owner,
            degraded_stages,
        )
        if row is not None:
            await self._release_holds(connection, row["id"], row["partition"], row["file_id"], skip_locked=skip_locked)
        return row

    async def settle_job(
        self,
        *,
        job_id: str,
        attempt: int,
        owner: str,
        status: Literal[DocumentStatus.COMPLETED, DocumentStatus.CANCELLED],
        degraded_stages: Sequence[str] | None = None,
    ) -> QueueSettleOutcome:
        if status not in (DocumentStatus.COMPLETED, DocumentStatus.CANCELLED):
            raise ValueError("settle_job ends an attempt COMPLETED or CANCELLED; failures go through fail_job.")
        completed = status is DocumentStatus.COMPLETED
        async with self.pool.acquire() as connection, connection.transaction():
            located = await self._lock_queue_file(connection, job_id)
            if located is None:
                return "stale"
            object_key = None if completed else located["object_key"]
            if object_key is not None:
                # A cancelled settle records the job's upload below: its key's
                # lock first, before the users, in an enqueue's and a cancel's
                # order.
                await connection.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", f"indexing-upload-key:{object_key}"
                )
            await lock_job_users_on(connection, job_id)
            code = None if completed else await self._requested_cancel_code(connection, job_id)
            if completed and await self._deleted_under(connection, located, job_id, attempt, owner):
                # The file this job committed is being, or was, deleted.
                # A success callback would announce a file that is gone. A
                # stop a user's cancel asked keeps its own reason: only a
                # delete's says ``deleted``.
                reason = (
                    DELETED_CODE
                    if await self._deleting(connection, located["partition"], located["file_id"])
                    else await self._requested_cancel_code(connection, job_id)
                )
                row = await self._end_job(
                    connection,
                    job_id=job_id,
                    status=DocumentStatus.CANCELLED,
                    error=None,
                    error_reason=None,
                    error_code=reason,
                    charge=False,
                    token_guard=(attempt, owner),
                )
                return "deleted" if row is not None else "stale"
            if not completed and await self._committed_by(connection, located["partition"], located["file_id"], job_id):
                if not await self._deleting(connection, located["partition"], located["file_id"]):
                    # A committed job ends COMPLETED, never CANCELLED (I8, I6):
                    # the worker still owns it and finishes it. Checked under
                    # the token, so a stale attempt still reads "stale".
                    live = await connection.fetchval(
                        """
                        SELECT 1 FROM jobs
                         WHERE id = $1 AND attempt = $2 AND lease_owner = $3 AND status = 'SERIALIZING'
                        """,
                        job_id,
                        attempt,
                        owner,
                    )
                    return "committed" if live else "stale"
                code = DELETED_CODE
            row = await self._end_job(
                connection,
                job_id=job_id,
                status=status,
                # A completed job leaves no failure behind; T6 may have written one.
                error=None,
                error_reason=None,
                error_code=code,
                charge=False,
                token_guard=(attempt, owner),
                # None keeps the stored stages (COALESCE); an explicit list,
                # even empty, replaces them.
                degraded_stages=list(degraded_stages) if completed and degraded_stages is not None else None,
            )
            if row is not None and object_key is not None:
                # In the transaction that ends the job, as a cancel of a queued
                # job does: the worker settles the upload once it hears the
                # answer, but an answer lost after the commit (#1637) would
                # leave it behind. The cleanup removes it once nothing uses it;
                # a worker that removed it first leaves nothing to remove.
                await connection.execute(
                    """
                    INSERT INTO queue_superseded_uploads (job_id, object_key)
                    VALUES ($1, $2)
                    ON CONFLICT (job_id) DO NOTHING
                    """,
                    job_id,
                    object_key,
                )
            return "settled" if row is not None else "stale"

    async def fail_job(
        self,
        *,
        job_id: str,
        attempt: int,
        owner: str,
        error: str,
        error_reason: str,
        failure: Failure,
    ) -> QueueFailOutcome:
        async with self.pool.acquire() as connection, _after_commit() as events, connection.transaction():
            located = await self._lock_queue_file(connection, job_id)
            if located is None:
                return "stale"
            await lock_job_users_on(connection, job_id)
            row = await connection.fetchrow(
                """
                SELECT lane, failures, max_attempts, first_failed_at, run_alone, cancel_requested, cancel_reason,
                       clock_timestamp() AS now
                  FROM jobs
                 WHERE id = $1 AND attempt = $2 AND lease_owner = $3 AND status = 'SERIALIZING'
                   AND lane IS NOT NULL
                   FOR UPDATE
                """,
                job_id,
                attempt,
                owner,
            )
            if row is None:
                return "stale"

            def end(status: DocumentStatus, code: str, *, charge: bool) -> Awaitable[asyncpg.Record | None]:
                return self._end_job(
                    connection,
                    job_id=job_id,
                    status=status,
                    error=error,
                    error_reason=error_reason,
                    error_code=code,
                    charge=charge,
                    token_guard=(attempt, owner),
                )

            now: datetime = row["now"]
            if await self._committed_by(connection, located["partition"], located["file_id"], job_id):
                if await self._deleting(connection, located["partition"], located["file_id"]):
                    # The file is being deleted (D20): the delete removes what
                    # the job wrote, and the job must not come back to redo it.
                    await end(DocumentStatus.CANCELLED, DELETED_CODE, charge=False)
                    return "cancelled"
                # The commit is the point of no return (I8, P10): whatever its
                # kind, a failure after it waits with the dependency delay,
                # uncharged and with no budget, and a cancel is a no-op (I6).
                # The next attempt finds its commit (R8) and finishes.
                first_failed_at = row["first_failed_at"] or now
                await self._requeue(
                    connection,
                    job_id=job_id,
                    error=error,
                    error_reason=error_reason,
                    error_code=failure.error_code,
                    charge=False,
                    first_failed_at=first_failed_at,
                    run_alone=row["run_alone"],
                    available_at=now + timedelta(seconds=_dependency_delay((now - first_failed_at).total_seconds())),
                    clear_cancel=True,
                )
                return "requeued"
            if row["cancel_requested"]:
                # Cancel before commit wins (I6): a lost fence, or any failure
                # once a cancel was asked, ends the job CANCELLED, uncharged,
                # for the reason it was asked.
                await end(DocumentStatus.CANCELLED, row["cancel_reason"] or CANCELLED_CODE, charge=False)
                return "cancelled"

            failures: int = row["failures"]
            kind = failure.kind
            if kind == "dependency":
                first_failed_at: datetime = row["first_failed_at"] or now
                waited = max(0.0, (now - first_failed_at).total_seconds())
                if waited >= self._dependency_retry_budget_seconds:
                    await end(DocumentStatus.FAILED, failure.error_code, charge=False)
                    return "budget_exhausted"
                await self._requeue(
                    connection,
                    job_id=job_id,
                    error=error,
                    error_reason=error_reason,
                    error_code=failure.error_code,
                    charge=False,
                    first_failed_at=first_failed_at,
                    run_alone=row["run_alone"],
                    available_at=now + timedelta(seconds=_dependency_delay(waited)),
                )
                return "requeued"
            if kind == "retryable":
                if failures + 1 >= row["max_attempts"]:
                    await end(DocumentStatus.FAILED, POISON, charge=True)
                    events.append(lambda: record_queue_job_poisoned(row["lane"]))
                    return "poisoned"
                await self._requeue(
                    connection,
                    job_id=job_id,
                    error=error,
                    error_reason=error_reason,
                    error_code=failure.error_code,
                    charge=True,
                    first_failed_at=row["first_failed_at"],
                    run_alone=row["run_alone"],
                    available_at=now + timedelta(seconds=_retry_backoff(failures + 1)),
                )
                return "requeued"
            if kind == "contended" and not row["run_alone"]:
                # A whole-file deadline in a shared run: the load may be the
                # cause. Once more, alone and uncharged (P6); a solo run's
                # timeout is the file's own and fails below.
                await self._requeue(
                    connection,
                    job_id=job_id,
                    error=error,
                    error_reason=error_reason,
                    error_code=failure.error_code,
                    charge=False,
                    first_failed_at=row["first_failed_at"],
                    run_alone=True,
                    available_at=now,
                )
                return "requeued"
            await end(DocumentStatus.FAILED, failure.error_code, charge=True)
            return "failed"

    async def _requeue(
        self,
        connection: asyncpg.Connection,
        *,
        job_id: str,
        error: str | None,
        error_reason: str | None,
        error_code: str | None,
        charge: bool,
        first_failed_at: datetime | None,
        run_alone: bool,
        available_at: datetime,
        clear_cancel: bool = False,
    ) -> None:
        """T6/T7/T8's return to ``QUEUED``: the lease goes, every hold stays.

        ``clear_cancel`` is for a committed job: a cancel after its commit is
        a no-op (I6), and a ``cancel_requested`` left set would keep the claim
        from ever taking it again, so it would never complete (I2, I8).
        """
        await connection.execute(
            """
            UPDATE jobs
               SET status = 'QUEUED', error = $2, error_reason = $3, error_code = $4,
                   failures = failures + $5::integer, first_failed_at = $6, run_alone = $7,
                   available_at = $8, lease_owner = NULL, lease_expires_at = NULL, heartbeat_at = NULL,
                   completed_at = NULL, updated_at = clock_timestamp(),
                   cancel_requested = cancel_requested AND NOT $9::boolean,
                   cancel_reason = CASE WHEN $9::boolean THEN NULL ELSE cancel_reason END
             WHERE id = $1
            """,
            job_id,
            error[:_MAX_ERROR_CHARS] if error is not None else None,
            error_reason[:_MAX_ERROR_CHARS] if error_reason is not None else None,
            error_code,
            int(charge),
            first_failed_at,
            run_alone,
            available_at,
            clear_cancel,
        )

    async def give_back_job(self, *, job_id: str, attempt: int, owner: str) -> DocumentStatus | None:
        async with self.pool.acquire() as connection, connection.transaction():
            located = await self._lock_queue_file(connection, job_id)
            if located is None:
                return None
            object_key = located["object_key"]
            if object_key is not None:
                # A give-back that ends the job CANCELLED records its upload
                # below, as settle_job does: the key's lock first, before the
                # users, in an enqueue's and a cancel's order.
                await connection.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", f"indexing-upload-key:{object_key}"
                )
            await lock_job_users_on(connection, job_id)
            row = await connection.fetchrow(
                """
                SELECT cancel_requested, cancel_reason, first_failed_at, run_alone, error, error_reason, error_code,
                       clock_timestamp() AS now
                  FROM jobs
                 WHERE id = $1 AND attempt = $2 AND lease_owner = $3 AND status = 'SERIALIZING'
                   AND lane IS NOT NULL
                   FOR UPDATE
                """,
                job_id,
                attempt,
                owner,
            )
            if row is None:
                return None
            committed = await self._committed_by(connection, located["partition"], located["file_id"], job_id)
            deleted = committed and await self._deleting(connection, located["partition"], located["file_id"])
            if (row["cancel_requested"] and not committed) or deleted:
                # A cancel before the commit, or a delete of the committed file:
                # nothing else would settle the job.
                ended = await self._end_job(
                    connection,
                    job_id=job_id,
                    status=DocumentStatus.CANCELLED,
                    error=None,
                    error_reason=None,
                    error_code=DELETED_CODE if deleted else row["cancel_reason"] or CANCELLED_CODE,
                    charge=False,
                    token_guard=(attempt, owner),
                )
                if ended is not None and object_key is not None:
                    # In the transaction that ends the job: the worker settles
                    # the upload once it hears the answer, but an answer lost
                    # or cut by the shutdown would leave it behind, and a
                    # terminal job is never seen by the sweeper again.
                    await connection.execute(
                        """
                        INSERT INTO queue_superseded_uploads (job_id, object_key)
                        VALUES ($1, $2)
                        ON CONFLICT (job_id) DO NOTHING
                        """,
                        job_id,
                        object_key,
                    )
                return DocumentStatus.CANCELLED
            # A shutdown is never the file's fault: no charge, no delay, and
            # the last failure stays visible on the row. A cancel still set
            # here came after the commit (an earlier one ended the job just
            # above): a no-op, so it is cleared.
            await self._requeue(
                connection,
                job_id=job_id,
                error=row["error"],
                error_reason=row["error_reason"],
                error_code=row["error_code"],
                charge=False,
                first_failed_at=row["first_failed_at"],
                run_alone=row["run_alone"],
                available_at=row["now"],
                clear_cancel=True,
            )
            return DocumentStatus.QUEUED

    async def _cancel_queued(
        self,
        connection: asyncpg.Connection,
        job_id: str,
        code: str,
        *,
        skip_locked: bool = False,
        fail_with: str | None = None,
    ) -> bool:
        """Cancel a queued job whose file locks and row lock the caller holds.

        Releases its holds (fence, quota slot, content claim) and hands its
        staged upload to the cleanup the supersede path already uses, so a
        cancelled upload does not stay in the store. Sends nothing: a
        cancelled job has no callback. A job that already ran (requeued after
        a crash or a failure) records the removal of its chunks, since no
        later run of it will.

        The upload is recorded under its key's lock: ``cancel_job`` holds it
        already, taken before the users; a sweep repair (``skip_locked``)
        tries it here and skips the job if it is held.

        ``fail_with`` ends it ``FAILED`` with that message instead, keeping the
        callback token: a failed job owes its callback, which the caller sends.
        """
        failed = fail_with is not None
        row = await connection.fetchrow(
            """
            UPDATE jobs
               SET status = CASE WHEN $3::boolean THEN 'FAILED' ELSE 'CANCELLED' END,
                   error_code = $2::text, error_reason = $2::text, error = $4::text,
                   run_alone = false,
                   vector_removal_pending = attempt > 0,
                   payload = CASE WHEN $3::boolean THEN payload
                       ELSE (payload - 'callback_token_encrypted') || '{"callback_done": true}' END,
                   completed_at = clock_timestamp(), updated_at = clock_timestamp()
             WHERE id = $1 AND status = 'QUEUED' AND lane IS NOT NULL
            RETURNING id, partition, file_id, object_key
            """,
            job_id,
            code,
            failed,
            fail_with[:_MAX_ERROR_CHARS] if failed else None,
        )
        if row is None:
            return False
        await self._release_holds(connection, row["id"], row["partition"], row["file_id"], skip_locked=skip_locked)
        if row["object_key"] is not None:
            # Under the key's lock, as an enqueue and a supersede record it: an
            # enqueue of the same key still in flight commits first, or sees
            # the record and is refused. Recorded even while another job reads
            # the key: the cleanup waits for that job and the catalog, and the
            # record is the only target left if that job ends with no worker.
            # A sweep repair holds a user's row by now, and an enqueue holds
            # the key before its user: it tries the lock, and skips if held.
            key = f"indexing-upload-key:{row['object_key']}"
            if skip_locked and not await connection.fetchval(
                "SELECT pg_try_advisory_xact_lock(hashtextextended($1, 0))", key
            ):
                raise SlotReleaseBusyError("the job's upload key is held by another transaction")
            await connection.execute(
                """
                INSERT INTO queue_superseded_uploads (job_id, object_key)
                VALUES ($1, $2)
                ON CONFLICT (job_id) DO NOTHING
                """,
                row["id"],
                row["object_key"],
            )
        return True

    async def cancel_job(self, job_id: str) -> QueueCancelOutcome:
        async with self.pool.acquire() as connection, connection.transaction():
            # File locks first, as the claim takes them: a claim that holds
            # them has the job running by the time this reads it. The
            # upload's identity (key, creation time) comes from the read that
            # chose those locks: one read later could be another upload's, its
            # id reused after a purge.
            located = await self._lock_queue_file(connection, job_id)
            if located is None:
                return "unknown"
            # The job's upload key next, before any user, in an enqueue's
            # order: an enqueue of another file with the same key holds the
            # key, then reads its user's row to insert its job. An enqueue of a
            # newer replace locks the keys of the jobs it may supersede too, so
            # it finishes before this reads the job, or waits until this
            # commits. Whatever the status: a running job requeued before the
            # row lock below is cancelled as a queued one, which records it.
            object_key = located["object_key"]
            if object_key is not None:
                await connection.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", f"indexing-upload-key:{object_key}"
                )
            await lock_job_users_on(connection, job_id)
            # The queue job first read, by its file, key and creation time:
            # purged by retention meanwhile and its id reused (for another
            # file, another upload, or a Ray job's row), it is another task,
            # and this one is gone. An enqueue stamps its insert time, after
            # the purge, so a reuse never has the first job's creation time.
            row = await connection.fetchrow(
                """
                SELECT status, cancel_requested FROM jobs
                 WHERE id = $1 AND lane IS NOT NULL AND partition = $2 AND file_id IS NOT DISTINCT FROM $3
                   AND object_key IS NOT DISTINCT FROM $4 AND created_at = $5
                   FOR UPDATE
                """,
                job_id,
                located["partition"],
                located["file_id"],
                object_key,
                located["created_at"],
            )
            if row is None:
                return "unknown"
            status = row["status"]
            if status in _TERMINAL_STATUSES:
                return "already_terminal"
            if await self._committed_by(connection, located["partition"], located["file_id"], job_id):
                # A cancel after the commit is a no-op: the job completes.
                return "committed"
            if status == DocumentStatus.QUEUED.value:
                await self._cancel_queued(connection, job_id, CANCELLED_CODE)
                return "cancelled"
            if not row["cancel_requested"]:
                # A delete's request asked before keeps its reason: the file is gone.
                await connection.execute(
                    """
                    UPDATE jobs SET cancel_requested = true, cancel_reason = $2, updated_at = clock_timestamp()
                     WHERE id = $1
                    """,
                    job_id,
                    CANCELLED_CODE,
                )
            return "requested"

    @asynccontextmanager
    async def vector_write_guard(
        self, *, partition: str, file_id: str, job_id: str, attempt: int, owner: str
    ) -> AsyncIterator[None]:
        # A session lock leaves the job row free for heartbeat, cancellation
        # and reclaim while Milvus is slow. Deletion probes the same lock.
        # The token decides, not the lease's clock, as in a catalog commit
        # (``_require_live_queue_attempt``): a lease that ran out but that the
        # sweeper hasn't reclaimed is still this attempt's, and refusing it
        # would fail the file for good instead of letting the sweeper retry it.
        pool = self.pool
        if self._vector_write_slots is None:
            # Leave a connection for claims and reports even if every slot is
            # writing. The worker refuses a smaller pool at startup.
            if pool.get_max_size() < MIN_VECTOR_WRITE_POOL_SIZE:
                raise ValueError("A queue worker needs at least two PostgreSQL pool connections.")
            self._vector_write_slots = asyncio.Semaphore(pool.get_max_size() - 1)
        async with self._vector_write_slots, pool.acquire() as conn:
            try:
                try:
                    await conn.execute(
                        "SELECT pg_advisory_lock_shared(hashtext($1), hashtext($2))",
                        f"openrag.queue.vector-write:{partition}",
                        file_id,
                    )
                    live = await conn.fetchval(
                        """
                        SELECT 1 FROM jobs AS j
                        JOIN file_fences AS f ON f.partition_name = j.partition AND f.file_id = j.file_id
                        WHERE j.partition = $1 AND j.file_id = $2 AND j.id = $3
                          AND j.attempt = $4 AND j.lease_owner = $5
                          AND j.lane IS NOT NULL AND j.status = 'SERIALIZING' AND NOT j.cancel_requested
                          AND f.holder_kind = 'index' AND f.holder_id = j.id
                        """,
                        partition,
                        file_id,
                        job_id,
                        attempt,
                        owner,
                    )
                except Exception as exc:
                    if not isinstance(translate_postgres_error(exc), PostgresError):
                        raise
                    # No answer about the attempt, so no write. Any other Postgres
                    # timeout charges the job a failure, and its last one ends it
                    # with its upload; nothing of the file's is in these two
                    # statements, so the job waits for Postgres instead.
                    raise PostgresUnavailableError(
                        f"Postgres could not admit a vector write ({type(exc).__name__})"
                    ) from exc
                if not live:
                    raise FileFenceLostError(file_id, partition)
                yield
            finally:
                # The write has ended, and its outcome is the caller's: failing
                # here would have the worker remove vectors Milvus acknowledged,
                # or hide why the write failed. The catalog commit checks the
                # attempt again. Released here rather than by ``acquire``'s exit
                # (then a no-op), whose session reset can fail too.
                try:
                    if not session_closed(conn):
                        await conn.execute(
                            "SELECT pg_advisory_unlock_shared(hashtext($1), hashtext($2))",
                            f"openrag.queue.vector-write:{partition}",
                            file_id,
                        )
                    await pool.release(conn)
                except Exception as exc:  # noqa: BLE001 - ending the session frees the lock
                    logger.bind(
                        task_id=job_id, partition=partition, file_id=file_id, error=str(exc) or type(exc).__name__
                    ).warning("Could not release a vector write lock: closing its connection")
                    if not session_closed(conn):
                        conn.terminate()

    async def has_running_file_job(self, partition: str, file_id: str) -> bool:
        """Probe after taking the delete fence, which prevents new writes."""
        return await self.pool.fetchval(
            """
            SELECT NOT pg_try_advisory_xact_lock(hashtext($3), hashtext($2))
                OR EXISTS (SELECT 1 FROM jobs WHERE partition = $1 AND file_id = $2
                           AND lane IS NOT NULL AND status = 'SERIALIZING')
            """,
            partition,
            file_id,
            f"openrag.queue.vector-write:{partition}",
        )

    async def count_unfinished_partition_jobs(self, partition: str) -> int:
        return await self.pool.fetchval(
            """SELECT count(*) FROM jobs
                WHERE partition = $1 AND lane IS NOT NULL AND status IN ('QUEUED', 'SERIALIZING')""",
            partition,
        )

    async def cancel_file_jobs(
        self,
        partition: str,
        file_id: str,
        *,
        reason: str = DELETED_CODE,
        delete_holder_id: str | None = None,
    ) -> int | None:
        async with self.pool.acquire() as connection, connection.transaction():
            return await self._cancel_file_jobs_on(
                connection, partition, file_id, reason=reason, delete_holder_id=delete_holder_id
            )

    async def _cancel_file_jobs_on(
        self,
        connection: asyncpg.Connection,
        partition: str,
        file_id: str,
        *,
        reason: str,
        delete_holder_id: str | None,
    ) -> int | None:
        # The partition, then the lock every fence acquire takes first: an
        # enqueue of this file in flight (a replace of an unfenced file)
        # commits before the jobs are read, and is cancelled with them; one
        # that comes later finds the delete's fence. Without it, its fence
        # would be overwritten below and its job left queued, to index the
        # deleted file once the delete ends. Nothing locked when the partition
        # is gone: a recreated partition's upload isn't this cancel's, and
        # orphans are left to the sweeper, as for ``cancel_partition_jobs``.
        if not await lock_file_for_delete_on(connection, partition=partition, file_id=file_id):
            return None
        if delete_holder_id is not None:
            # A delete takes over indexing only: another delete or a
            # metadata update keeps its fence while its lease runs, as
            # ``FileFences.acquire_for_delete`` waits for it. Only this same
            # delete again is let through: a metadata fence is refused
            # whatever its holder id. Refused before any change, which the
            # transaction's end would undo anyway.
            holder = await connection.fetchrow(
                """
                SELECT holder_kind FROM file_fences
                 WHERE partition_name = $1 AND file_id = $2 AND expires_at > clock_timestamp()
                   AND (holder_kind = 'metadata' OR (holder_kind = 'delete' AND holder_id <> $3))
                """,
                partition,
                file_id,
                delete_holder_id,
            )
            if holder is not None:
                if holder["holder_kind"] == FileFenceKind.DELETE.value:
                    raise delete_in_progress(file_id, partition)
                raise metadata_update_in_progress(file_id, partition)
        # Even a queued job that committed: the delete removes what it wrote.
        stopped = await cancel_queue_jobs_on(connection, partition=partition, file_id=file_id, reason=reason)
        if delete_holder_id is not None:
            # The delete takes the fence over: a running job's commit is
            # refused from now on, and its settle releases nothing it holds.
            await connection.execute(
                """
                INSERT INTO file_fences (partition_name, file_id, holder_kind, holder_id, expires_at)
                VALUES ($1, $2, 'delete', $3, clock_timestamp() + make_interval(secs => $4))
                ON CONFLICT (partition_name, file_id) DO UPDATE
                   SET holder_kind = 'delete', holder_id = EXCLUDED.holder_id,
                       acquired_at = clock_timestamp(), expires_at = EXCLUDED.expires_at
                """,
                partition,
                file_id,
                delete_holder_id,
                float(FILE_FENCE_TTL_SECONDS),
            )
        return stopped

    async def cancel_partition_jobs(self, partition: str, *, reason: str = DELETED_CODE) -> int:
        async with self.pool.acquire() as connection, connection.transaction():
            # The partition's row first, as its delete takes it: no enqueue,
            # claim, settle or commit of the partition runs between the read
            # and the cancels. One transaction whatever the partition's size:
            # cancel_queue_jobs_on takes no lock per job.
            if not await connection.fetchval("SELECT 1 FROM partitions WHERE partition = $1 FOR UPDATE", partition):
                # Nothing locked: a partition recreated meanwhile, and its new
                # jobs, aren't this cancel's. Orphans are left to the sweeper.
                return 0
            return await cancel_queue_jobs_on(connection, partition=partition, reason=reason)

    async def sweep_queue(self, *, batch_size: int = 100, retention_days: int = 30) -> QueueSweepResult:
        if batch_size <= 0:
            raise ValueError("Queue sweep batch_size must be positive.")
        reclaimed = sent_solo = cancelled = committed = 0
        poisoned: list[str] = []
        async with self.pool.acquire() as connection, _after_commit() as events, connection.transaction():
            if not await connection.fetchval("SELECT pg_try_advisory_xact_lock($1)", _SWEEPER_LOCK_KEY):
                return QueueSweepResult(lock_acquired=False)

            # Past the expired leases the last round looked at, then from the
            # start once the scan reaches the end, as the orphans' below: one
            # whose repair is busy is retried later, and doesn't hold back the
            # ones after it.
            after_expiry, after_id = self._expired_cursor or (None, None)
            expired = await connection.fetch(
                """
                SELECT id, lane, partition, file_id, lease_expires_at
                  FROM jobs
                 WHERE status = 'SERIALIZING' AND lane IS NOT NULL AND lease_expires_at < clock_timestamp()
                   AND ($2::timestamptz IS NULL OR (lease_expires_at, id) > ($2::timestamptz, $3::text))
                 ORDER BY lease_expires_at, id
                 LIMIT $1
                """,
                batch_size,
                after_expiry,
                after_id,
            )
            self._expired_cursor = (
                (expired[-1]["lease_expires_at"], expired[-1]["id"]) if len(expired) == batch_size else None
            )
            for candidate in expired:
                outcome = await self._sweep_repair(
                    connection, lambda candidate=candidate: self._reclaim_expired(connection, candidate)
                )
                if outcome in ("reclaimed", "solo", "committed"):
                    events.append(lambda lane=candidate["lane"]: record_queue_job_reclaimed(lane))
                if outcome == "reclaimed":
                    reclaimed += 1
                elif outcome == "solo":
                    sent_solo += 1
                elif outcome == "poisoned":
                    poisoned.append(candidate["id"])
                    events.append(lambda lane=candidate["lane"]: record_queue_job_poisoned(lane))
                elif outcome == "cancelled":
                    cancelled += 1
                elif outcome == "committed":
                    committed += 1

            # The repair of a partition deleted without its queued jobs being
            # cancelled (a process that died in between). The claim skips
            # them, so nothing else would ever settle them.
            # File locks before the job row, without waiting, as the other
            # repairs: an enqueue for the recreated partition holds the file's
            # fence and then the old job's row (to supersede it).
            # Past the orphans the last round looked at, then from the start
            # once the scan reaches the end: an orphan whose locks are busy is
            # retried later, and doesn't hold back the ones after it.
            orphaned = await connection.fetch(
                """
                SELECT j.id, j.partition, j.file_id FROM jobs j
                 WHERE j.status = 'QUEUED' AND j.lane IS NOT NULL AND ($2::text IS NULL OR j.id > $2)
                   AND NOT EXISTS (
                       SELECT 1 FROM partitions p
                        WHERE p.partition = j.partition
                          AND p.id = j.partition_id
                   )
                 ORDER BY j.id
                 LIMIT $1
                """,
                batch_size,
                self._orphan_cursor,
            )
            self._orphan_cursor = orphaned[-1]["id"] if len(orphaned) == batch_size else None
            for job in orphaned:
                cancelled += bool(
                    await self._sweep_repair(connection, lambda job=job: self._cancel_orphan(connection, job))
                )

            released_slots = released_fences = released_claims = 0
            # I5's repair: a settle that died between its writes, a crash in an
            # older version, a manual edit. One by one, through the ordered
            # release, so a waiting replace still inherits a slot. Past the
            # jobs the last round looked at, then from the start once the scan
            # reaches the end, as the scans above: a busy one is retried later.
            leftover = await connection.fetch(
                """
                -- From the hold tables, which stay small, never a scan of
                -- the settled history (the Ray path's rows included).
                SELECT j.id, j.partition, j.file_id
                  FROM jobs j
                 WHERE j.id IN (
                           SELECT r.id FROM file_quota_reservations r
                           UNION
                           SELECT f.holder_id FROM file_fences f WHERE f.holder_kind = 'index'
                           UNION
                           SELECT substr(c.claim_token, length($2) + 1)
                             FROM file_content_claims c
                            WHERE c.claim_token LIKE $2 || '%'
                       )
                   AND j.lane IS NOT NULL AND j.status = ANY($1::text[])
                   AND ($4::text IS NULL OR j.id > $4)
                 ORDER BY j.id
                 LIMIT $3
                """,
                _TERMINAL_STATUSES,
                QUEUE_CONTENT_CLAIM_TOKEN_PREFIX,
                batch_size,
                self._leftover_cursor,
            )
            self._leftover_cursor = leftover[-1]["id"] if len(leftover) == batch_size else None
            for job in leftover:
                # Without waiting: a poison or cancel above may already hold
                # the user's row (through the slot release), and an enqueue
                # takes the file's fence before the user. Waiting here could
                # deadlock with it; a busy file waits for the next round.
                if not await self._try_lock_queue_file(connection, job["partition"], job["file_id"]):
                    continue
                released = await self._sweep_repair(
                    connection,
                    lambda job=job: self._release_holds(
                        connection, job["id"], job["partition"], job["file_id"], skip_locked=True
                    ),
                )
                if released is None:
                    continue
                fence, slot, claims = released
                released_fences += int(fence)
                released_slots += int(slot)
                released_claims += claims

            # A sender that died before its send: give up on it an hour after
            # the settle, so the credential does not outlive its use.
            tokens_cleared = await connection.fetchval(
                """
                WITH stale AS (
                    SELECT id FROM jobs
                     WHERE lane IS NOT NULL AND payload ? 'callback_token_encrypted'
                       AND status = ANY($1::text[])
                       AND completed_at < clock_timestamp() - interval '1 hour'
                     ORDER BY completed_at
                     LIMIT $2
                     -- An account delete holding a user's jobs (it sets their
                     -- user_id to NULL) may wait on a row a repair above locked:
                     -- waiting here on one of its rows would close the cycle.
                       FOR UPDATE SKIP LOCKED
                ),
                cleared AS (
                    UPDATE jobs SET payload = (payload - 'callback_token_encrypted') || '{"callback_done": true}'
                      FROM stale WHERE jobs.id = stale.id
                    RETURNING 1
                )
                SELECT count(*)::integer FROM cleared
                """,
                _TERMINAL_STATUSES,
                batch_size,
            )
            purged = await connection.fetchval(
                """
                WITH old AS (
                    -- A job whose chunk removal is still recorded stays: its row
                    -- is the only record of the chunks to remove (R12g).
                    -- So does one that still holds a slot, a fence or a content
                    -- claim: the leftover repair finds them through its row,
                    -- and its scan may be past the job this round. Left out
                    -- before the limit, so it never takes a purgeable job's
                    -- place in the batch.
                    SELECT id FROM jobs
                     WHERE lane IS NOT NULL AND status = ANY($1::text[]) AND NOT vector_removal_pending
                       AND COALESCE(completed_at, created_at) < clock_timestamp() - make_interval(days => $2)
                       AND NOT EXISTS (SELECT 1 FROM file_quota_reservations r WHERE r.id = jobs.id)
                       AND NOT EXISTS (
                           SELECT 1 FROM file_fences f WHERE f.holder_kind = 'index' AND f.holder_id = jobs.id
                       )
                       AND NOT EXISTS (SELECT 1 FROM file_content_claims c WHERE c.claim_token = $4 || jobs.id)
                     ORDER BY COALESCE(completed_at, created_at)
                     LIMIT $3
                       FOR UPDATE SKIP LOCKED
                ),
                purged AS (
                    -- Checked again at the delete: a hold taken since the
                    -- read above keeps the job too.
                    DELETE FROM jobs USING old WHERE jobs.id = old.id
                       AND NOT EXISTS (SELECT 1 FROM file_quota_reservations r WHERE r.id = jobs.id)
                       AND NOT EXISTS (
                           SELECT 1 FROM file_fences f WHERE f.holder_kind = 'index' AND f.holder_id = jobs.id
                       )
                       AND NOT EXISTS (SELECT 1 FROM file_content_claims c WHERE c.claim_token = $4 || jobs.id)
                    RETURNING 1
                )
                SELECT count(*)::integer FROM purged
                """,
                _TERMINAL_STATUSES,
                retention_days,
                batch_size,
                QUEUE_CONTENT_CLAIM_TOKEN_PREFIX,
            )
        return QueueSweepResult(
            lock_acquired=True,
            reclaimed=reclaimed,
            sent_solo=sent_solo,
            poisoned=tuple(poisoned),
            cancelled=cancelled,
            committed=committed,
            released_slots=released_slots,
            released_fences=released_fences,
            released_claims=released_claims,
            tokens_cleared=tokens_cleared,
            purged=purged,
        )

    @staticmethod
    async def _sweep_repair(connection: asyncpg.Connection, repair: Callable[[], Awaitable[Any]]) -> Any:
        """Run one of the sweeper's repairs in a savepoint; ``None`` when it had to skip.

        An earlier repair of the round may already hold a user's row (through a
        slot release), so a later one waits on no lock (``skip_locked``): one
        that finds a lock held raises :class:`SlotReleaseBusyError`, and the
        savepoint drops what it changed, the locks it took included, until the
        next round. A repair that returns, done or skipped, keeps its locks
        until the round commits; none of them is one a lock holder waits on.
        """
        try:
            async with connection.transaction():
                return await repair()
        except SlotReleaseBusyError:
            return None

    async def _cancel_orphan(self, connection: asyncpg.Connection, job: asyncpg.Record) -> bool:
        """Cancel one queued job of a deleted partition, for the sweeper; ``False`` when its locks are busy."""
        if not await self._try_lock_queue_file(connection, job["partition"], job["file_id"]):
            return False
        # And the creation lock, skipped if held: an enqueue into the
        # recreated partition holds it from before its fence insert, which a
        # fence lock can't see until it commits, to after it locks the key and
        # user this cancel takes, then this row.
        if job["file_id"] is not None and not await self._file_fence_repo.try_lock_creation(
            connection, job["partition"], job["file_id"]
        ):
            return False
        # Still the orphan the scan found, under its row lock: purged and its id
        # reused meanwhile, the row could be a job of a live partition.
        if not await connection.fetchval(
            """
            SELECT 1 FROM jobs j
             WHERE j.id = $1 AND j.status = 'QUEUED' AND j.lane IS NOT NULL
               AND j.partition = $2 AND j.file_id IS NOT DISTINCT FROM $3
               AND NOT EXISTS (
                   SELECT 1 FROM partitions p
                    WHERE p.partition = j.partition
                      AND p.id = j.partition_id
               )
               FOR UPDATE OF j SKIP LOCKED
            """,
            job["id"],
            job["partition"],
            job["file_id"],
        ):
            return False
        return await self._cancel_queued(connection, job["id"], DELETED_CODE, skip_locked=True)

    async def _reclaim_expired(self, connection: asyncpg.Connection, candidate: asyncpg.Record) -> str | None:
        """T8 for one expired lease, under the sweeper's advisory lock.

        The lease is read again under the job's row lock: a heartbeat that
        committed first wins (R9), and one that holds the row now is skipped
        until the next round. Only a solo run is charged (P3).
        """
        partition_held = await connection.fetchval(
            "SELECT 1 FROM partitions WHERE partition = $1 FOR KEY SHARE SKIP LOCKED", candidate["partition"]
        )
        partition_gone = False
        if partition_held is None:
            # Locked by a partition delete (next round), or gone already.
            partition_gone = not await connection.fetchval(
                "SELECT EXISTS (SELECT 1 FROM partitions WHERE partition = $1)", candidate["partition"]
            )
            if not partition_gone:
                return None
        if candidate["file_id"] is not None:
            # A commit or a settle holds it: that worker is finishing; next round.
            if not await connection.fetchval(
                """
                SELECT NOT EXISTS (SELECT 1 FROM file_fences WHERE partition_name = $1 AND file_id = $2)
                    OR EXISTS (
                        SELECT 1 FROM file_fences WHERE partition_name = $1 AND file_id = $2
                           FOR UPDATE SKIP LOCKED
                    )
                """,
                candidate["partition"],
                candidate["file_id"],
            ):
                return None
        row = await connection.fetchrow(
            """
            SELECT id, failures, max_attempts, run_alone, cancel_requested, cancel_reason, first_failed_at,
                   object_key, error, error_reason, error_code, clock_timestamp() AS now
              FROM jobs
             WHERE id = $1 AND status = 'SERIALIZING' AND lease_expires_at < clock_timestamp()
               FOR UPDATE SKIP LOCKED
            """,
            candidate["id"],
        )
        if row is None:
            return None

        async def end(status: DocumentStatus, code: str, *, charge: bool, error: str | None = None) -> None:
            await self._end_job(
                connection,
                job_id=row["id"],
                status=status,
                error=error,
                error_reason=error,
                error_code=code,
                charge=charge,
                token_guard=None,
                skip_locked=True,
            )
            if row["object_key"] is not None:
                # Its worker, which settles the upload once the job ends, is
                # gone: the cleanup removes it once nothing uses it, as for a
                # cancelled queued job. Without the key's lock, as a delete's
                # cancel records them: the cleanup takes it and reads again.
                await connection.execute(
                    """
                    INSERT INTO queue_superseded_uploads (job_id, object_key) VALUES ($1, $2)
                    ON CONFLICT (job_id) DO NOTHING
                    """,
                    row["id"],
                    row["object_key"],
                )

        if not partition_gone and await self._committed_by(
            connection, candidate["partition"], candidate["file_id"], row["id"]
        ):
            if await self._deleting(connection, candidate["partition"], candidate["file_id"]):
                # Its file is being deleted (D20): ended, not put back to
                # index the deleted file again once the catalog row is gone.
                await end(DocumentStatus.CANCELLED, DELETED_CODE, charge=False)
                return "cancelled"
            # A committed job is never charged nor poisoned, solo or not, and a
            # cancel after its commit is a no-op (I8); the next attempt finishes
            # what is left (R8). A shared crash goes back at once, as T8 does;
            # a solo one, which only this job can have caused, waits with the
            # dependency delay instead of the backoff a charge would bring.
            first_failed_at = row["first_failed_at"]
            available_at = row["now"]
            if row["run_alone"]:
                first_failed_at = first_failed_at or row["now"]
                waited = (row["now"] - first_failed_at).total_seconds()
                available_at = row["now"] + timedelta(seconds=_dependency_delay(waited))
            await self._requeue(
                connection,
                job_id=row["id"],
                error=row["error"],
                error_reason=row["error_reason"],
                error_code=row["error_code"],
                charge=False,
                first_failed_at=first_failed_at,
                run_alone=True,
                available_at=available_at,
                clear_cancel=True,
            )
            return "committed"
        if row["cancel_requested"]:
            await end(DocumentStatus.CANCELLED, row["cancel_reason"] or CANCELLED_CODE, charge=False)
            return "cancelled"
        if partition_gone:
            await end(DocumentStatus.CANCELLED, DELETED_CODE, charge=False)
            return "cancelled"
        if row["run_alone"]:
            failures = row["failures"] + 1
            if failures >= row["max_attempts"]:
                await end(
                    DocumentStatus.FAILED,
                    POISON,
                    charge=True,
                    error=f"Its worker died during {failures} solo runs (lease expired)",
                )
                return "poisoned"
            await self._requeue(
                connection,
                job_id=row["id"],
                # A crash records nothing of its own: the last failure's text,
                # and the start of an outage the job was waiting out, stay. Not
                # its code: with this delay it would read as one more failure of
                # that service (``queue_lane_health``).
                error=row["error"],
                error_reason=row["error_reason"],
                error_code=None,
                charge=True,
                first_failed_at=row["first_failed_at"],
                run_alone=True,
                available_at=row["now"] + timedelta(seconds=_retry_backoff(failures)),
            )
            return "reclaimed"
        # A shared run: the crash may be another job's. Uncharged, once more
        # alone, so the next crash is this job's own.
        await self._requeue(
            connection,
            job_id=row["id"],
            error=row["error"],
            error_reason=row["error_reason"],
            error_code=row["error_code"],
            charge=False,
            first_failed_at=row["first_failed_at"],
            run_alone=True,
            available_at=row["now"],
        )
        return "solo"

    async def pending_vector_removals(self, *, limit: int = 100) -> list[tuple[str, str, str]]:
        rows = await self.pool.fetch(
            """
            SELECT id, partition, file_id
              FROM jobs
             WHERE vector_removal_pending AND lane IS NOT NULL AND file_id IS NOT NULL
               -- A committed job cancelled by its file's delete: its
               -- chunks are the file's live revision until the delete removes
               -- the catalog row, and stay if the delete never gets there. An
               -- ended job's commit can't come back, so this only ever opens.
               AND NOT EXISTS (
                   SELECT 1 FROM files
                    WHERE files.partition_name = jobs.partition AND files.file_id = jobs.file_id
                      AND files.indexed_by_job = jobs.id
               )
             ORDER BY id
             LIMIT $1
            """,
            limit,
        )
        return [(row["id"], row["partition"], row["file_id"]) for row in rows]

    async def complete_vector_removal(self, job_id: str) -> bool:
        done = await self.pool.fetchval(
            """
            UPDATE jobs SET vector_removal_pending = false
             WHERE id = $1 AND vector_removal_pending AND status = ANY($2::text[])
            RETURNING 1
            """,
            job_id,
            _TERMINAL_STATUSES,
        )
        return done is not None

    async def get_queue_callback(self, job_id: str) -> QueueCallback | None:
        row = await self.pool.fetchrow(
            """
            SELECT id, partition, file_id, status, error_code, payload
              FROM jobs
             WHERE id = $1 AND lane IS NOT NULL AND status IN ('COMPLETED', 'FAILED')
               AND payload ->> 'callback_url' IS NOT NULL
               AND NOT COALESCE((payload ->> 'callback_done')::boolean, false)
            """,
            job_id,
        )
        if row is None or row["file_id"] is None:
            return None
        payload = row["payload"] or {}
        token: str | None = None
        encrypted = payload.get("callback_token_encrypted")
        if encrypted is not None:
            try:
                token = queue_callback_cipher().decrypt(encrypted.encode()).decode()
            except InvalidToken:
                # Its key was rotated out: send without credentials rather
                # than not at all, as a client without a token gets it.
                token = None
        failed = row["status"] == DocumentStatus.FAILED.value
        metadata = payload.get("metadata")
        return QueueCallback(
            job_id=row["id"],
            callback_url=payload["callback_url"],
            partition=row["partition"],
            file_id=row["file_id"],
            status="error" if failed else "success",
            metadata=metadata if isinstance(metadata, dict) else {},
            callback_token=token,
            failure=failure_for_code(row["error_code"] or UNEXPECTED) if failed else None,
        )

    async def clear_queue_callback_token(self, job_id: str) -> bool:
        cleared = await self.pool.fetchval(
            """
            UPDATE jobs SET payload = (payload - 'callback_token_encrypted') || '{"callback_done": true}'
             WHERE id = $1 AND lane IS NOT NULL AND status = ANY($2::text[])
            RETURNING 1
            """,
            job_id,
            _TERMINAL_STATUSES,
        )
        return cleared is not None

    async def record_ray_callback(
        self,
        job_id: str,
        *,
        callback_url: str,
        callback_token: str | None,
        metadata: dict[str, Any],
    ) -> bool:
        kept: dict[str, Any] = {"callback_url": callback_url, "callback_metadata": metadata}
        if callback_token is not None:
            # Before the statement: without a key this raises, and nothing is kept.
            kept["callback_token_encrypted"] = queue_callback_cipher().encrypt(callback_token.encode()).decode()
        recorded = await self.pool.fetchval(
            """
            UPDATE jobs SET payload = COALESCE(payload, '{}'::jsonb) || $2::jsonb
             WHERE id = $1 AND lane IS NULL AND status <> ALL($3::text[])
            RETURNING 1
            """,
            job_id,
            # The same JSON asyncpg writes: a value it can't encode fails here, not in the statement.
            json.loads(json.dumps(kept, allow_nan=False)),
            _TERMINAL_STATUSES,
        )
        return recorded is not None

    async def claim_ray_failure_callbacks(self, *, limit: int = 32) -> RayCallbackClaim:
        if limit <= 0:
            raise ValueError("limit must be positive.")
        rows = await self.pool.fetch(
            """
            WITH taken AS (
                SELECT id, partition, file_id, error_code, payload, created_at,
                       payload ? 'callback_due' AND completed_at > clock_timestamp() - $2::interval AS fresh
                  FROM jobs
                 -- The predicate of ix_jobs_ray_callback: a due row keeps its
                 -- URL until claimed (only a kept one is marked due).
                 WHERE lane IS NULL AND payload ? 'callback_url'
                   AND status = ANY($3::text[])
                   -- callback_due is set only for a task failed with no worker
                   -- to send its callback; one its worker failed sent its own.
                   -- A URL on any other settled row is a leftover (an earlier
                   -- release's settle, a rollback): it goes once stale.
                   AND (payload ? 'callback_due' OR completed_at < clock_timestamp() - $2::interval)
                 ORDER BY completed_at, id
                 LIMIT $1
                 -- Every sweeper (API replicas, queue workers) and the tracker
                 -- may claim at once: each row goes to one.
                   FOR UPDATE SKIP LOCKED
            ),
            claimed AS (
                UPDATE jobs
                   SET payload = (jobs.payload - ARRAY['callback_url', 'callback_token_encrypted',
                                                       'callback_metadata', 'callback_due'])
                                 || '{"callback_done": true}'
                  FROM taken WHERE jobs.id = taken.id AND jobs.payload ? 'callback_url'
                RETURNING jobs.id
            )
            -- What taken read, before the update dropped it: what the send needs.
            SELECT taken.id, taken.partition, taken.file_id, taken.error_code, taken.payload,
                   taken.fresh AND NOT EXISTS (
                       -- The client uploaded the file again since: that task
                       -- tells it how this one ended, and an error now would
                       -- read as that one's.
                       SELECT 1 FROM jobs newer
                        WHERE newer.partition = taken.partition AND newer.file_id = taken.file_id
                          AND newer.created_at > taken.created_at
                   ) AS send
              FROM taken JOIN claimed ON claimed.id = taken.id
             ORDER BY taken.id
            """,
            limit,
            _RAY_FAILURE_CALLBACK_MAX_AGE,
            _TERMINAL_STATUSES,
        )
        callbacks: list[QueueCallback] = []
        for row in rows:
            if not row["send"]:
                continue
            # Per row: the claim has committed, so one malformed row must not
            # cost the rest of the batch their callback.
            try:
                callback = self._ray_failure_callback(row)
            except Exception as exc:  # noqa: BLE001 - its claim already gave up on it
                logger.warning(
                    "Ray task's failure callback could not be read; not sent",
                    job_id=row["id"],
                    error_type=type(exc).__name__,
                )
                continue
            if callback is not None:
                callbacks.append(callback)
        return RayCallbackClaim(claimed=len(rows), callbacks=callbacks)

    @staticmethod
    def _ray_failure_callback(row: asyncpg.Record) -> QueueCallback | None:
        payload = row["payload"] or {}
        callback_url = payload.get("callback_url")
        if not callback_url or row["file_id"] is None:
            return None
        token: str | None = None
        encrypted = payload.get("callback_token_encrypted")
        if encrypted is not None:
            try:
                token = queue_callback_cipher().decrypt(encrypted.encode()).decode()
            except (InvalidToken, ConfigError):
                # Its key was rotated out, or this process has none: send
                # without credentials rather than not at all, as a queue
                # job's callback is.
                logger.warning("Ray task's callback token could not be decrypted; sending without it", job_id=row["id"])
        metadata = payload.get("callback_metadata")
        return QueueCallback(
            job_id=row["id"],
            callback_url=callback_url,
            partition=row["partition"],
            file_id=row["file_id"],
            status="error",
            metadata=metadata if isinstance(metadata, dict) else {},
            callback_token=token,
            failure=failure_for_code(row["error_code"] or UNEXPECTED),
        )

    async def drop_ray_callback(self, job_id: str) -> bool:
        dropped = await self.pool.fetchval(
            """
            UPDATE jobs
               SET payload = payload - ARRAY['callback_url', 'callback_token_encrypted',
                                             'callback_metadata', 'callback_due']
             WHERE id = $1 AND lane IS NULL AND payload ?| ARRAY['callback_url', 'callback_due']
            RETURNING 1
            """,
            job_id,
        )
        return dropped is not None

    async def drop_ray_callbacks_for(self, partition: str, file_id: str | None = None) -> int:
        return await drop_ray_callbacks_on_conn(self.pool, partition, file_id)

    async def upsert_job(self, job: IndexationJob, *, owes_failure_callback: bool = False) -> IndexationJob:
        if job.lane is not None:
            raise ValueError("Queue jobs must be written through enqueue")

        row = await self.pool.fetchrow(
            f"""
            INSERT INTO jobs (
                id, partition, file_id, user_id, status, error, error_reason,
                started_at, completed_at, degraded_stages, filename, stage_tracking_version
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12)
            ON CONFLICT (id) DO UPDATE SET
                -- A settled job never reopens, mirroring TaskStateManager.
                status = CASE
                    WHEN jobs.status = ANY($13::text[]) THEN jobs.status
                    ELSE EXCLUDED.status
                END,
                -- The outcome is decided by whichever write settled the row, and
                -- the three fields that describe it move together. Freezing the
                -- status alone lets a FAILED write that lost the cancel race
                -- staple its traceback onto a row reading CANCELLED.
                error = CASE
                    WHEN jobs.status = ANY($13::text[]) THEN jobs.error
                    ELSE COALESCE(EXCLUDED.error, jobs.error)
                END,
                error_reason = CASE
                    WHEN jobs.status = ANY($13::text[]) THEN jobs.error_reason
                    ELSE COALESCE(EXCLUDED.error_reason, jobs.error_reason)
                END,
                completed_at = CASE
                    WHEN jobs.status = ANY($13::text[]) THEN jobs.completed_at
                    ELSE COALESCE(jobs.completed_at, EXCLUDED.completed_at)
                END,
                degraded_stages = CASE
                    WHEN jobs.status = ANY($13::text[]) THEN jobs.degraded_stages
                    ELSE EXCLUDED.degraded_stages
                END,
                -- Instrumentation evidence is monotonic: a positive v1
                -- observation upgrades a legacy marker, while a delayed old
                -- worker cannot erase a value already established.
                stage_tracking_version = CASE
                    WHEN jobs.stage_tracking_version = 1 OR EXCLUDED.stage_tracking_version = 1 THEN 1
                    ELSE COALESCE(jobs.stage_tracking_version, EXCLUDED.stage_tracking_version)
                END,
                -- The write that settles the task drops the callback the dispatch
                -- kept (record_ray_callback): its worker sends its own, and a URL
                -- or a token must not outlive their use. A new row has no payload.
                -- A row already failed for want of a worker keeps what that
                -- failure owes (claim_ray_failure_callbacks), but for a late
                -- COMPLETED or CANCELLED report: the worker was alive after all
                -- and sent its success callback, or a cancel that sends none won,
                -- so an error callback not yet sent would contradict it. A late
                -- FAILED report keeps it: it doesn't show a callback went out (the
                -- tracker also writes failures no worker reported), and a worker
                -- that did send one dropped it first (drop_ray_callback).
                -- A failure the task-state actor decided ($14) had no worker to
                -- send anything: that settle owes the kept callback instead.
                payload = CASE
                    WHEN $14::boolean AND jobs.status <> ALL($13::text[]) AND EXCLUDED.status = 'FAILED'
                    THEN CASE WHEN jobs.payload ? 'callback_url'
                              THEN jobs.payload || '{{"callback_due": true}}'
                              ELSE jobs.payload END
                    WHEN jobs.status <> ALL($13::text[]) AND EXCLUDED.status = ANY($13::text[])
                    THEN jobs.payload - ARRAY['callback_url', 'callback_token_encrypted', 'callback_metadata']
                    WHEN jobs.status = 'FAILED' AND EXCLUDED.status IN ('COMPLETED', 'CANCELLED')
                    THEN jobs.payload - ARRAY['callback_url', 'callback_token_encrypted', 'callback_metadata',
                                              'callback_due']
                    ELSE jobs.payload
                END,
                -- The code that failure's callback carries, by the rule of
                -- fail_orphaned_jobs: a row still QUEUED had no worker start it.
                -- The worker-reported failures keep theirs unset, as before.
                error_code = CASE
                    WHEN $14::boolean AND jobs.status <> ALL($13::text[]) AND EXCLUDED.status = 'FAILED'
                    THEN CASE WHEN jobs.status = 'QUEUED' THEN $15::text ELSE $16::text END
                    ELSE jobs.error_code
                END,
                -- First stamp wins: a retried transition must not restart the
                -- clock queue wait is measured against.
                started_at = COALESCE(jobs.started_at, EXCLUDED.started_at),
                file_id = COALESCE(EXCLUDED.file_id, jobs.file_id),
                filename = COALESCE(EXCLUDED.filename, jobs.filename),
                -- user_id is set once, at insert, and the foreign key owns it
                -- from then on. Deleting a user nulls it via ON DELETE SET NULL,
                -- and a later worker write still carries the old id, so taking
                -- EXCLUDED.user_id here would re-point the row at a user that no
                -- longer exists. Postgres rejects the whole upsert for that, the
                -- caller swallows it as a best-effort history write, and the
                -- terminal status is silently lost.
                updated_at = now()
            WHERE jobs.lane IS NULL
            RETURNING {_COLUMNS}
            """,
            job.id,
            job.partition,
            job.file_id,
            job.user_id,
            job.status.value,
            job.error[:_MAX_ERROR_CHARS] if job.error else None,
            job.error_reason,
            job.started_at,
            job.completed_at,
            job.degraded_stages,
            job.filename,
            job.stage_tracking_version,
            _TERMINAL_STATUSES,
            owes_failure_callback,
            INTERRUPTED,
            UNEXPECTED,
        )
        if row is None:
            raise ValueError("Queue jobs must be written through enqueue")
        return self._row_to_job(row)

    async def get_job(self, job_id: str, *, _connection: asyncpg.Connection | None = None) -> IndexationJob | None:
        row = await (_connection if _connection is not None else self.pool).fetchrow(
            f"SELECT {_COLUMNS} FROM jobs WHERE id = $1", job_id
        )
        return self._row_to_job(row) if row is not None else None

    async def get_jobs(self, job_ids: list[str]) -> list[IndexationJob]:
        if not job_ids:
            return []
        rows = await self.pool.fetch(
            f"SELECT {_COLUMNS} FROM jobs WHERE id = ANY($1::text[])",
            job_ids,
        )
        return [self._row_to_job(row) for row in rows]

    async def list_jobs(
        self,
        *,
        statuses: list[str] | None = None,
        user_id: int | None = None,
        offset: int = 0,
        limit: int | None = 50,
    ) -> list[IndexationJob]:
        """List the newest matching rows. Filtering happens here, before the
        limit, so a status query cannot be crowded out by newer rows."""
        rows = await self.pool.fetch(
            f"""
            SELECT {_COLUMNS} FROM jobs
            WHERE ($1::text[] IS NULL OR status = ANY($1::text[]))
              AND ($2::int IS NULL OR user_id = $2)
            ORDER BY created_at DESC
            OFFSET $3 LIMIT $4
            """,
            statuses,
            user_id,
            max(0, offset),
            max(1, limit) if limit is not None else None,
        )
        return [self._row_to_job(row) for row in rows]

    async def list_jobs_by_stage_order(
        self,
        *,
        statuses: list[str] | None = None,
        user_id: int | None = None,
        exclude_task_ids: list[str] | None = None,
        offset: int = 0,
        limit: int = 50,
        _connection: asyncpg.Connection | None = None,
    ) -> list[IndexationJob]:
        """Page durable tasks in the same order used by the jobs UI."""
        connection = _connection if _connection is not None else self.pool
        rows = await connection.fetch(
            f"""
            SELECT {_QUALIFIED_COLUMNS} FROM jobs
            LEFT JOIN job_stage_state AS stage_progress
              ON stage_progress.task_id = jobs.id AND stage_progress.has_summary
            WHERE ($1::text[] IS NULL OR jobs.status = ANY($1::text[]))
              AND ($2::int IS NULL OR jobs.user_id = $2)
              AND NOT EXISTS (
                    SELECT 1
                    FROM unnest($3::text[]) AS excluded_task_ids(task_id)
                    WHERE excluded_task_ids.task_id = jobs.id
              )
            ORDER BY
                CASE
                    WHEN jobs.status = 'SERIALIZING' AND (
                        stage_progress.current_stage_id = ANY($6::text[])
                        OR (
                            stage_progress.phase = ANY($7::text[])
                            AND stage_progress.position_score > 0
                        )
                    ) THEN 0
                    WHEN jobs.status = 'SERIALIZING' THEN 1
                    WHEN jobs.status = 'QUEUED' THEN 2
                    WHEN jobs.status = ANY($8::text[]) THEN 3
                    ELSE 4
                END,
                CASE
                    WHEN jobs.status = 'SERIALIZING' AND (
                        stage_progress.current_stage_id = ANY($6::text[])
                        OR (
                            stage_progress.phase = ANY($7::text[])
                            AND stage_progress.position_score > 0
                        )
                    ) THEN stage_progress.position_score
                    ELSE 0
                END DESC,
                CASE
                    WHEN jobs.status = ANY($8::text[]) THEN -EXTRACT(EPOCH FROM jobs.created_at)
                    ELSE EXTRACT(EPOCH FROM jobs.created_at)
                END ASC,
                jobs.id ASC
            OFFSET $4 LIMIT $5
            """,
            statuses,
            user_id,
            exclude_task_ids or [],
            max(0, offset),
            max(1, limit),
            list(STAGE_VALUES),
            ["between_stages", "finalizing"],
            _TERMINAL_STATUSES,
        )
        return [self._row_to_job(row) for row in rows]

    async def list_task_page_by_stage_order(
        self,
        *,
        statuses: list[str] | None = None,
        user_id: int | None = None,
        actor_overlays: list[tuple[str, str | None, datetime | None]],
        offset: int = 0,
        limit: int = 50,
        _connection: asyncpg.Connection | None = None,
    ) -> list[tuple[str, IndexationJob | None]]:
        """Page durable and actor-overlay rows together without widening the result window."""
        if not actor_overlays:
            jobs = await self.list_jobs_by_stage_order(
                statuses=statuses,
                user_id=user_id,
                exclude_task_ids=[],
                offset=offset,
                limit=limit,
                _connection=_connection,
            )
            return [(job.id, job) for job in jobs]

        actor_task_ids = [task_id for task_id, _, _ in actor_overlays]
        actor_states = [state for _, state, _ in actor_overlays]
        actor_created_at = [created_at for _, _, created_at in actor_overlays]
        connection = _connection if _connection is not None else self.pool
        rows = await connection.fetch(
            f"""
            WITH actor_overlays AS (
                SELECT * FROM unnest($3::text[], $4::text[], $5::timestamptz[])
                    AS actor(task_id, status, created_at)
            ),
            durable_candidates AS (
                SELECT jobs.id AS task_id, jobs.status, jobs.created_at,
                       stage_progress.current_stage_id, stage_progress.phase, stage_progress.position_score
                FROM jobs
                LEFT JOIN job_stage_state AS stage_progress
                  ON stage_progress.task_id = jobs.id AND stage_progress.has_summary
                WHERE ($1::text[] IS NULL OR jobs.status = ANY($1::text[]))
                  AND ($2::int IS NULL OR jobs.user_id = $2)
                  AND NOT EXISTS (
                        SELECT 1 FROM actor_overlays AS actor WHERE actor.task_id = jobs.id
                  )
            ),
            actor_candidates AS (
                SELECT actor.task_id, actor.status,
                       COALESCE(jobs.created_at, actor.created_at) AS created_at,
                       stage_progress.current_stage_id, stage_progress.phase, stage_progress.position_score
                FROM actor_overlays AS actor
                LEFT JOIN jobs ON jobs.id = actor.task_id
                LEFT JOIN job_stage_state AS stage_progress
                  ON stage_progress.task_id = actor.task_id AND stage_progress.has_summary
                WHERE ($1::text[] IS NULL OR actor.status = ANY($1::text[]))
            ),
            candidates AS (
                SELECT * FROM durable_candidates
                UNION ALL
                SELECT * FROM actor_candidates
            ),
            page AS MATERIALIZED (
                SELECT * FROM candidates
                ORDER BY
                    CASE
                        WHEN status = 'SERIALIZING' AND (
                            current_stage_id = ANY($8::text[])
                            OR (phase = ANY($9::text[]) AND position_score > 0)
                        ) THEN 0
                        WHEN status = 'SERIALIZING' THEN 1
                        WHEN status = 'QUEUED' THEN 2
                        WHEN status = ANY($10::text[]) THEN 3
                        ELSE 4
                    END,
                    CASE
                        WHEN status = 'SERIALIZING' AND (
                            current_stage_id = ANY($8::text[])
                            OR (phase = ANY($9::text[]) AND position_score > 0)
                        ) THEN position_score
                        ELSE 0
                    END DESC,
                    CASE
                        WHEN status = ANY($10::text[]) THEN -EXTRACT(EPOCH FROM created_at)
                        ELSE EXTRACT(EPOCH FROM created_at)
                    END ASC,
                    task_id ASC
                OFFSET $6 LIMIT $7
            )
            SELECT page.task_id,
                   to_jsonb(history)::text AS job_json
            FROM page
            LEFT JOIN LATERAL (
                SELECT {_COLUMNS} FROM jobs WHERE jobs.id = page.task_id
            ) AS history ON TRUE
            ORDER BY
                CASE
                    WHEN page.status = 'SERIALIZING' AND (
                        page.current_stage_id = ANY($8::text[])
                        OR (page.phase = ANY($9::text[]) AND page.position_score > 0)
                    ) THEN 0
                    WHEN page.status = 'SERIALIZING' THEN 1
                    WHEN page.status = 'QUEUED' THEN 2
                    WHEN page.status = ANY($10::text[]) THEN 3
                    ELSE 4
                END,
                CASE
                    WHEN page.status = 'SERIALIZING' AND (
                        page.current_stage_id = ANY($8::text[])
                        OR (page.phase = ANY($9::text[]) AND page.position_score > 0)
                    ) THEN page.position_score
                    ELSE 0
                END DESC,
                CASE
                    WHEN page.status = ANY($10::text[]) THEN -EXTRACT(EPOCH FROM page.created_at)
                    ELSE EXTRACT(EPOCH FROM page.created_at)
                END ASC,
                page.task_id ASC
            """,
            statuses,
            user_id,
            actor_task_ids,
            actor_states,
            actor_created_at,
            max(0, offset),
            max(1, limit),
            list(STAGE_VALUES),
            ["between_stages", "finalizing"],
            _TERMINAL_STATUSES,
        )
        page: list[tuple[str, IndexationJob | None]] = []
        for row in rows:
            job_json = row["job_json"]
            job = self._row_to_job(json.loads(job_json)) if job_json is not None else None
            page.append((row["task_id"], job))
        return page

    async def get_job_list_metadata(
        self,
        *,
        statuses: list[str] | None = None,
        user_id: int | None = None,
    ) -> tuple[int, dict[str, int]]:
        rows = await self.pool.fetch(
            """
            SELECT partition, COUNT(*)::int AS count FROM jobs
            WHERE ($1::text[] IS NULL OR status = ANY($1::text[]))
              AND ($2::int IS NULL OR user_id = $2)
            GROUP BY partition
            """,
            statuses,
            user_id,
        )
        partition_counts = {row["partition"]: int(row["count"]) for row in rows}
        return sum(partition_counts.values()), partition_counts

    async def get_job_list_metadata_with_actor_rows(
        self,
        *,
        statuses: list[str] | None = None,
        user_id: int | None = None,
        actor_task_ids: list[str],
        _connection: asyncpg.Connection | None = None,
    ) -> tuple[int, dict[str, int], dict[str, tuple[str, str | None]]]:
        """Read counts and actor-held durable states from one PostgreSQL snapshot."""
        connection = _connection if _connection is not None else self.pool
        rows = await connection.fetch(
            """
            WITH matching_partitions AS (
                SELECT partition, COUNT(*)::int AS count
                FROM jobs
                WHERE ($1::int IS NULL OR user_id = $1)
                  AND ($2::text[] IS NULL OR status = ANY($2::text[]))
                GROUP BY partition
            )
            SELECT 'partition'::text AS row_type, partition, count, NULL::text AS id, NULL::text AS status
            FROM matching_partitions
            UNION ALL
            SELECT 'actor'::text AS row_type, partition, 0::int AS count, id, status
            FROM jobs
            WHERE ($1::int IS NULL OR user_id = $1)
              AND id = ANY($3::text[])
            """,
            user_id,
            statuses,
            actor_task_ids,
        )
        partition_counts: dict[str, int] = {}
        actor_rows: dict[str, tuple[str, str | None]] = {}
        for row in rows:
            if row["row_type"] == "partition":
                partition_counts[row["partition"]] = int(row["count"])
            else:
                actor_rows[row["id"]] = (row["status"], row["partition"])
        return sum(partition_counts.values()), partition_counts, actor_rows

    async def check_queue_readable(self) -> None:
        # Through the queue's partial index: cheap however many jobs there are.
        await self.pool.fetchval("SELECT 1 FROM jobs WHERE lane IS NOT NULL AND status = 'QUEUED' LIMIT 1")

    async def count_jobs(self, *, exclude_ids: Sequence[str] = ()) -> dict[str, int]:
        rows = await self.pool.fetch(
            "SELECT status, COUNT(*)::int AS count FROM jobs WHERE id <> ALL($1::text[]) GROUP BY status",
            list(exclude_ids),
        )
        return {row["status"]: int(row["count"]) for row in rows}

    async def _fetch_without_jit(self, query: str, *args: Any) -> list[asyncpg.Record]:
        """For the scrape's queries. Without statistics on a small table they join, their
        estimated cost makes Postgres compile them each time, about 400 ms for nothing."""
        async with self.pool.acquire() as connection, connection.transaction(readonly=True):
            await connection.execute("SET LOCAL jit = off")
            return await connection.fetch(query, *args)

    async def queue_lane_stats(self) -> dict[str, QueueLaneStats]:
        # The depth is one pass over the QUEUED queue jobs. The age needs only
        # the oldest claimable job, across every priority (a claim takes the
        # highest priority first), so it doesn't evaluate the claim's
        # conditions (a fence probe, the payload) on every queued job, which
        # takes seconds on a deep queue (#1703): it walks each lane in
        # ``available_at`` order and stops at the first claimable one. The
        # claim's index has the priority before ``available_at``, so ``heads``
        # hops from one priority of the lane to the next and each is walked on
        # its own. ``statement_timestamp()``, the moment of the scrape: unlike
        # ``clock_timestamp()`` it bounds the index scan, so the jobs still in
        # their retry delay aren't read either.
        #
        # The age skips what a claim would skip: a job in its retry delay, a
        # cancelled one, one whose partition was deleted (the sweeper cancels
        # it), and a replace whose fence another holder keeps. The depth still
        # counts every queued job.
        rows = await self._fetch_without_jit(
            """
            WITH RECURSIVE depths AS (
                SELECT lane, COUNT(*)::int AS queued
                  FROM jobs
                 WHERE status = 'QUEUED' AND lane IS NOT NULL
                 GROUP BY lane
            ),
            heads(lane, priority) AS (
                SELECT l.lane,
                       (SELECT MAX(j.priority) FROM jobs j WHERE j.status = 'QUEUED' AND j.lane = l.lane)
                  FROM unnest($2::text[]) AS l(lane)
                UNION ALL
                SELECT h.lane,
                       (SELECT MAX(j.priority) FROM jobs j
                         WHERE j.status = 'QUEUED' AND j.lane = h.lane AND j.priority < h.priority)
                  FROM heads h
                 WHERE h.priority IS NOT NULL
            ),
            oldest AS (
                SELECT h.lane, MIN(first.available_at) AS available_at
                  FROM heads h
                 CROSS JOIN LATERAL (
                       SELECT j.available_at
                         FROM jobs j
                        WHERE j.status = 'QUEUED' AND j.lane = h.lane AND j.priority = h.priority
                          AND j.available_at <= statement_timestamp() AND NOT j.cancel_requested
                          AND """
            + _partition_of_the_job_exists("j")
            + """
                          AND NOT ("""
            + _replace_behind_a_fence("j", "$1")
            + """)
                        ORDER BY j.available_at
                        LIMIT 1
                  ) first
                 GROUP BY h.lane
            )
            SELECT d.lane, d.queued,
                   EXTRACT(EPOCH FROM statement_timestamp() - o.available_at)::float8 AS oldest_waiting_seconds
              FROM depths d
              LEFT JOIN oldest o ON o.lane = d.lane
            """,
            _TERMINAL_STATUSES,
            list(QUEUE_LANES),
        )
        return {
            row["lane"]: QueueLaneStats(queued=row["queued"], oldest_waiting_seconds=row["oldest_waiting_seconds"])
            for row in rows
        }

    async def queue_lane_health(self) -> dict[str, QueueLaneHealth]:
        # The leases come from the partial index of running queue jobs, few at
        # any time. The other two read the queued jobs once each; only a job
        # that already ran (``attempt > 0``) can be committed or have failed,
        # so the catalog is asked about those alone. ``indexed_at`` is set when
        # the job begins writing the file: a little before the commit.
        #
        # An outage's age runs from the job's first dependency failure to its
        # last one, when it was requeued (``updated_at``), not to now: once the
        # service is back, a job that only waits for a free worker says nothing
        # about it. A worker that shuts down gives its jobs back with their last
        # error but no delay: ``available_at`` tells them from a new failure. A
        # crash in a solo run does bring a delay, so its requeue clears the code.
        rows = await self._fetch_without_jit(
            """
            WITH leases AS (
                SELECT lane,
                       (COUNT(*) FILTER (WHERE lease_expires_at < statement_timestamp()))::int AS expired,
                       EXTRACT(EPOCH FROM statement_timestamp() - MIN(heartbeat_at))::float8 AS heartbeat_lag
                  FROM jobs
                 WHERE status = 'SERIALIZING' AND lane IS NOT NULL
                 GROUP BY lane
            ),
            attempted AS (
                SELECT j.lane, j.status, j.first_failed_at, j.error_code, j.available_at, j.updated_at,
                       (SELECT f.indexed_at FROM files f
                         WHERE f.partition_name = j.partition AND f.file_id = j.file_id
                           AND f.indexed_by_job = j.id) AS indexed_at
                  FROM jobs j
                 WHERE j.status IN ('QUEUED', 'SERIALIZING') AND j.lane IS NOT NULL AND j.attempt > 0
            ),
            unfinished AS (
                SELECT lane,
                       (COUNT(*) FILTER (WHERE waiting))::int AS waiting,
                       EXTRACT(EPOCH FROM MAX(updated_at - first_failed_at) FILTER (WHERE waiting))::float8
                           AS oldest_waiting,
                       COUNT(indexed_at)::int AS committed,
                       EXTRACT(EPOCH FROM statement_timestamp() - MIN(indexed_at))::float8 AS oldest_committed
                  FROM (
                       SELECT *, status = 'QUEUED' AND first_failed_at IS NOT NULL AND error_code = $1
                                 AND available_at > updated_at AND indexed_at IS NULL AS waiting
                         FROM attempted
                  ) a
                 GROUP BY lane
            )
            SELECT COALESCE(l.lane, u.lane) AS lane, l.expired, l.heartbeat_lag,
                   u.waiting, u.oldest_waiting, u.committed, u.oldest_committed
              FROM leases l
              FULL JOIN unfinished u ON u.lane = l.lane
            """,
            DEPENDENCY_UNAVAILABLE,
        )
        return {
            row["lane"]: QueueLaneHealth(
                expired_leases=row["expired"] or 0,
                heartbeat_lag_seconds=max(0.0, row["heartbeat_lag"] or 0.0),
                waiting_on_dependency=row["waiting"] or 0,
                oldest_dependency_wait_seconds=max(0.0, row["oldest_waiting"] or 0.0),
                committed_unfinished=row["committed"] or 0,
                oldest_committed_unfinished_seconds=max(0.0, row["oldest_committed"] or 0.0),
            )
            for row in rows
        }

    async def get_job_states(
        self,
        *,
        statuses: list[str] | None = None,
        job_ids: list[str] | None = None,
    ) -> dict[str, str]:
        if statuses is None and job_ids is None:
            raise ValueError("get_job_states needs a status or task-ID filter")
        if (statuses is not None and not statuses) or (job_ids is not None and not job_ids):
            return {}
        rows = await self.pool.fetch(
            """
            SELECT id, status FROM jobs
            WHERE ($1::text[] IS NULL OR status = ANY($1::text[]))
              AND ($2::text[] IS NULL OR id = ANY($2::text[]))
            """,
            statuses,
            job_ids,
        )
        return {row["id"]: row["status"] for row in rows}

    async def write_stage_progress(
        self,
        *,
        events: Sequence[StageProgressEvent],
        summaries: Sequence[StageProgressSummary],
    ) -> StageProgressWriteResult:
        """Persist a bounded event batch without creating parent job rows."""
        if len(events) > _MAX_STAGE_BATCH_EVENTS:
            raise ValueError(f"at most {_MAX_STAGE_BATCH_EVENTS} stage events may be written at once")
        if len(summaries) > _MAX_STAGE_BATCH_EVENTS:
            raise ValueError(f"at most {_MAX_STAGE_BATCH_EVENTS} stage summaries may be written at once")

        events_by_task: dict[str, list[StageProgressEvent]] = {}
        for event in events:
            events_by_task.setdefault(event.task_id, []).append(event)
        summaries_by_task: dict[str, StageProgressSummary] = {}
        for summary in summaries:
            previous = summaries_by_task.get(summary.task_id)
            if previous is None or _summary_order(summary) > _summary_order(previous):
                summaries_by_task[summary.task_id] = summary

        task_ids = sorted(set(events_by_task) | set(summaries_by_task))
        if not task_ids:
            return StageProgressWriteResult()

        coverage: list[StageProgressCoverage] = []
        missing_parent_task_ids: list[str] = []
        conflicted_task_ids: set[str] = set()
        permanent_failed_task_ids: list[str] = []
        async with self.pool.acquire() as connection:
            async with connection.transaction():
                for task_id in task_ids:
                    task_conflicted_attempts: set[int] = set()
                    try:
                        # Serialize all writers for one task before reading its
                        # event coverage. The version marker below only updates
                        # once, so it cannot serve as a lock for later batches.
                        await connection.fetchrow("SELECT id FROM jobs WHERE id = $1 FOR UPDATE", task_id)
                        await connection.execute(
                            "UPDATE jobs SET stage_tracking_version = 1 WHERE id = $1 AND stage_tracking_version IS DISTINCT FROM 1",
                            task_id,
                        )
                    except asyncpg.ForeignKeyViolationError:
                        # A missing parent may be an expired job or a job write
                        # that never succeeded. Never resurrect it here.
                        missing_parent_task_ids.append(task_id)
                        coverage = [item for item in coverage if item.task_id != task_id]
                        continue
                    try:
                        # Keep each task isolated by its own savepoint. A bad
                        # event must not roll back valid tasks in this batch.
                        async with connection.transaction():
                            for event in sorted(
                                events_by_task.get(task_id, []), key=lambda item: (item.attempt, item.sequence)
                            ):
                                if await _insert_stage_event(connection, event):
                                    task_conflicted_attempts.add(event.attempt)

                            summary = summaries_by_task.get(task_id)
                            if summary is not None:
                                through = await _persisted_through_sequence(connection, task_id, summary.attempt)
                                await _upsert_stage_summary(
                                    connection,
                                    summary,
                                    persisted_through_sequence=through,
                                )

                            # Validate any complete invocation pairs after all
                            # out-of-order deliveries in this task group arrive.
                            event_attempts = {event.attempt for event in events_by_task.get(task_id, [])}
                            event_attempts.update(task_conflicted_attempts)
                            if summary is not None:
                                event_attempts.add(summary.attempt)
                            for attempt in event_attempts:
                                if await _has_conflicting_invocation_pair(connection, task_id, attempt):
                                    task_conflicted_attempts.add(attempt)
                                through = await _persisted_through_sequence(connection, task_id, attempt)
                                updated = await connection.fetchrow(
                                    """
                                    UPDATE job_stage_state
                                    SET persisted_through_sequence = GREATEST(persisted_through_sequence, $3),
                                        known_conflict = known_conflict OR $4,
                                        interrupted_invocation_id = CASE
                                            WHEN EXISTS (
                                                SELECT 1
                                                FROM job_stage_events AS event
                                                WHERE event.task_id = job_stage_state.task_id
                                                  AND event.attempt = job_stage_state.attempt
                                                  AND event.invocation_id = job_stage_state.interrupted_invocation_id
                                                  AND event.status IN ('completed', 'failed', 'cancelled')
                                            ) THEN NULL
                                            ELSE job_stage_state.interrupted_invocation_id
                                        END,
                                        updated_at = now()
                                    WHERE task_id = $1 AND attempt = $2
                                    RETURNING task_id
                                    """,
                                    task_id,
                                    attempt,
                                    through,
                                    attempt in task_conflicted_attempts,
                                )
                                if updated is None and attempt in task_conflicted_attempts:
                                    await _upsert_stage_conflict_marker(
                                        connection,
                                        task_id,
                                        attempt,
                                        persisted_through_sequence=through,
                                    )
                                coverage.append(
                                    StageProgressCoverage(
                                        task_id=task_id,
                                        attempt=attempt,
                                        persisted_through_sequence=through,
                                    )
                                )
                    except asyncpg.ForeignKeyViolationError:
                        # The savepoint rolls back this task only; continue the
                        # outer transaction so unrelated task writes commit.
                        missing_parent_task_ids.append(task_id)
                        coverage = [item for item in coverage if item.task_id != task_id]
                        continue
                    except (asyncpg.DataError, asyncpg.IntegrityConstraintViolationError):
                        # Data and constraint failures cannot recover on retry.
                        # The failed task is reported to the writer, while its
                        # sibling tasks remain eligible to commit.
                        permanent_failed_task_ids.append(task_id)
                        coverage = [item for item in coverage if item.task_id != task_id]
                        continue
                    if task_conflicted_attempts:
                        conflicted_task_ids.add(task_id)

        return StageProgressWriteResult(
            coverage=coverage,
            missing_parent_task_ids=missing_parent_task_ids,
            conflicted_task_ids=sorted(conflicted_task_ids),
            permanent_failed_task_ids=permanent_failed_task_ids,
        )

    async def get_stage_progress_summaries(self, task_ids: list[str]) -> dict[str, DurableStageProgress]:
        if not task_ids:
            return {}
        rows = await self.pool.fetch(
            f"SELECT {_STAGE_STATE_COLUMNS} FROM job_stage_state "
            "WHERE task_id = ANY($1::text[]) AND (has_summary OR known_conflict)",
            task_ids,
        )
        return {row["task_id"]: DurableStageProgress(**dict(row)) for row in rows}

    async def mark_stage_progress_interrupted(self, task_id: str) -> bool:
        """Persist worker settlement, then mark its open stage if one is present."""
        async with self.pool.acquire() as connection:
            async with connection.transaction():
                settled = await connection.fetchrow(
                    """
                    UPDATE jobs
                    SET stage_interruption_confirmed_attempt = GREATEST(
                        COALESCE((SELECT job_stage_state.attempt FROM job_stage_state WHERE task_id = jobs.id), 0),
                        COALESCE((SELECT MAX(job_stage_events.attempt) FROM job_stage_events WHERE task_id = jobs.id), 0),
                        1
                    )
                    WHERE id = $1 AND status IN ('FAILED', 'CANCELLED')
                    RETURNING stage_interruption_confirmed_attempt
                    """,
                    task_id,
                )
                if settled is None:
                    return False

                marked = await connection.fetchrow(
                    """
                    UPDATE job_stage_state AS stage
                    SET interrupted_invocation_id = stage.current_invocation_id,
                        updated_at = now()
                    WHERE stage.task_id = $1
                      AND stage.attempt = $2
                      AND stage.has_summary
                      AND stage.has_open_invocation
                      AND stage.current_invocation_id IS NOT NULL
                      AND stage.interrupted_invocation_id IS DISTINCT FROM stage.current_invocation_id
                      AND NOT EXISTS (
                          SELECT 1
                          FROM job_stage_events AS event
                          WHERE event.task_id = stage.task_id
                            AND event.attempt = stage.attempt
                            AND event.invocation_id = stage.current_invocation_id
                            AND event.status IN ('completed', 'failed', 'cancelled')
                      )
                    RETURNING stage.current_invocation_id
                    """,
                    task_id,
                    settled["stage_interruption_confirmed_attempt"],
                )
                return marked is not None

    async def get_latest_stage_ids(self, task_ids: list[str]) -> dict[str, str]:
        if not task_ids:
            return {}
        rows = await self.pool.fetch(
            """
            SELECT DISTINCT ON (task_id) task_id, stage_id
            FROM job_stage_events
            WHERE task_id = ANY($1::text[])
            ORDER BY task_id, attempt DESC, sequence DESC
            """,
            task_ids,
        )
        return {row["task_id"]: row["stage_id"] for row in rows}

    async def get_stage_progress_events(
        self,
        task_id: str,
        *,
        before: StageProgressEventCursor | None = None,
        limit: int = 100,
    ) -> StageProgressEventPage:
        if not 1 <= limit <= _MAX_STAGE_HISTORY_PAGE:
            raise ValueError(f"stage history page limit must be between 1 and {_MAX_STAGE_HISTORY_PAGE}")
        rows = await self.pool.fetch(
            f"""
            SELECT {_STAGE_EVENT_COLUMNS} FROM job_stage_events
            WHERE task_id = $1
              AND ($2::int IS NULL OR (attempt, sequence) < ($2, $3))
            ORDER BY attempt DESC, sequence DESC
            LIMIT $4
            """,
            task_id,
            before.attempt if before else None,
            before.sequence if before else None,
            limit + 1,
        )
        has_more = len(rows) > limit
        page_rows = rows[:limit]
        page_rows.reverse()
        events = [StageProgressEvent(**dict(row)) for row in page_rows]
        cursor = None
        if has_more and events:
            oldest = events[0]
            cursor = StageProgressEventCursor(attempt=oldest.attempt, sequence=oldest.sequence)
        return StageProgressEventPage(events=events, has_more=has_more, next_cursor=cursor)

    async def fail_orphaned_jobs(self, *, active_ids: list[str], error: str, before: datetime) -> int:
        return await self.pool.fetchval(
            f"""
            WITH failed AS (
                UPDATE jobs
                SET status = 'FAILED', error = $1, error_reason = $1,
                    -- By the status the restart found (the row's, before this
                    -- update). Still QUEUED: as far as we know no worker had
                    -- started it, so a resend can succeed.
                    -- Close to, not proof of, "never started": the SERIALIZING
                    -- write is best effort, so a worker may have begun without
                    -- recording it. Any later status: as a dead worker's
                    -- failure (classify_failure), the file may be what killed
                    -- it, an out-of-memory kill most of all, so a resend is not
                    -- known to be safe.
                    error_code = CASE WHEN status = 'QUEUED' THEN $5::text ELSE $6::text END,
                    payload = {_RAY_CALLBACK_DUE},
                    completed_at = now(), updated_at = now()
                WHERE lane IS NULL
                  AND status <> ALL($2::text[])
                  AND id <> ALL($3::text[])
                  AND updated_at < $4
                RETURNING 1
            )
            SELECT COUNT(*)::int FROM failed
            """,
            error[:_MAX_ERROR_CHARS],
            _TERMINAL_STATUSES,
            list(active_ids),
            before,
            INTERRUPTED,
            UNEXPECTED,
        )

    async def fail_abandoned_ray_jobs(self, *, error: str, before: datetime, limit: int = 100) -> int:
        if limit <= 0:
            raise ValueError("limit must be positive.")
        failed = 0
        async with self.pool.acquire() as connection, connection.transaction():
            if not await connection.fetchval("SELECT pg_try_advisory_xact_lock($1)", _SWEEPER_LOCK_KEY):
                return 0
            candidates = await connection.fetch(
                """
                SELECT id, partition, file_id FROM jobs
                 WHERE lane IS NULL AND status IN ('QUEUED', 'SERIALIZING') AND updated_at < $1
                   AND ($3::text IS NULL OR id > $3)
                 ORDER BY id LIMIT $2
                """,
                before,
                limit,
                self._abandoned_ray_cursor,
            )
            self._abandoned_ray_cursor = candidates[-1]["id"] if len(candidates) == limit else None
            for job in candidates:
                failed += bool(
                    await self._sweep_repair(
                        connection, lambda job=job: self._fail_ray_job(connection, job, error, before)
                    )
                )
        return failed

    async def _fail_ray_job(
        self, connection: asyncpg.Connection, job: asyncpg.Record, error: str, before: datetime
    ) -> bool:
        if not await self._try_lock_queue_file(connection, job["partition"], job["file_id"]):
            return False
        # Under the fence's lock: the worker's own renewal waits for it, the
        # pool's (``renew_all``) skips the fence and renews it next time.
        if await self._holds_live_fence(connection, job["partition"], job["file_id"], job["id"]):
            return False
        row = await connection.fetchval(
            f"""
            UPDATE jobs
               SET status = 'FAILED', error = $2, error_reason = $2, error_code = $5::text,
                   payload = {_RAY_CALLBACK_DUE},
                   completed_at = now(), updated_at = now()
             WHERE id = $1 AND lane IS NULL AND status <> ALL($3::text[]) AND updated_at < $4
               AND id IN (SELECT id FROM jobs WHERE id = $1 FOR UPDATE SKIP LOCKED)
            RETURNING 1
            """,
            job["id"],
            error[:_MAX_ERROR_CHARS],
            _TERMINAL_STATUSES,
            before,
            DEPENDENCY_UNAVAILABLE,
        )
        if row is None:
            return False
        await self._release_holds(connection, job["id"], job["partition"], job["file_id"], skip_locked=True)
        # A Ray task's content claim is the task's own (``task:``), which a queue
        # release doesn't know: left, it refuses the same content for its whole
        # lease (a day) as a duplicate of a file that never indexed.
        await connection.execute(
            "DELETE FROM file_content_claims WHERE partition_name = $1 AND claim_token = $2",
            job["partition"],
            f"{INDEXING_CONTENT_CLAIM_TOKEN_PREFIX}{job['id']}",
        )
        return True

    @staticmethod
    async def _holds_live_fence(
        connection: asyncpg.Connection, partition: str, file_id: str | None, job_id: str
    ) -> bool:
        """Whether a Ray task still runs: its worker renews its file's fence.

        A Ray row only moves with its status, so a long parse looks as old as
        a dead task. Only the lease tells them apart: a dead task's lapses
        within ``FILE_FENCE_TTL_SECONDS``, and a later round fails it.
        """
        if file_id is None:
            return False
        return bool(
            await connection.fetchval(
                """
                SELECT 1 FROM file_fences
                 WHERE partition_name = $1 AND file_id = $2 AND holder_kind = 'index' AND holder_id = $3
                   AND expires_at > now()
                """,
                partition,
                file_id,
                job_id,
            )
        )

    async def count_unserved_queue_jobs(self) -> int:
        # An expired lease goes back to QUEUED at the sweeper's next round, up
        # to 15 s later: a count in between must not say nothing is left.
        return await self.pool.fetchval(
            """
            SELECT COUNT(*)::int FROM jobs
             WHERE lane IS NOT NULL
               AND (status = 'QUEUED' OR (status = 'SERIALIZING' AND lease_expires_at < clock_timestamp()))
            """
        )

    async def fail_unserved_queue_jobs(
        self, *, error: str, limit: int = 100, after: str | None = None
    ) -> UnservedFailResult:
        if limit <= 0:
            raise ValueError("limit must be positive.")
        failed: list[str] = []
        async with self.pool.acquire() as connection, connection.transaction():
            if not await connection.fetchval("SELECT pg_try_advisory_xact_lock($1)", _SWEEPER_LOCK_KEY):
                return UnservedFailResult()
            candidates = await connection.fetch(
                """
                SELECT id, partition, file_id FROM jobs
                 WHERE lane IS NOT NULL AND status = 'QUEUED' AND ($2::text IS NULL OR id > $2)
                 ORDER BY id LIMIT $1
                """,
                limit,
                after,
            )
            for job in candidates:
                done = await self._sweep_repair(connection, lambda job=job: self._fail_unserved(connection, job, error))
                if done:
                    failed.append(job["id"])
        return UnservedFailResult(
            lock_acquired=True,
            failed=tuple(failed),
            examined=len(candidates),
            last_id=candidates[-1]["id"] if candidates else None,
        )

    async def _fail_unserved(self, connection: asyncpg.Connection, job: asyncpg.Record, error: str) -> bool:
        if not await self._try_lock_queue_file(connection, job["partition"], job["file_id"]):
            return False
        if not await connection.fetchval(
            "SELECT 1 FROM jobs WHERE id = $1 AND status = 'QUEUED' AND lane IS NOT NULL FOR UPDATE SKIP LOCKED",
            job["id"],
        ):
            return False
        # Under the row's lock: a replacement left without a fence locks nothing
        # above, so a last worker could claim it, commit and requeue it after an
        # earlier check.
        if await self._committed_by(connection, job["partition"], job["file_id"], job["id"]):
            # Its file is indexed: a requeued committed attempt only has its
            # last steps left, and I8 never ends it FAILED. It waits for a worker.
            return False
        return await self._cancel_queued(
            connection, job["id"], DEPENDENCY_UNAVAILABLE, skip_locked=True, fail_with=error
        )

    async def count_unsettled_jobs(self, *, created_before: datetime) -> int:
        return await self.pool.fetchval(
            "SELECT COUNT(*)::int FROM jobs WHERE status <> ALL($1::text[]) AND created_at < $2",
            _TERMINAL_STATUSES,
            created_before,
        )

    async def claim_superseded_uploads(self, *, limit: int, source_prefix: str) -> list[tuple[str, str, datetime]]:
        """Lease cleanup records without holding a transaction during object deletion.

        A record is skipped while its object is in use: an unfinished queue
        job reads the same key, a catalog row was indexed by a queue job that
        had that key (only a queue job's commit writes ``indexed_by_job``, and
        the lane filter keeps both lookups on ``ix_jobs_object_key``), a
        catalog row names the key as its ``object_key`` (on
        ``ix_files_object_key``), or a catalog row's ``source`` is the path
        an ``originals/`` or ``uploads/`` key names under ``source_prefix``
        (what a row's ``source`` puts before a key: on ``fs`` the resolved
        data directory with a trailing ``/``, since ``source`` holds the
        upload's absolute path; on S3 nothing, since it holds the key). A ``legacy/`` key isn't matched by path: the
        sweep never deletes one, only drops its record, and a record kept
        would refuse every later job of that key.
        """
        # READ COMMITTED: each statement below reads what was committed when
        # it started. The keys' locks come first, then the references are read
        # again: an enqueue of a key that held its lock when the first
        # statement began has committed by the second, which sees its job. One
        # statement can't do both, its snapshot predating its own lock.
        async with self.pool.acquire() as connection, connection.transaction(isolation="read_committed"):
            locked = await self._lock_due_uploads(connection, limit, source_prefix)
            if not locked:
                return []
            unreferenced = await connection.fetch(
                f"""
                SELECT candidate.job_id
                  FROM unnest($1::text[], $2::text[]) AS candidate(job_id, object_key)
                 WHERE {_UPLOAD_UNREFERENCED.format(key="candidate.object_key", prefix="$3")}
                """,
                [row["job_id"] for row in locked],
                [row["object_key"] for row in locked],
                source_prefix,
            )
            if not unreferenced:
                return []
            rows = await connection.fetch(
                """
                UPDATE queue_superseded_uploads
                   SET retry_at = clock_timestamp() + interval '2 minutes'
                 WHERE job_id = ANY($1::text[])
                RETURNING job_id, object_key, retry_at
                """,
                [row["job_id"] for row in unreferenced],
            )
        return [(row["job_id"], row["object_key"], row["retry_at"]) for row in rows]

    @staticmethod
    async def _lock_due_uploads(connection: asyncpg.Connection, limit: int, source_prefix: str) -> list[asyncpg.Record]:
        """The due records nothing references yet, with their keys' locks, skipping a busy key or record."""
        # The rows first, then their keys: a lock function in the WHERE of the
        # same query could run on every due record before the LIMIT applies,
        # and hold a key lock for each until commit, however long the backlog.
        # A record whose key is busy goes back a little, so the next pass
        # reaches the records behind it instead of the same busy ones.
        return await connection.fetch(
            f"""
            WITH picked AS MATERIALIZED (
                SELECT cleanup.job_id, cleanup.object_key, cleanup.retry_at
                  FROM queue_superseded_uploads cleanup
                 WHERE cleanup.retry_at <= clock_timestamp()
                   AND {_UPLOAD_UNREFERENCED.format(key="cleanup.object_key", prefix="$2")}
                 ORDER BY cleanup.retry_at, cleanup.job_id
                 LIMIT $1 FOR UPDATE OF cleanup SKIP LOCKED
            ),
            tried AS MATERIALIZED (
                -- Not while an enqueue of the key holds its lock: a later
                -- enqueue finds the record and is refused. A delete's cancel
                -- records keys without their locks (cancel_queue_jobs_on).
                SELECT job_id, object_key, retry_at,
                       pg_try_advisory_xact_lock(hashtextextended('indexing-upload-key:' || object_key, 0)) AS locked
                  FROM picked
            ),
            deferred AS (
                UPDATE queue_superseded_uploads cleanup
                   SET retry_at = clock_timestamp() + make_interval(secs => $3)
                  FROM tried
                 WHERE cleanup.job_id = tried.job_id AND NOT tried.locked
            )
            SELECT job_id, object_key FROM tried WHERE locked ORDER BY retry_at, job_id
            """,
            limit,
            source_prefix,
            _BUSY_UPLOAD_KEY_DEFER_SECONDS,
        )

    async def complete_superseded_upload(self, *, job_id: str, lease: datetime) -> None:
        await self.pool.execute(
            "DELETE FROM queue_superseded_uploads WHERE job_id = $1 AND retry_at = $2",
            job_id,
            lease,
        )

    async def purge_terminal_jobs(self, *, older_than: datetime) -> int:
        return await self.pool.fetchval(
            """
            WITH purged AS (
                DELETE FROM jobs
                -- Matches ix_jobs_settled_at. A row whose terminal write
                -- raced a failure has no completed_at and ages out on created_at.
                -- A queue job whose chunk removal is still recorded stays (R12g).
                -- A queue job that still holds a slot, a fence or a content
                -- claim stays too: the sweeper releases them through its row.
                -- Not a Ray task's: no repair releases what it left (an
                -- expired fence stays until the file's next operation), so
                -- its history goes on age alone, as before.
                WHERE status = ANY($1::text[]) AND COALESCE(completed_at, created_at) < $2
                  AND NOT vector_removal_pending
                  AND (
                      lane IS NULL
                      OR (
                          NOT EXISTS (SELECT 1 FROM file_quota_reservations r WHERE r.id = jobs.id)
                          AND NOT EXISTS (
                              SELECT 1 FROM file_fences f WHERE f.holder_kind = 'index' AND f.holder_id = jobs.id
                          )
                          AND NOT EXISTS (SELECT 1 FROM file_content_claims c WHERE c.claim_token = $3 || jobs.id)
                      )
                  )
                RETURNING 1
            )
            SELECT COUNT(*)::int FROM purged
            """,
            _TERMINAL_STATUSES,
            older_than,
            QUEUE_CONTENT_CLAIM_TOKEN_PREFIX,
        )

    async def list_deleted_partitions(self, *, after: str | None = None, limit: int = 1000) -> list[str]:
        if not 1 <= limit <= 10_000:
            raise ValueError("The page size must be between 1 and 10000")
        rows = await self.pool.fetch(
            """
            -- One index probe per distinct name after $1 (ix_jobs_partition_file_id),
            -- not a read of every job row. The ORDER BY is what makes the pages
            -- keyset pages: the anti-join may be hashed, and return names in any order.
            WITH RECURSIVE names(name) AS (
                SELECT min(partition) FROM jobs WHERE $1::text IS NULL OR partition > $1
                UNION ALL
                SELECT (SELECT min(partition) FROM jobs WHERE partition > names.name)
                  FROM names
                 WHERE names.name IS NOT NULL
            )
            SELECT name FROM names
             WHERE name IS NOT NULL
               AND NOT EXISTS (SELECT 1 FROM partitions WHERE partitions.partition = names.name)
             ORDER BY name
             LIMIT $2
            """,
            after,
            limit,
        )
        return [row["name"] for row in rows]


def _summary_order(summary: StageProgressSummary) -> tuple[int, int, int]:
    return summary.attempt, summary.latest_sequence, summary.snapshot_revision


def _same_event(row: asyncpg.Record, event: StageProgressEvent) -> bool:
    return (
        row["event_id"] == event.event_id
        and row["task_id"] == event.task_id
        and row["attempt"] == event.attempt
        and row["sequence"] == event.sequence
        and row["invocation_id"] == event.invocation_id
        and row["stage_id"] == event.stage_id
        and row["stage_rank"] == event.stage_rank
        and row["status"] == event.status.value
        and row["occurred_at"] == event.occurred_at
        and row["duration_ms"] == event.duration_ms
        and row["failure_effect"] == (event.failure_effect.value if event.failure_effect else None)
    )


async def _insert_stage_event(connection: asyncpg.Connection, event: StageProgressEvent) -> bool:
    """Insert an event; return True only when the existing observation conflicts."""
    inserted = await connection.fetchrow(
        f"""
        INSERT INTO job_stage_events ({_STAGE_EVENT_COLUMNS})
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)
        ON CONFLICT DO NOTHING
        RETURNING event_id
        """,
        event.event_id,
        event.task_id,
        event.attempt,
        event.sequence,
        event.invocation_id,
        event.stage_id,
        event.stage_rank,
        event.status.value,
        event.occurred_at,
        event.duration_ms,
        event.failure_effect.value if event.failure_effect else None,
    )
    if inserted is not None:
        return False

    existing = await connection.fetch(
        f"""
        SELECT {_STAGE_EVENT_COLUMNS} FROM job_stage_events
        WHERE event_id = $1
           OR (task_id = $2 AND attempt = $3 AND sequence = $4)
           OR (
               task_id = $2 AND attempt = $3 AND invocation_id = $5
               AND ((status = 'started' AND $6 = 'started')
                    OR (status IN ('completed', 'failed', 'cancelled')
                        AND $6 IN ('completed', 'failed', 'cancelled')))
           )
        """,
        event.event_id,
        event.task_id,
        event.attempt,
        event.sequence,
        event.invocation_id,
        event.status.value,
    )
    return not any(_same_event(row, event) for row in existing)


async def _persisted_through_sequence(connection: asyncpg.Connection, task_id: str, attempt: int) -> int:
    rows = await connection.fetch(
        "SELECT sequence FROM job_stage_events WHERE task_id = $1 AND attempt = $2 ORDER BY sequence",
        task_id,
        attempt,
    )
    expected = 1
    for row in rows:
        sequence = row["sequence"]
        if sequence < expected:
            continue
        if sequence != expected:
            break
        expected += 1
    return expected - 1


async def _upsert_stage_conflict_marker(
    connection: asyncpg.Connection,
    task_id: str,
    attempt: int,
    *,
    persisted_through_sequence: int,
) -> None:
    """Retain a conflict until a summary for this attempt is available."""
    await connection.execute(
        """
        INSERT INTO job_stage_state (
            task_id, attempt, latest_sequence, snapshot_revision, tracking_version, phase,
            persisted_through_sequence, known_conflict, has_summary
        )
        VALUES ($1, $2, 0, 0, 1, 'preparing', $3, true, false)
        ON CONFLICT (task_id) DO UPDATE SET
            attempt = EXCLUDED.attempt,
            latest_sequence = EXCLUDED.latest_sequence,
            snapshot_revision = EXCLUDED.snapshot_revision,
            tracking_version = EXCLUDED.tracking_version,
            phase = EXCLUDED.phase,
            current_stage_id = NULL,
            current_stage_rank = NULL,
            current_substage_id = NULL,
            current_substage_label = NULL,
            current_substage_progress = NULL,
            current_substage_total = NULL,
            position_score = 0,
            stage_started_at = NULL,
            current_invocation_id = NULL,
            interrupted_invocation_id = NULL,
            persisted_through_sequence = EXCLUDED.persisted_through_sequence,
            expected_final_sequence = NULL,
            known_loss = false,
            known_conflict = true,
            has_open_invocation = false,
            history_truncated = false,
            has_summary = false,
            updated_at = now()
        WHERE EXCLUDED.attempt > job_stage_state.attempt
        """,
        task_id,
        attempt,
        persisted_through_sequence,
    )


async def _has_conflicting_invocation_pair(connection: asyncpg.Connection, task_id: str, attempt: int) -> bool:
    rows = await connection.fetch(
        """
        SELECT invocation_id, stage_id, sequence, status
        FROM job_stage_events
        WHERE task_id = $1 AND attempt = $2
        ORDER BY invocation_id, sequence
        """,
        task_id,
        attempt,
    )
    invocations: dict[object, dict[str, asyncpg.Record]] = {}
    for row in rows:
        pair = invocations.setdefault(row["invocation_id"], {})
        pair[row["status"]] = row
    for pair in invocations.values():
        started = pair.get(StageEventStatus.STARTED.value)
        ended = next(
            (
                pair.get(status.value)
                for status in (StageEventStatus.COMPLETED, StageEventStatus.FAILED, StageEventStatus.CANCELLED)
                if status.value in pair
            ),
            None,
        )
        if started is not None and ended is not None:
            if started["stage_id"] != ended["stage_id"] or ended["sequence"] <= started["sequence"]:
                return True
    return False


async def _upsert_stage_summary(
    connection: asyncpg.Connection,
    summary: StageProgressSummary,
    *,
    persisted_through_sequence: int,
) -> None:
    await connection.execute(
        """
        INSERT INTO job_stage_state (
            task_id, attempt, latest_sequence, snapshot_revision, tracking_version, phase,
            current_stage_id, current_stage_rank, position_score, stage_started_at,
            current_invocation_id, interrupted_invocation_id, persisted_through_sequence, expected_final_sequence,
            known_loss, known_conflict, has_open_invocation, history_truncated,
            current_substage_id, current_substage_label, current_substage_progress, current_substage_total,
            has_summary, updated_at
        )
        VALUES (
            $1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11,
            CASE
                WHEN $16 AND $11::uuid IS NOT NULL
                    AND EXISTS (
                        SELECT 1 FROM jobs
                        WHERE jobs.id = $1::varchar
                          AND jobs.status IN ('FAILED', 'CANCELLED')
                          AND jobs.stage_interruption_confirmed_attempt = $2
                    )
                    AND NOT EXISTS (
                        SELECT 1 FROM job_stage_events AS event
                        WHERE event.task_id = $1::varchar
                          AND event.attempt = $2
                          AND event.invocation_id = $11
                          AND event.status IN ('completed', 'failed', 'cancelled')
                    )
                    THEN $11::uuid
                ELSE $12::uuid
            END,
            $13, $14, $15, false, $16, $17, $18, $19, $20, $21, true, now()
        )
        ON CONFLICT (task_id) DO UPDATE SET
            attempt = EXCLUDED.attempt,
            latest_sequence = EXCLUDED.latest_sequence,
            snapshot_revision = EXCLUDED.snapshot_revision,
            tracking_version = EXCLUDED.tracking_version,
            phase = EXCLUDED.phase,
            current_stage_id = EXCLUDED.current_stage_id,
            current_stage_rank = EXCLUDED.current_stage_rank,
            position_score = EXCLUDED.position_score,
            stage_started_at = EXCLUDED.stage_started_at,
            current_invocation_id = EXCLUDED.current_invocation_id,
            interrupted_invocation_id = CASE
                WHEN EXCLUDED.has_open_invocation
                    AND EXCLUDED.current_invocation_id IS NOT NULL
                    AND EXISTS (
                        SELECT 1 FROM jobs
                        WHERE jobs.id = EXCLUDED.task_id
                          AND jobs.status IN ('FAILED', 'CANCELLED')
                          AND jobs.stage_interruption_confirmed_attempt = EXCLUDED.attempt
                    )
                    AND NOT EXISTS (
                        SELECT 1 FROM job_stage_events AS event
                        WHERE event.task_id = EXCLUDED.task_id
                          AND event.attempt = EXCLUDED.attempt
                          AND event.invocation_id = EXCLUDED.current_invocation_id
                          AND event.status IN ('completed', 'failed', 'cancelled')
                    )
                    THEN EXCLUDED.current_invocation_id
                WHEN EXCLUDED.attempt = job_stage_state.attempt
                    AND EXCLUDED.has_open_invocation
                    AND EXCLUDED.current_invocation_id = job_stage_state.interrupted_invocation_id
                    AND NOT EXISTS (
                        SELECT 1 FROM job_stage_events AS event
                        WHERE event.task_id = EXCLUDED.task_id
                          AND event.attempt = EXCLUDED.attempt
                          AND event.invocation_id = EXCLUDED.current_invocation_id
                          AND event.status IN ('completed', 'failed', 'cancelled')
                    )
                    THEN job_stage_state.interrupted_invocation_id
                ELSE EXCLUDED.interrupted_invocation_id
            END,
            persisted_through_sequence = CASE
                WHEN EXCLUDED.attempt > job_stage_state.attempt THEN EXCLUDED.persisted_through_sequence
                ELSE GREATEST(job_stage_state.persisted_through_sequence, EXCLUDED.persisted_through_sequence)
            END,
            expected_final_sequence = CASE
                WHEN EXCLUDED.attempt > job_stage_state.attempt THEN EXCLUDED.expected_final_sequence
                WHEN job_stage_state.expected_final_sequence IS NOT NULL
                    AND job_stage_state.expected_final_sequence < EXCLUDED.latest_sequence
                    THEN EXCLUDED.expected_final_sequence
                ELSE COALESCE(job_stage_state.expected_final_sequence, EXCLUDED.expected_final_sequence)
            END,
            known_loss = CASE
                WHEN EXCLUDED.attempt > job_stage_state.attempt THEN EXCLUDED.known_loss
                ELSE job_stage_state.known_loss OR EXCLUDED.known_loss
            END,
            known_conflict = CASE
                WHEN EXCLUDED.attempt > job_stage_state.attempt THEN false
                ELSE job_stage_state.known_conflict
            END,
            has_open_invocation = EXCLUDED.has_open_invocation,
            current_substage_id = EXCLUDED.current_substage_id,
            current_substage_label = EXCLUDED.current_substage_label,
            current_substage_progress = EXCLUDED.current_substage_progress,
            current_substage_total = EXCLUDED.current_substage_total,
            has_summary = true,
            history_truncated = CASE
                WHEN EXCLUDED.attempt > job_stage_state.attempt THEN EXCLUDED.history_truncated
                ELSE job_stage_state.history_truncated OR EXCLUDED.history_truncated
            END,
            updated_at = now()
        WHERE EXCLUDED.attempt > job_stage_state.attempt
           OR (EXCLUDED.attempt = job_stage_state.attempt AND (
                NOT job_stage_state.has_summary
                OR EXCLUDED.latest_sequence > job_stage_state.latest_sequence
                OR (EXCLUDED.latest_sequence = job_stage_state.latest_sequence
                    AND EXCLUDED.snapshot_revision > job_stage_state.snapshot_revision)
           ))
        """,
        summary.task_id,
        summary.attempt,
        summary.latest_sequence,
        summary.snapshot_revision,
        summary.tracking_version,
        summary.phase.value,
        summary.current_stage_id,
        summary.current_stage_rank,
        summary.position_score,
        summary.stage_started_at,
        summary.current_invocation_id,
        summary.interrupted_invocation_id,
        persisted_through_sequence,
        summary.expected_final_sequence,
        summary.known_loss,
        summary.has_open_invocation,
        summary.history_truncated,
        summary.current_substage_id,
        summary.current_substage_label,
        summary.current_substage_progress,
        summary.current_substage_total,
    )
    if summary.known_loss:
        # A loss-only marker must survive even when its snapshot is no newer
        # than the durable row. Keep this update separate so stale marker
        # fields cannot overwrite a newer projection.
        await connection.execute(
            """
            UPDATE job_stage_state
            SET known_loss = true, updated_at = now()
            WHERE task_id = $1 AND attempt = $2 AND NOT known_loss
            """,
            summary.task_id,
            summary.attempt,
        )


__all__ = ["PgJobRepository"]
