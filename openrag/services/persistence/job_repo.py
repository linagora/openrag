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

import json
import os
import random
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any

import asyncpg
from core.models.catalog import (
    FILE_FENCE_TTL_SECONDS,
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
from core.ports.job_repo import JobListSnapshot, JobRepository, QueueCallbackDelivery, QueueSweepResult
from core.utils.exceptions import AuthError, ConflictError, OpenRAGError
from core.utils.logging import get_logger
from cryptography.fernet import InvalidToken
from services.persistence.file_fence_repo import PgFileFenceRepository
from services.persistence.queue_callback import queue_callback_cipher
from services.persistence.user_repo import PgUserRepository

logger = get_logger()

_COLUMNS = (
    "id, partition, file_id, filename, user_id, status, error, error_reason, degraded_stages, stage_tracking_version, "
    "created_at, updated_at, started_at, completed_at, lane, object_key, attempt, failures, first_failed_at, "
    "run_alone, error_code, claimed_at, retries_used, max_attempts, "
    "lease_owner, lease_expires_at, heartbeat_at, cancel_requested, available_at, priority, superseded_by"
)
_QUALIFIED_COLUMNS = ", ".join(f"jobs.{column}" for column in _COLUMNS.split(", "))
_TERMINAL_STATUSES = sorted(state.value for state in TERMINAL_TASK_STATES)
_MAX_ERROR_CHARS = 8_000
_MAX_STAGE_BATCH_EVENTS = 32
_MAX_STAGE_HISTORY_PAGE = 200
_CLAIM_CANDIDATE_WINDOW = 4
_CLAIM_REFILL_CANDIDATE_WINDOW = 16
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


def _retry_backoff(failures: int) -> float:
    return min(30.0 * 2 ** min(failures - 1, 5), 600.0) * random.uniform(0.8, 1.2)


class PgJobRepository(JobRepository):
    """Store one row per indexing task, keyed by task id."""

    def __init__(
        self,
        pool_getter: Callable[[], asyncpg.Pool],
        *,
        max_unfinished_per_user: int | None = None,
    ) -> None:
        self._pool_getter = pool_getter
        self._max_unfinished_per_user = max_unfinished_per_user
        self._user_repo = PgUserRepository(pool_getter)
        self._file_fence_repo = PgFileFenceRepository(pool_getter)
        self._expired_sweep_cursor: tuple[datetime, str] | None = None
        self._terminal_sweep_cursor: tuple[datetime, str] | None = None

    @property
    def pool(self) -> asyncpg.Pool:
        return self._pool_getter()

    @asynccontextmanager
    async def task_list_snapshot(self) -> AsyncIterator[JobListSnapshot]:
        """Keep task-list metadata and page reads on one repeatable-read snapshot."""
        async with self.pool.acquire() as connection:
            async with connection.transaction(isolation="repeatable_read"):
                yield _PgJobListSnapshot(self, connection)

    @staticmethod
    def _row_to_job(row: asyncpg.Record) -> IndexationJob:
        return IndexationJob(**dict(row))

    async def enqueue(
        self,
        job: IndexationJob,
        *,
        default_quota: int,
        max_unfinished_per_user: int | None = None,
        replace: bool = False,
        callback_url: str | None = None,
        callback_token: str | None = None,
        callback_metadata: Mapping[str, Any] | None = None,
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
        reserved_keys = {
            "callback_token",
            "callback_token_encrypted",
            "queue_callback_url",
            "queue_callback_metadata",
            "replace",
        }
        if reserved_keys.intersection(payload):
            raise ValueError("Pass callback details and the replace flag as enqueue arguments.")
        if callback_metadata is not None and callback_url is None:
            raise ValueError("Queue callback metadata requires a callback URL.")
        # Compare the same JSON representation that asyncpg reads back.
        payload = json.loads(json.dumps({**payload, "replace": replace}, allow_nan=False))
        if callback_url is not None:
            payload["queue_callback_url"] = callback_url
            payload["queue_callback_metadata"] = json.loads(json.dumps(dict(callback_metadata or {}), allow_nan=False))
        cipher = queue_callback_cipher() if callback_token is not None else None

        async with self.pool.acquire() as conn, conn.transaction(isolation="read_committed"):
            # Serialize retries for this job ID, including unlimited users for
            # whom quota admission doesn't take a users-row lock.
            await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", f"indexing-enqueue:{job.id}")
            row = await conn.fetchrow(
                f"""
                SELECT {_COLUMNS}, payload, payload - 'callback_token_encrypted' = $2::jsonb AS same_payload
                FROM jobs WHERE id = $1
                """,
                job.id,
                payload,
            )
            if row is not None:
                existing = self._row_to_job(row)
                encrypted = (existing.payload or {}).get("callback_token_encrypted")
                same_token = encrypted is None and callback_token is None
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

            await conn.execute("SELECT 1 FROM partitions WHERE partition = $1 FOR KEY SHARE", job.partition)

            if max_unfinished_per_user is not None:
                # Hold the lock until commit so the next submission counts
                # this job, including when quota admission takes no row lock.
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtext('openrag.indexing.enqueue.user'), $1::integer)",
                    job.user_id,
                )
                count = await conn.fetchval(
                    "SELECT count(*) FROM jobs WHERE user_id = $1 AND lane IS NOT NULL AND status IN ('QUEUED', 'SERIALIZING')",
                    job.user_id,
                )
                if count >= max_unfinished_per_user:
                    raise OpenRAGError(
                        "The user has reached their unfinished indexing job limit.",
                        code="INDEXING_QUEUE_LIMIT_REACHED",
                        status_code=429,
                        retry_after=60,
                    )

            partition_locked = await conn.fetchval(
                "SELECT 1 FROM partitions WHERE partition = $1 FOR KEY SHARE",
                job.partition,
            )
            if partition_locked is None:
                raise OpenRAGError(
                    "The requested partition does not exist.",
                    code="PARTITION_NOT_FOUND",
                    status_code=404,
                )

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

            if replace:
                await self._user_repo.lock_replacement_quota_users(conn, job.partition, job.file_id, job.user_id)

            if replace:
                await self._user_repo.lock_replacement_quota_users(conn, job.partition, job.file_id, job.user_id)

            if not replace:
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
                                  max_attempts, priority)
                VALUES ($1, $2, $3, $4, $5, 'QUEUED', $6, $7, $8, $9, $10)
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
            )
            if replace:
                file_exists = await conn.fetchval(
                    "SELECT EXISTS (SELECT 1 FROM files WHERE partition_name = $1 AND file_id = $2)",
                    job.partition,
                    job.file_id,
                )
                superseded = await conn.fetch(
                    """
                    UPDATE jobs
                       SET status = 'CANCELLED', error_reason = 'superseded', error_code = 'superseded',
                           run_alone = false, payload = payload - 'callback_token_encrypted', superseded_by = $3,
                           completed_at = clock_timestamp(), updated_at = clock_timestamp()
                     WHERE partition = $1 AND file_id = $2 AND lane IS NOT NULL
                       AND status = 'QUEUED' AND id <> $3
                       AND NOT EXISTS (
                           SELECT 1 FROM files f
                            WHERE f.partition_name = $1 AND f.file_id = $2 AND f.indexed_by_job = jobs.id
                       )
                    RETURNING id
                    """,
                    job.partition,
                    job.file_id,
                    job.id,
                )
                superseded_ids = [old_job["id"] for old_job in superseded]
                file_exists = await conn.fetchval(
                    "SELECT EXISTS (SELECT 1 FROM files WHERE partition_name = $1 AND file_id = $2)",
                    job.partition,
                    job.file_id,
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
            return self._row_to_job(row).model_copy(update={"payload": None})

    async def claim_jobs(
        self, *, lanes: Sequence[str], limit: int, owner: str, lease_seconds: int
    ) -> list[IndexationJob]:
        if lease_seconds <= 0:
            raise ValueError("Queue claim lease_seconds must be positive.")
        if limit <= 0 or not lanes:
            return []
        async with self.pool.acquire() as connection, connection.transaction():
            await connection.execute("SET LOCAL jit = off")
            claimed: list[IndexationJob] = []
            selected_counts: dict[tuple[str, str], int] = {}
            selected_ids: set[str] = set()
            partition_lock_results: dict[str, bool] = {}
            candidate_window = max(limit, _CLAIM_CANDIDATE_WINDOW)
            refill_candidate_window = max(candidate_window, _CLAIM_REFILL_CANDIDATE_WINDOW)
            candidate_sql = """
                    WITH requested_lanes AS MATERIALIZED (
                        SELECT DISTINCT lane FROM unnest($1::text[]) AS requested(lane)
                         WHERE (NOT $4 OR lane = $5)
                           AND NOT EXISTS (
                               SELECT 1 FROM jobs solo
                                WHERE solo.status = 'QUEUED' AND solo.lane = requested.lane
                                  AND solo.available_at <= now() AND solo.run_alone
                                  AND NOT solo.cancel_requested
                                  AND EXISTS (
                                      SELECT 1 FROM jobs active
                                       WHERE active.lease_owner = $10
                                         AND active.status = 'SERIALIZING'
                                  )
                           )
                    ),
                    queued_partitions AS MATERIALIZED (
                        SELECT DISTINCT j.lane, j.partition
                          FROM jobs j
                          JOIN requested_lanes requested ON requested.lane = j.lane
                         WHERE j.status = 'QUEUED'
                           AND j.available_at <= now()
                           AND NOT j.cancel_requested
                           AND (NOT j.run_alone OR NOT EXISTS (
                               SELECT 1 FROM jobs active
                                WHERE active.lease_owner = $10
                                  AND active.status = 'SERIALIZING'
                           ))
                           AND (NOT $4 OR (j.lane = $5 AND j.partition = $6))
                    ),
                    running AS (
                        SELECT j.lane, j.partition, count(*) AS count
                          FROM jobs j
                         WHERE j.lane = ANY($1::text[]) AND j.lease_expires_at > clock_timestamp()
                           AND j.status = 'SERIALIZING'
                           AND NOT (j.id = ANY($3::text[]))
                         GROUP BY j.lane, j.partition
                    ),
                    turns AS (
                        SELECT j.lane, j.partition,
                               COALESCE(MAX(j.claimed_at), MIN(j.created_at)) AS turn
                          FROM jobs j
                         WHERE j.lane = ANY($1::text[])
                           AND (j.claimed_at IS NOT NULL OR j.status = 'QUEUED')
                         GROUP BY j.lane, j.partition
                    ),
                    partition_candidates AS (
                        SELECT queued_partitions.lane, candidate.id, candidate.partition, candidate.file_id,
                               candidate.user_id, candidate.priority, candidate.created_at,
                               COALESCE(running.count, 0) AS running,
                               turns.turn
                          FROM queued_partitions
                          LEFT JOIN running
                            ON running.lane = queued_partitions.lane
                           AND running.partition = queued_partitions.partition
                          LEFT JOIN turns
                            ON turns.lane = queued_partitions.lane
                           AND turns.partition = queued_partitions.partition
                         CROSS JOIN LATERAL (
                               SELECT j.id, j.partition, j.file_id, j.user_id, j.priority, j.created_at
                                 FROM jobs j
                                WHERE j.status = 'QUEUED' AND j.lane = queued_partitions.lane
                                  AND j.partition = queued_partitions.partition AND j.available_at <= now()
                                  AND NOT j.cancel_requested
                                  AND (NOT j.run_alone OR NOT EXISTS (
                                      SELECT 1 FROM jobs active
                                       WHERE active.lease_owner = $10
                                         AND active.status = 'SERIALIZING'
                                  ))
                                  AND EXISTS (
                                      SELECT 1 FROM partitions p
                                       WHERE p.partition = j.partition AND p.created_at <= j.created_at
                                  )
                                  AND ($7::integer IS NULL OR j.priority < $7 OR (
                                      j.priority = $7 AND (j.created_at, j.id) > ($8::timestamptz, $9::text)
                                  ))
                                ORDER BY j.priority DESC, j.created_at, j.id
                                LIMIT $2
                           ) candidate
                    )
                    SELECT lane, id, partition, file_id, user_id, priority, created_at, running, turn,
                           row_number() OVER (PARTITION BY lane, partition ORDER BY priority DESC, created_at, id) AS rank
                      FROM partition_candidates
                    ORDER BY lane, priority DESC, running, rank, turn, created_at, id
            """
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
                            WHERE p.partition = j.partition AND p.created_at <= j.created_at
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
                       SET attempt = j.attempt + 1, claimed_at = grant_time.granted_at,
                           run_alone = j.run_alone OR ($8 AND NOT EXISTS (
                               SELECT 1 FROM jobs running
                                WHERE running.lease_owner = $6 AND running.status = 'SERIALIZING'
                           )),
                           status = 'SERIALIZING', lease_owner = $6,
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

            async def fetch_candidates(
                group: tuple[str, str] | None = None,
                cursor: asyncpg.Record | None = None,
                window_size: int = candidate_window,
            ) -> list[asyncpg.Record]:
                is_refill = group is not None
                return await connection.fetch(
                    candidate_sql,
                    list(lanes),
                    window_size,
                    list(selected_ids),
                    is_refill,
                    group[0] if is_refill else None,
                    group[1] if is_refill else None,
                    cursor["priority"] if cursor is not None else None,
                    cursor["created_at"] if cursor is not None else None,
                    cursor["id"] if cursor is not None else None,
                    owner,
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
                    limit == 1,
                )
                result = await connection.fetchrow(claim_sql, *args)
                if (
                    result["id"] is None
                    and result["fence_expired"]
                    and result["fence_holder_id"] not in {None, candidate["id"]}
                ):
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
            first_window = await fetch_candidates()
            for candidate in first_window:
                group = (candidate["lane"], candidate["partition"])
                candidates_by_group.setdefault(group, []).append(candidate)
                running_counts[group] = candidate["running"]
                turns[group] = candidate["turn"]
            has_more_by_group = {
                group: len(candidates) == candidate_window for group, candidates in candidates_by_group.items()
            }

            def sort_group(candidates: list[asyncpg.Record]) -> None:
                candidates.sort(key=lambda item: (-item["priority"], item["created_at"], item["id"]))

            for candidates in candidates_by_group.values():
                sort_group(candidates)

            while len(claimed) < limit:
                group_heads = [
                    (group, candidates[0]) for group, candidates in candidates_by_group.items() if candidates
                ]
                if not group_heads:
                    break
                group, candidate = min(
                    group_heads,
                    key=lambda item: (
                        -item[1]["priority"],
                        running_counts.get(item[0], 0) + selected_counts.get(item[0], 0),
                        selected_counts.get(item[0], 0) > 0,
                        turns[item[0]],
                        item[1]["created_at"],
                        item[1]["id"],
                    ),
                )
                candidates_by_group[group].pop(0)

                # Partition deletion locks the partition before cascading to file
                # fences. Take the same first lock without waiting before touching
                # a fence, so a deletion race skips this candidate cleanly.
                partition = candidate["partition"]
                if partition not in partition_lock_results:
                    partition_lock_results[partition] = (
                        await connection.fetchval(
                            "SELECT partition FROM partitions WHERE partition = $1 FOR KEY SHARE SKIP LOCKED",
                            partition,
                        )
                        is not None
                    )
                if partition_lock_results[partition]:
                    # The statement locks the fence before the job, then grants
                    # both leases atomically. Cache the partition lock above
                    # because it is held until this transaction ends.
                    job = await claim_candidate(candidate)
                    if job is not None:
                        claimed.append(job)
                        selected_counts[group] = selected_counts.get(group, 0) + 1
                        selected_ids.add(job.id)
                        if job.run_alone:
                            break

                if not candidates_by_group[group] and has_more_by_group[group]:
                    next_window = await fetch_candidates(group, candidate, refill_candidate_window)
                    candidates_by_group[group] = list(next_window)
                    sort_group(candidates_by_group[group])
                    has_more_by_group[group] = len(next_window) == refill_candidate_window
                    running_rows = await connection.fetch(
                        """
                        SELECT j.lane, j.partition, count(*) AS count
                          FROM jobs j
                         WHERE j.lane = ANY($1::text[]) AND j.lease_expires_at > clock_timestamp()
                           AND j.status = 'SERIALIZING'
                           AND NOT (j.id = ANY($2::text[]))
                         GROUP BY j.lane, j.partition
                        """,
                        list(lanes),
                        list(selected_ids),
                    )
                    running_counts = {(row["lane"], row["partition"]): row["count"] for row in running_rows}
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
            return [renewed_by_id[job.id] for job in claimed]

    async def heartbeat_jobs(
        self, *, claims: Sequence[tuple[str, int]], owner: str, lease_seconds: int
    ) -> dict[str, bool]:
        if not claims:
            return {}
        task_ids, attempts = (list(column) for column in zip(*claims, strict=True))
        rows = await self.pool.fetch(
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

    async def _lock_queue_file(self, connection: asyncpg.Connection, job_id: str) -> asyncpg.Record | None:
        # Keep the partition and file fence locked before updating the job,
        # in the same order as recovery and partition deletion.
        identity = await connection.fetchrow(
            "SELECT partition, file_id FROM jobs WHERE id = $1 AND lane IS NOT NULL", job_id
        )
        if identity is None:
            return None
        partition_locked = await connection.fetchval(
            "SELECT 1 FROM partitions WHERE partition = $1 FOR KEY SHARE", identity["partition"]
        )
        if not partition_locked:
            return None
        fence = await connection.fetchrow(
            """
            SELECT holder_id FROM file_fences
             WHERE partition_name = $1 AND file_id = $2
             FOR UPDATE
            """,
            identity["partition"],
            identity["file_id"],
        )
        if fence is None or fence["holder_id"] != job_id:
            return None
        return identity

    async def settle_job(
        self,
        *,
        job_id: str,
        attempt: int,
        owner: str,
        status: str,
        error: str | None = None,
        error_code: str | None = None,
    ) -> bool:
        if status not in {"COMPLETED", "FAILED", "CANCELLED"}:
            raise ValueError("Queue settlement requires a terminal status.")
        async with self.pool.acquire() as connection, connection.transaction():
            identity = await self._lock_queue_file(connection, job_id)
            if identity is None:
                return False
            row = await connection.fetchrow(
                """
                UPDATE jobs
                   SET status = $4::text, error = $5, run_alone = false,
                       error_code = CASE WHEN $4::text = 'FAILED' THEN COALESCE($6, 'unexpected')
                                         WHEN $4::text = 'CANCELLED' THEN 'cancelled' END,
                       failures = failures + ($4::text = 'FAILED')::int,
                       queue_callback_state = CASE WHEN $4::text = 'FAILED' AND payload->>'queue_callback_url' IS NOT NULL
                                                   THEN 'PENDING' ELSE queue_callback_state END,
                       queue_callback_available_at = CASE WHEN $4::text = 'FAILED' AND payload->>'queue_callback_url' IS NOT NULL
                                                          THEN clock_timestamp() ELSE queue_callback_available_at END,
                       error_reason = CASE WHEN $4::text = 'FAILED' THEN error_reason END,
                       payload = CASE WHEN $4::text = 'CANCELLED' THEN payload - 'callback_token_encrypted' ELSE payload END,
                       completed_at = clock_timestamp(), lease_owner = NULL, lease_expires_at = NULL,
                       updated_at = clock_timestamp()
                 WHERE id = $1 AND lane IS NOT NULL AND attempt = $2 AND lease_owner = $3
                   AND lease_expires_at > clock_timestamp() AND status = 'SERIALIZING'
                   AND CASE WHEN EXISTS (
                       SELECT 1 FROM files f
                        WHERE f.partition_name = jobs.partition AND f.file_id = jobs.file_id
                          AND f.indexed_by_job = jobs.id
                   ) THEN $4::text = 'COMPLETED'
                   ELSE $4::text = 'CANCELLED' OR cancel_requested = false END
                   AND ($4::text <> 'COMPLETED' OR NOT EXISTS (
                       SELECT 1 FROM queue_vector_cleanups c WHERE c.job_id = jobs.id
                   ))
                RETURNING id
                """,
                job_id,
                attempt,
                owner,
                status,
                error[:_MAX_ERROR_CHARS] if error else None,
                error_code,
            )
            if row is None:
                return False
            await self._user_repo.release_file_slot(job_id, _connection=connection)
            await connection.execute(
                "DELETE FROM file_fences WHERE partition_name = $1 AND file_id = $2 AND holder_id = $3",
                identity["partition"],
                identity["file_id"],
                job_id,
            )
            return True

    async def retry_job(
        self,
        *,
        job_id: str,
        attempt: int,
        owner: str,
        error: str,
        error_code: str,
        kind: str,
        dependency_budget_seconds: int = 24 * 60 * 60,
    ) -> str:
        """Apply T6 for a live queue attempt."""
        if kind not in {"dependency", "retryable", "contended"}:
            raise ValueError(f"Unsupported retry kind: {kind}")
        if dependency_budget_seconds == 24 * 60 * 60:
            dependency_budget_seconds = int(os.getenv("INDEXING_DEPENDENCY_RETRY_BUDGET", str(24 * 60 * 60)))
        async with self.pool.acquire() as connection, connection.transaction():
            if await self._lock_queue_file(connection, job_id) is None:
                return "stale"
            row = await connection.fetchrow(
                """
                SELECT partition, file_id, failures, first_failed_at, max_attempts, cancel_requested, run_alone
                  FROM jobs
                 WHERE id = $1 AND lane IS NOT NULL AND attempt = $2 AND lease_owner = $3
                   AND status = 'SERIALIZING' AND lease_expires_at > clock_timestamp()
                 FOR UPDATE
                """,
                job_id,
                attempt,
                owner,
            )
            if row is None:
                return "stale"
            now = await connection.fetchval("SELECT clock_timestamp()")
            first_failed_at = row["first_failed_at"] or now
            elapsed = max(0.0, (now - first_failed_at).total_seconds())
            solo_timeout = kind == "contended" and row["run_alone"]
            charged = (kind == "retryable" or solo_timeout) and not row["cancel_requested"]
            dependency_exhausted = kind == "dependency" and elapsed >= dependency_budget_seconds
            next_failures = row["failures"] + int(charged)
            exhausted = dependency_exhausted or solo_timeout or (charged and next_failures >= row["max_attempts"])
            status = "CANCELLED" if row["cancel_requested"] else "FAILED" if exhausted else "QUEUED"
            delay = (
                0.0
                if kind == "contended"
                else min(600.0, max(30.0, elapsed)) * random.uniform(0.8, 1.2)
                if kind == "dependency"
                else _retry_backoff(next_failures)
            )
            updated = await connection.fetchrow(
                """
                UPDATE jobs
                   SET status = $4::text,
                       failures = failures + $5,
                       retries_used = retries_used + $5,
                       first_failed_at = CASE WHEN $6 AND $4::text <> 'CANCELLED' THEN COALESCE(first_failed_at, $7) ELSE first_failed_at END,
                       run_alone = CASE WHEN $4::text = 'QUEUED' THEN run_alone OR $8 = 'contended' ELSE false END,
                       error = $9, error_reason = $9,
                       error_code = CASE WHEN $4::text = 'CANCELLED' THEN 'cancelled'
                                         WHEN $4::text = 'FAILED' AND $8 = 'retryable' THEN 'poison'
                                         ELSE $10 END,
                       payload = CASE WHEN $4::text = 'CANCELLED' THEN payload - 'callback_token_encrypted' ELSE payload END,
                       available_at = CASE WHEN $4::text = 'QUEUED' THEN $7 + make_interval(secs => $11) ELSE available_at END,
                       completed_at = CASE WHEN $4::text = 'QUEUED' THEN NULL ELSE $7 END,
                       lease_owner = NULL, lease_expires_at = NULL, heartbeat_at = NULL,
                       queue_callback_state = CASE WHEN $4::text = 'FAILED' AND payload->>'queue_callback_url' IS NOT NULL THEN 'PENDING' ELSE queue_callback_state END,
                       queue_callback_attempts = CASE WHEN $4::text = 'FAILED' AND payload->>'queue_callback_url' IS NOT NULL THEN 0 ELSE queue_callback_attempts END,
                       queue_callback_available_at = CASE WHEN $4::text = 'FAILED' AND payload->>'queue_callback_url' IS NOT NULL THEN $7 ELSE queue_callback_available_at END,
                       updated_at = $7
                 WHERE id = $1 AND attempt = $2 AND lease_owner = $3 AND status = 'SERIALIZING'
                RETURNING status
                """,
                job_id,
                attempt,
                owner,
                status,
                int(charged),
                kind == "dependency",
                first_failed_at,
                kind,
                error[:_MAX_ERROR_CHARS],
                error_code,
                delay,
            )
            if updated is None:
                return "stale"
            if status == "QUEUED":
                return "requeued"
            await self._user_repo.release_file_slot(job_id, _connection=connection)
            await connection.execute(
                "DELETE FROM file_fences WHERE partition_name = $1 AND file_id = $2 AND holder_id = $3",
                row["partition"],
                row["file_id"],
                job_id,
            )
            return "failed" if status == "FAILED" else "cancelled"

    async def sweep_queue_jobs(
        self, *, batch_size: int = 100, retention_seconds: int = 30 * 24 * 60 * 60
    ) -> QueueSweepResult:
        """Requeue expired attempts and clean resources left by terminal jobs."""
        if batch_size < 1 or retention_seconds < 0:
            raise ValueError("Queue sweep limits must be non-negative and batch size must be positive.")

        requeued = poisoned = cancelled = released_slots = 0
        terminal_ids: set[str] = set()
        scan_limit = batch_size * 4
        async with self.pool.acquire() as connection, connection.transaction():
            lock_acquired = await connection.fetchval(
                "SELECT pg_try_advisory_xact_lock(hashtext('openrag.indexing.queue.sweeper'))"
            )
            if not lock_acquired:
                return QueueSweepResult()

            expired = await connection.fetch(
                """
                SELECT id, partition, file_id, attempt, lease_owner, lease_expires_at AS sweep_at
                  FROM jobs
                 WHERE lane IS NOT NULL AND status = 'SERIALIZING'
                   AND lease_expires_at <= clock_timestamp()
                   AND ($2::timestamptz IS NULL OR (lease_expires_at, id) > ($2, $3::text))
                 ORDER BY lease_expires_at, id
                 LIMIT $1
                """,
                scan_limit,
                *(self._expired_sweep_cursor or (None, None)),
            )
            expired_cursor = None
            for candidate in expired:
                if requeued + poisoned + cancelled >= batch_size:
                    break
                expired_cursor = (candidate["sweep_at"], candidate["id"])
                lost_fence = False
                if candidate["file_id"] is not None:
                    locked = await connection.fetchval(
                        "SELECT 1 FROM partitions WHERE partition = $1 FOR UPDATE SKIP LOCKED", candidate["partition"]
                    )
                    if not locked:
                        partition_exists = await connection.fetchval(
                            "SELECT EXISTS (SELECT 1 FROM partitions WHERE partition = $1)", candidate["partition"]
                        )
                        if partition_exists:
                            continue
                        # A missing partition has already lost its fence and
                        # cannot resume indexing; only an existing locked row
                        # is transient contention.
                        lost_fence = True
                    fence = await connection.fetchrow(
                        """
                        SELECT holder_id FROM file_fences
                         WHERE partition_name = $1 AND file_id = $2
                         FOR UPDATE SKIP LOCKED
                        """,
                        candidate["partition"],
                        candidate["file_id"],
                    )
                    if fence is None:
                        fence_exists = await connection.fetchval(
                            "SELECT EXISTS (SELECT 1 FROM file_fences WHERE partition_name = $1 AND file_id = $2)",
                            candidate["partition"],
                            candidate["file_id"],
                        )
                        # A locked row is transient contention; a missing row or
                        # a fence transferred to another operation means this
                        # expired attempt can no longer safely resume.
                        if fence_exists:
                            continue
                        lost_fence = True
                    elif fence["holder_id"] != candidate["id"]:
                        lost_fence = True

                row = await connection.fetchrow(
                    "SELECT retries_used, failures, run_alone, max_attempts, cancel_requested FROM jobs WHERE id = $1 AND lane IS NOT NULL AND status = 'SERIALIZING' AND attempt = $2 AND lease_owner = $3 AND lease_expires_at <= clock_timestamp() FOR UPDATE SKIP LOCKED",
                    candidate["id"],
                    candidate["attempt"],
                    candidate["lease_owner"],
                )
                if row is None:
                    continue

                # The catalog marker is durable finalization work even for a
                # first upload, where there are no superseded vectors to journal.
                committed = not lost_fence and await connection.fetchval(
                    "SELECT EXISTS (SELECT 1 FROM files WHERE partition_name = $1 AND file_id = $2 AND indexed_by_job = $3)",
                    candidate["partition"],
                    candidate["file_id"],
                    candidate["id"],
                )
                is_cancelled = row["cancel_requested"] and not committed
                # Finalization after a catalog commit consumes the same bounded
                # retry budget as indexing; otherwise a permanently failing
                # post-commit step could leave the job non-terminal forever.
                charged = bool(row["run_alone"]) and not is_cancelled and not lost_fence
                next_failures = row["failures"] + int(charged)
                next_retry = row["retries_used"] + int(charged)
                is_poisoned = not is_cancelled and not lost_fence and next_failures >= row["max_attempts"]
                terminal_status = "CANCELLED" if is_cancelled or lost_fence else "FAILED" if is_poisoned else None
                terminal_reason = (
                    "cancelled"
                    if is_cancelled
                    else "fence_lost"
                    if lost_fence
                    else "finalization_exhausted"
                    if committed
                    else "poison"
                )
                updated = await connection.fetchrow(
                    """
                    UPDATE jobs
                       SET status = COALESCE($4::text, 'QUEUED'), retries_used = $5,
                           failures = failures + $8,
                           run_alone = ($4::text IS NULL),
                           payload = CASE WHEN $4::text = 'CANCELLED' THEN payload - 'callback_token_encrypted' ELSE payload END,
                           error = CASE WHEN $4::text = 'FAILED' AND $7
                                            THEN 'Queue post-commit recovery exhausted its retry budget.'
                                        WHEN $4::text = 'FAILED' THEN 'Queue lease expired after retry budget was exhausted.'
                                        WHEN $4::text = 'CANCELLED' AND $6 = 'fence_lost'
                                            THEN 'Queue lease expired after its file fence was lost.'
                                        WHEN $4::text = 'CANCELLED' THEN 'Cancellation was requested before the worker lease expired.' END,
                           error_reason = CASE WHEN $4::text = 'FAILED' THEN $6
                                               WHEN $4::text = 'CANCELLED' THEN $6
                                               ELSE error_reason END,
                           error_code = CASE WHEN $4::text = 'FAILED' THEN 'poison'
                                             WHEN $4::text = 'CANCELLED' THEN $6
                                             ELSE error_code END,
                           queue_callback_state = CASE
                               WHEN $4::text = 'FAILED' AND payload->>'queue_callback_url' IS NOT NULL
                                   THEN 'PENDING'
                               ELSE queue_callback_state END,
                           queue_callback_attempts = CASE
                               WHEN $4::text = 'FAILED' AND payload->>'queue_callback_url' IS NOT NULL THEN 0
                               ELSE queue_callback_attempts END,
                           queue_callback_available_at = CASE
                               WHEN $4::text = 'FAILED' AND payload->>'queue_callback_url' IS NOT NULL
                                   THEN clock_timestamp()
                               ELSE queue_callback_available_at END,
                           queue_callback_lease_owner = CASE
                               WHEN $4::text = 'FAILED' THEN NULL ELSE queue_callback_lease_owner END,
                           queue_callback_lease_expires_at = CASE
                               WHEN $4::text = 'FAILED' THEN NULL ELSE queue_callback_lease_expires_at END,
                           available_at = CASE WHEN $4::text IS NULL
                               THEN clock_timestamp() + make_interval(secs => $9)
                               ELSE available_at END,
                           completed_at = CASE WHEN $4::text IS NULL THEN NULL ELSE now() END,
                           cancel_requested = CASE WHEN $7 THEN false ELSE cancel_requested END,
                           lease_owner = NULL, lease_expires_at = NULL, heartbeat_at = NULL,
                           updated_at = now()
                     WHERE id = $1 AND attempt = $2 AND lease_owner = $3 AND lease_expires_at <= clock_timestamp()
                    RETURNING id
                    """,
                    candidate["id"],
                    candidate["attempt"],
                    candidate["lease_owner"],
                    terminal_status,
                    next_retry,
                    terminal_reason,
                    committed,
                    int(charged),
                    _retry_backoff(next_failures) if charged and not is_poisoned else 0.0,
                )
                if updated is None:
                    continue
                if terminal_status is None:
                    requeued += 1
                    continue

                terminal_ids.add(candidate["id"])
                released_slots += int(await self._user_repo.release_file_slot(candidate["id"], _connection=connection))
                if is_cancelled or lost_fence:
                    cancelled += 1
                else:
                    poisoned += 1
                if candidate["file_id"] is not None:
                    await connection.execute(
                        "DELETE FROM file_fences WHERE partition_name = $1 AND file_id = $2 AND holder_id = $3",
                        candidate["partition"],
                        candidate["file_id"],
                        candidate["id"],
                    )
                await connection.execute(
                    "DELETE FROM file_content_claims WHERE claim_token = 'task:' || $1",
                    candidate["id"],
                )

            else:
                if len(expired) < scan_limit:
                    expired_cursor = None

            # Reconcile terminal rows before retention can erase their resource
            # ownership. Lock each fence before its job, matching claim/settle.
            terminal_rows = await connection.fetch(
                """
                SELECT j.id, j.partition, j.file_id, COALESCE(j.completed_at, j.created_at) AS sweep_at
                  FROM jobs j
                 WHERE j.lane IS NOT NULL AND j.status = ANY($1::text[])
                   AND ($3::timestamptz IS NULL OR (COALESCE(j.completed_at, j.created_at), j.id) > ($3, $4::text))
                   AND (
                       EXISTS (SELECT 1 FROM file_quota_reservations r WHERE r.id = j.id)
                       OR EXISTS (
                           SELECT 1 FROM file_fences f
                            WHERE f.partition_name = j.partition AND f.file_id = j.file_id AND f.holder_id = j.id
                       )
                       OR EXISTS (SELECT 1 FROM file_content_claims c WHERE c.claim_token = 'task:' || j.id)
                       OR EXISTS (SELECT 1 FROM queue_vector_cleanups v WHERE v.job_id = j.id)
                   )
                 ORDER BY COALESCE(j.completed_at, j.created_at), j.id
                 LIMIT $2
                """,
                _TERMINAL_STATUSES,
                scan_limit,
                *(self._terminal_sweep_cursor or (None, None)),
            )
            terminal_cursor = None
            terminal_processed = 0
            for terminal in terminal_rows:
                if terminal_processed >= batch_size:
                    break
                terminal_cursor = (terminal["sweep_at"], terminal["id"])
                if terminal["file_id"] is not None:
                    owns_fence = await connection.fetchval(
                        "SELECT EXISTS (SELECT 1 FROM file_fences WHERE partition_name = $1 AND file_id = $2 AND holder_id = $3)",
                        terminal["partition"],
                        terminal["file_id"],
                        terminal["id"],
                    )
                    if owns_fence:
                        fence = await connection.fetchrow(
                            "SELECT holder_id FROM file_fences WHERE partition_name = $1 AND file_id = $2 AND holder_id = $3 FOR UPDATE SKIP LOCKED",
                            terminal["partition"],
                            terminal["file_id"],
                            terminal["id"],
                        )
                        if fence is None:
                            continue
                        await connection.execute(
                            "DELETE FROM file_fences WHERE partition_name = $1 AND file_id = $2 AND holder_id = $3",
                            terminal["partition"],
                            terminal["file_id"],
                            terminal["id"],
                        )
                await connection.execute(
                    "DELETE FROM file_content_claims WHERE claim_token = 'task:' || $1",
                    terminal["id"],
                )
                terminal_ids.add(terminal["id"])
                terminal_processed += 1
            else:
                if len(terminal_rows) < scan_limit:
                    terminal_cursor = None

            # Expire callbacks and credentials left behind by a dead sender.
            await connection.execute(
                """
                UPDATE jobs
                   SET payload = payload - 'callback_token_encrypted',
                       queue_callback_state = CASE WHEN queue_callback_state = 'PENDING'
                                                   THEN 'ABANDONED' ELSE queue_callback_state END,
                       queue_callback_lease_owner = NULL,
                       queue_callback_lease_expires_at = NULL
                 WHERE lane IS NOT NULL AND status = ANY($1::text[])
                   AND completed_at < clock_timestamp() - interval '1 hour'
                   AND (queue_callback_state = 'PENDING' OR payload ? 'callback_token_encrypted')
                """,
                _TERMINAL_STATUSES,
            )

        self._expired_sweep_cursor = expired_cursor
        self._terminal_sweep_cursor = terminal_cursor
        for task_id in terminal_ids:
            released_slots += int(await self._user_repo.release_file_slot(task_id))

        purged = await self.pool.fetchval(
            """
            WITH purged AS (
                DELETE FROM jobs j
                 WHERE j.lane IS NOT NULL AND j.status = ANY($1::text[])
                   AND COALESCE(j.completed_at, j.created_at) < now() - make_interval(secs => $2)
                   AND NOT EXISTS (SELECT 1 FROM file_quota_reservations r WHERE r.id = j.id)
                   AND NOT EXISTS (SELECT 1 FROM queue_vector_cleanups v WHERE v.job_id = j.id)
                   AND NOT EXISTS (SELECT 1 FROM file_fences f WHERE f.holder_id = j.id)
                   AND NOT EXISTS (SELECT 1 FROM file_content_claims c WHERE c.claim_token = 'task:' || j.id)
                   AND NOT EXISTS (
                       SELECT 1 FROM files f
                        WHERE f.indexed_by_job = j.id AND f.indexed_published = false
                   )
                   AND j.queue_callback_state IS DISTINCT FROM 'PENDING'
                RETURNING 1
            )
            SELECT count(*)::int FROM purged
            """,
            _TERMINAL_STATUSES,
            retention_seconds,
        )
        return QueueSweepResult(
            lock_acquired=True,
            requeued=requeued,
            poisoned=poisoned,
            cancelled=cancelled,
            released_slots=released_slots,
            purged=purged,
        )

    async def claim_terminal_queue_callbacks(
        self, *, owner: str, limit: int, lease_seconds: int = 60
    ) -> list[QueueCallbackDelivery]:
        if not owner or limit < 1 or lease_seconds < 1:
            raise ValueError("Queue callback claims require an owner and positive limits.")
        async with self.pool.acquire() as connection, connection.transaction():
            rows = await connection.fetch(
                """
                WITH due AS (
                    SELECT id
                      FROM jobs
                     WHERE queue_callback_state = 'PENDING'
                       AND queue_callback_available_at <= clock_timestamp()
                       AND queue_callback_attempts = 0
                       AND completed_at >= clock_timestamp() - interval '1 hour'
                     ORDER BY queue_callback_available_at, id
                     LIMIT $1
                     FOR UPDATE SKIP LOCKED
                )
                UPDATE jobs j
                   SET queue_callback_attempts = queue_callback_attempts + 1,
                       queue_callback_lease_owner = $2,
                       queue_callback_lease_expires_at = clock_timestamp() + make_interval(secs => $3),
                       updated_at = clock_timestamp()
                  FROM due
                 WHERE j.id = due.id
                RETURNING j.id, j.partition, j.file_id, j.payload, j.queue_callback_attempts, j.error_code
                """,
                limit,
                owner,
                lease_seconds,
            )
            deliveries = []
            cipher = None
            for row in rows:
                payload = row["payload"] or {}
                callback_url = payload.get("queue_callback_url") if isinstance(payload, dict) else None
                callback_metadata = payload.get("queue_callback_metadata", {}) if isinstance(payload, dict) else {}
                encrypted_token = payload.get("callback_token_encrypted") if isinstance(payload, dict) else None
                if not isinstance(callback_url, str) or not callback_url:
                    await connection.execute(
                        """
                        UPDATE jobs SET queue_callback_state = 'ABANDONED',
                                            payload = payload - 'callback_token_encrypted',
                                        queue_callback_lease_owner = NULL,
                                        queue_callback_lease_expires_at = NULL
                         WHERE id = $1 AND queue_callback_lease_owner = $2
                        """,
                        row["id"],
                        owner,
                    )
                    continue
                callback_token = None
                if encrypted_token is not None:
                    try:
                        if cipher is None:
                            cipher = queue_callback_cipher()
                        callback_token = cipher.decrypt(str(encrypted_token).encode()).decode()
                    except (InvalidToken, ValueError, UnicodeDecodeError):
                        await connection.execute(
                            """
                            UPDATE jobs SET queue_callback_state = 'ABANDONED',
                                            payload = payload - 'callback_token_encrypted',
                                            queue_callback_lease_owner = NULL,
                                            queue_callback_lease_expires_at = NULL
                             WHERE id = $1 AND queue_callback_lease_owner = $2
                            """,
                            row["id"],
                            owner,
                        )
                        logger.warning(
                            "Abandoned a queue failure callback whose token could not be decrypted",
                            task_id=row["id"],
                        )
                        continue
                deliveries.append(
                    QueueCallbackDelivery(
                        job_id=row["id"],
                        callback_url=callback_url,
                        partition=row["partition"],
                        file_id=row["file_id"] or "",
                        metadata=callback_metadata if isinstance(callback_metadata, dict) else {},
                        callback_token=callback_token,
                        attempts=row["queue_callback_attempts"],
                        error_code=row["error_code"],
                        retryable=row["error_code"] in {"dependency_unavailable", "transient"},
                    )
                )
            return deliveries

    async def settle_terminal_queue_callback(self, *, job_id: str, owner: str, delivered: bool) -> bool:
        if not owner:
            raise ValueError("Queue callback settlement requires an owner.")
        row = await self.pool.fetchrow(
            """
            UPDATE jobs
               SET queue_callback_state = CASE WHEN $3 THEN 'DELIVERED' ELSE 'ABANDONED' END,
                   queue_callback_lease_owner = NULL,
                   queue_callback_lease_expires_at = NULL,
                   payload = payload - 'callback_token_encrypted',
                   updated_at = clock_timestamp()
             WHERE id = $1 AND queue_callback_state = 'PENDING' AND queue_callback_lease_owner = $2
            RETURNING id
            """,
            job_id,
            owner,
            delivered,
        )
        return row is not None

    async def upsert_job(self, job: IndexationJob) -> IndexationJob:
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
        )
        if row is None:
            raise ValueError("Queue jobs must be written through enqueue")
        return self._row_to_job(row)

    async def get_job(self, job_id: str) -> IndexationJob | None:
        row = await self.pool.fetchrow(f"SELECT {_COLUMNS} FROM jobs WHERE id = $1", job_id)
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
             AND (jobs.lane IS NULL OR stage_progress.attempt = jobs.attempt)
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
                 AND (jobs.lane IS NULL OR stage_progress.attempt = jobs.attempt)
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
                 AND (jobs.lane IS NULL OR stage_progress.attempt = jobs.attempt)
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

    async def count_jobs(self) -> dict[str, int]:
        rows = await self.pool.fetch("SELECT status, COUNT(*)::int AS count FROM jobs GROUP BY status")
        return {row["status"]: int(row["count"]) for row in rows}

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
        worker_owners: Mapping[str, str] | None = None,
        worker_attempt_owners: Mapping[tuple[str, int], str] | None = None,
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
        conflicted_attempts: set[tuple[str, int]] = set()
        permanent_failed_task_ids: list[str] = []
        async with self.pool.acquire() as connection:
            async with connection.transaction():
                for task_id in task_ids:
                    task_conflicted_attempts: set[int] = set()
                    task_events = events_by_task.get(task_id, [])
                    task_summary = summaries_by_task.get(task_id)
                    try:
                        # The same fence protects catalog visibility and stage
                        # history. Read identity first without locking, then
                        # lock partition -> fence -> job, matching settlement
                        # and catalog writes.
                        identity = await connection.fetchrow(
                            "SELECT partition, file_id, lane FROM jobs WHERE id = $1",
                            task_id,
                        )
                        queue_fence_live = True
                        if identity is not None and identity["lane"] is not None:
                            partition_live = await connection.fetchval(
                                "SELECT 1 FROM partitions WHERE partition = $1 FOR KEY SHARE",
                                identity["partition"],
                            )
                            queue_fence_live = bool(
                                partition_live
                                and identity["file_id"] is not None
                                and await connection.fetchval(
                                    """
                                    SELECT 1 FROM file_fences
                                     WHERE partition_name = $1 AND file_id = $2 AND holder_id = $3
                                     FOR SHARE
                                    """,
                                    identity["partition"],
                                    identity["file_id"],
                                    task_id,
                                )
                            )
                        # Serialize all writers for one task before reading its
                        # event coverage. The version marker below only updates
                        # once, so it cannot serve as a lock for later batches.
                        job = await connection.fetchrow(
                            "SELECT id, lane, attempt, lease_owner, lease_expires_at FROM jobs WHERE id = $1 FOR UPDATE",
                            task_id,
                        )
                        if job is not None and job["lane"] is not None:
                            expected_attempts = {
                                *(event.attempt for event in task_events),
                                *([task_summary.attempt] if task_summary is not None else []),
                            }
                            expiry_live = await connection.fetchval(
                                "SELECT $1::timestamptz > clock_timestamp()", job["lease_expires_at"]
                            )
                            live_owner = (
                                worker_attempt_owners.get((task_id, job["attempt"]))
                                if worker_attempt_owners is not None
                                else worker_owners.get(task_id)
                                if worker_owners is not None
                                else None
                            )
                            live_attempt_valid = (
                                job["attempt"] in expected_attempts
                                and live_owner is not None
                                and job["lease_owner"] == live_owner
                                and expiry_live
                                and queue_fence_live
                            )
                            stale_attempts = expected_attempts - ({job["attempt"]} if live_attempt_valid else set())
                            if stale_attempts:
                                conflicted_attempts.update((task_id, attempt) for attempt in stale_attempts)
                                conflicted_task_ids.add(task_id)
                            if not live_attempt_valid:
                                conflicted_attempts.update((task_id, attempt) for attempt in expected_attempts)
                                conflicted_task_ids.add(task_id)
                                continue
                            task_events = [event for event in task_events if event.attempt == job["attempt"]]
                            if task_summary is not None and task_summary.attempt != job["attempt"]:
                                task_summary = None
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
                            for event in sorted(task_events, key=lambda item: (item.attempt, item.sequence)):
                                if await _insert_stage_event(connection, event):
                                    task_conflicted_attempts.add(event.attempt)

                            summary = task_summary
                            if summary is not None:
                                through = await _persisted_through_sequence(connection, task_id, summary.attempt)
                                await _upsert_stage_summary(
                                    connection,
                                    summary,
                                    persisted_through_sequence=through,
                                )

                            # Validate any complete invocation pairs after all
                            # out-of-order deliveries in this task group arrive.
                            event_attempts = {event.attempt for event in task_events}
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
                        conflicted_attempts.update((task_id, attempt) for attempt in task_conflicted_attempts)

        return StageProgressWriteResult(
            coverage=coverage,
            missing_parent_task_ids=missing_parent_task_ids,
            conflicted_task_ids=sorted(conflicted_task_ids),
            conflicted_attempts=sorted(conflicted_attempts),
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
            """
            WITH failed AS (
                UPDATE jobs
                SET status = 'FAILED', error = $1, error_reason = $1, completed_at = now(), updated_at = now()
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
        )

    async def count_unsettled_jobs(self, *, created_before: datetime) -> int:
        return await self.pool.fetchval(
            "SELECT COUNT(*)::int FROM jobs WHERE status <> ALL($1::text[]) AND created_at < $2",
            _TERMINAL_STATUSES,
            created_before,
        )

    async def purge_terminal_jobs(self, *, older_than: datetime) -> int:
        return await self.pool.fetchval(
            """
            WITH purged AS (
                DELETE FROM jobs
                -- Matches ix_jobs_settled_at. A row whose terminal write
                -- raced a failure has no completed_at and ages out on created_at.
                WHERE lane IS NULL
                  AND status = ANY($1::text[]) AND COALESCE(completed_at, created_at) < $2
                RETURNING 1
            )
            SELECT COUNT(*)::int FROM purged
            """,
            _TERMINAL_STATUSES,
            older_than,
        )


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
