"""Postgres implementation of :class:`DocumentRepository`.

Backed by the ``files`` table — the canonical record of every file indexed
into OpenRAG. The legacy :class:`components.indexer.vectordb.utils.PartitionFileManager`
exposed eight methods here that are decomposed onto this class:
``add_file_to_partition``, ``remove_file_from_partition``,
``update_file_metadata_in_db``, ``update_file_in_partition``,
``list_partition_files``, ``file_exists_in_partition``,
``get_files_by_relationship``, ``get_file_ancestors``.

The new port methods (``create_document`` / ``get_document`` / ...) take the
clean :class:`DocumentRecord` domain model — those are what Phase 8
orchestrators will call. The legacy method names are kept on the concrete
class (not on the ABC) so the Phase 7C shim can delegate to them unchanged.
Both sets read and write the same rows.

Status / error_message / filename / created_at fields exist on
``DocumentRecord`` but not on the ``files`` table — they are derived from
``file_metadata`` or set to safe defaults. Tracking these in their own
columns is a post-refactoring feature.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Callable, Collection, Mapping, Sequence
from contextlib import nullcontext
from typing import TYPE_CHECKING, Any

from core.config.model_endpoints import DEFAULT_ENDPOINT_ALIAS, embedder_fingerprint
from core.models.catalog import (
    INDEXING_CONTENT_CLAIM_TOKEN_PREFIX,
    QUEUE_CONTENT_CLAIM_TOKEN_PREFIX,
    TERMINAL_TASK_STATES,
    DocumentRecord,
    DocumentStatus,
)
from core.ports.document_repo import ContentClaimLease, DocumentRepository, IndexedCorpusState, SweepFileState
from core.utils.consts import is_reserved_partition_name
from core.utils.exceptions import (
    CatalogWriteNotStartedError,
    EmbedderChangedDuringIndexingError,
    FileFenceLostError,
    OpenRAGError,
    ValidationError,
)
from core.utils.logging import get_logger
from core.utils.object_keys import absolute_source
from services.persistence.errors import translates_postgres_errors
from services.persistence.file_count import decrement_file_counts
from services.persistence.queue_cancel import cancel_queue_jobs_on, lock_file_for_delete_on, lock_job_users_on
from services.persistence.queue_locks import lock_enqueue_on, try_lock_enqueue_on
from services.persistence.schema import KEYLESS_RELATIVE_SOURCE
from services.persistence.topic_tag_repo import replace_topic_tags_on

if TYPE_CHECKING:
    from datetime import datetime

    import asyncpg
from core.observability.file_fence_metrics import record_file_fence_commit_refused

# Note on JSON: ``ConnectionManager.initialize`` registers a json/jsonb codec
# on every connection, so reading a JSON column yields a Python dict and
# binding a dict to a JSON parameter is encoded transparently. The repo
# therefore does not encode values passed to JSON query parameters. The corpus
# digest below uses ``json.dumps`` only for an unambiguous local hash payload.

logger = get_logger()

_TERMINAL_JOB_STATUSES = sorted(state.value for state in TERMINAL_TASK_STATES)

# The fences of files with no unfinished job, expired for longer than the
# grace: their holder (a copy, a delete or a metadata update that died) stopped
# renewing long ago. Without its row, it can no longer commit (the catalog
# commit checks the holder), so the sweep may judge the file's chunks. A commit
# in flight holds the row ``FOR SHARE``: this waits for it, and the read that
# follows sees its catalog row.
_DROP_STALE_SWEEP_FENCES_SQL = """
DELETE FROM file_fences AS fence
 USING unnest($1::text[], $2::text[]) AS requested(partition_name, file_id)
 WHERE fence.partition_name = requested.partition_name
   AND fence.file_id = requested.file_id
   AND fence.expires_at < now() - make_interval(secs => $3)
   AND NOT EXISTS (
       SELECT 1 FROM jobs
        WHERE jobs.partition = fence.partition_name
          AND jobs.file_id = fence.file_id
          AND jobs.status <> ALL($4::text[])
   )
"""

# One statement, so one snapshot: a job that commits its row and settles
# between two reads can't look finished with no row. $5 false: a fence counts
# only when not stale, since a stale one on a file with no unfinished job is
# what _DROP_STALE_SWEEP_FENCES_SQL would remove, and the job keeps the file
# busy otherwise. $5 true, once those rows are removed: every fence counts.
# ``fenced`` is any fence row, so a file fenced but not busy is one whose stale
# fence was counted as gone.
_SWEEP_STATES_SQL = """
SELECT requested.partition_name, requested.file_id, files.indexed_at,
       EXISTS (
           SELECT 1 FROM file_fences AS fence
            WHERE fence.partition_name = requested.partition_name
              AND fence.file_id = requested.file_id
       ) AS fenced,
       EXISTS (
           SELECT 1 FROM file_fences AS fence
            WHERE fence.partition_name = requested.partition_name
              AND fence.file_id = requested.file_id
              AND ($5 OR fence.expires_at >= now() - make_interval(secs => $4))
       ) OR EXISTS (
           SELECT 1 FROM jobs
            WHERE jobs.partition = requested.partition_name
              AND jobs.file_id = requested.file_id
              AND jobs.status <> ALL($3::text[])
       ) AS busy
  FROM (SELECT DISTINCT * FROM unnest($1::text[], $2::text[])) AS requested(partition_name, file_id)
  LEFT JOIN files
    ON files.partition_name = requested.partition_name AND files.file_id = requested.file_id
"""

# The endpoint a partition's files are embedded with, as the catalog write
# records a file against it (#958): the partition's own embedder, or the default
# one when it rides the alias. Both FOR SHARE, see _refuse_if_embedder_changed.
_LOCK_PARTITION_EMBEDDER_SQL = "SELECT embedder FROM partitions WHERE partition = $1 FOR SHARE"
_LOCK_EMBEDDER_ENDPOINT_SQL = """
    SELECT name, endpoint, model_name, extra
    FROM model_endpoints
    WHERE model_type = 'embedder' AND (name = $1 OR ($1 = $2 AND is_default))
    FOR SHARE
    """


class _BeforeTheWrite:
    """Enter what a write needs before its transaction begins (a connection, the BEGIN).

    A failure to enter it raises :class:`CatalogWriteNotStartedError` from the
    error, since nothing is written yet. Leaving it is left to the wrapped
    context: the COMMIT, a rollback, the release of the connection.
    """

    def __init__(self, context: Any) -> None:
        self._context = context

    async def __aenter__(self) -> Any:
        try:
            return await self._context.__aenter__()
        except Exception as exc:
            raise CatalogWriteNotStartedError("The catalog could not be reached to begin the write.") from exc

    async def __aexit__(self, *exc_info: Any) -> Any:
        return await self._context.__aexit__(*exc_info)


async def _require_file_fence(conn: asyncpg.Connection, partition: str, file_id: str, holder_id: str) -> None:
    """Refuse a catalog write by an operation that no longer holds the file's fence (#1430).

    ``FOR SHARE`` keeps the fence from being taken over or dropped until this
    transaction ends: a delete that takes the fence right after the write sees
    the committed row and removes it, never a row it could miss.

    The partition's row is locked first. A partition delete locks it before its
    cascade removes the partition's fences, and the write locks it anyway (the
    embedder check, the foreign key of a new file row): taking the fence first
    would hold the two in the opposite order, and the delete and the write could
    deadlock. Locked first, the write waits for the delete, then finds its fence
    gone.
    """
    await conn.execute("SELECT 1 FROM partitions WHERE partition = $1 FOR KEY SHARE", partition)
    held = await conn.fetchval(
        """
        SELECT 1 FROM file_fences
         WHERE partition_name = $1 AND file_id = $2 AND holder_id = $3
           FOR SHARE
        """,
        partition,
        file_id,
        holder_id,
    )
    if not held:
        record_file_fence_commit_refused()
        raise FileFenceLostError(file_id, partition)


async def _require_queue_attempt_after_commit(
    conn: asyncpg.Connection,
    partition: str,
    file_id: str,
    queue_attempt: tuple[str, int, str] | None,
    *,
    for_update: bool = False,
) -> None:
    """For a queue attempt's write that follows its commit (the workspace attachment and the file's ownership).

    ``queue_attempt`` is ``(job_id, attempt, lease_owner)``; ``None`` (the
    Ray path) checks nothing. The file's fence, then the job's users, then
    the job's token, as the commit takes them, without the cancel check: a
    cancel after the commit is a no-op. An attempt that lost the job gets
    ``FileFenceLostError``.

    The users before the job's row: each of these writes then locks the
    file's row, which an account delete of its uploader locks too (setting
    ``created_by`` to NULL) before it waits on the job's row. Holding the job
    row first would close that cycle.
    """
    if queue_attempt is None:
        return
    job_id, attempt, owner = queue_attempt
    await _require_file_fence(conn, partition, file_id, job_id)
    await lock_job_users_on(conn, job_id)
    await _require_live_queue_attempt(
        conn, partition, file_id, job_id, attempt, owner, after_commit=True, for_update=for_update
    )


async def _require_live_queue_attempt(
    conn: asyncpg.Connection,
    partition: str,
    file_id: str,
    job_id: str,
    attempt: int,
    owner: str,
    *,
    after_commit: bool = False,
    for_update: bool = False,
) -> None:
    """Refuse a queue attempt's catalog write unless it is still the live one.

    After the fence check, in the same transaction: the job row must still
    carry this attempt's fencing token, be running, and have no cancel
    requested. ``FOR SHARE`` holds it so: a sweeper reclaim, a settle and a
    cancel all write the row, so none of them lands between this check and
    the commit. The token decides, not the lease's clock: a lease that
    ran out but that the sweeper hasn't reclaimed yet is still this attempt's,
    since no other attempt can exist before the reclaim, and the reclaim waits
    for this lock. Refusing it would fail the file instead of retrying it.
    The cancel check is what makes "cancel before commit wins" exact.
    ``after_commit`` leaves it out, for a write that follows the commit (the
    workspace attachment): a cancel after the commit is a no-op.
    ``for_update`` takes the row ``FOR NO KEY UPDATE`` instead, for a write
    that then updates it: two of them holding it ``FOR SHARE`` would deadlock
    on that update.
    Locked after the fence, as every queue write does.
    """
    lock = "FOR NO KEY UPDATE" if for_update else "FOR SHARE"
    live = await conn.fetchval(
        f"""
        SELECT 1 FROM jobs
         WHERE id = $1 AND attempt = $2 AND lease_owner = $3
           AND status = 'SERIALIZING' AND ($4::boolean OR NOT cancel_requested)
           {lock}
        """,
        job_id,
        attempt,
        owner,
        after_commit,
    )
    if not live:
        raise FileFenceLostError(file_id, partition)


async def _record_workspace_attachment(
    conn: asyncpg.Connection, job_id: str, partition: str, workspace_ids: Sequence[str] | None
) -> None:
    """Record the workspaces a queue commit's attachment is for, by the rows they name now (#1645).

    Each requested id gets ``{"pk": <workspaces.id or null>, "done": false}``.
    The attachment inserts into that row, not into whatever row has the id
    later, and marks it done as it inserts, so a later attempt of the job
    attaches only what isn't done: a link removed since stays removed, and a
    workspace recreated with the same id doesn't get the file.
    """
    if not workspace_ids:
        return
    await conn.execute(
        """
        UPDATE jobs
           SET workspace_attachment = (
               SELECT jsonb_object_agg(requested.workspace_id, jsonb_build_object('pk', w.id, 'done', false))
                 FROM unnest($3::text[]) AS requested(workspace_id)
                 LEFT JOIN workspaces w
                   ON w.partition_name = $2 AND w.workspace_id = requested.workspace_id
           )
         WHERE id = $1
        """,
        job_id,
        partition,
        list(dict.fromkeys(workspace_ids)),
    )


async def _record_degraded_stages(conn: asyncpg.Connection, job_id: str, file_metadata: dict | None) -> None:
    """A later claim must see the committed stages even if this worker dies before settlement."""
    stages = (file_metadata or {}).get("degraded_stages")
    if stages:
        await conn.execute("UPDATE jobs SET degraded_stages = $2::text[] WHERE id = $1", job_id, stages)


def _queue_attempt_args(fence_holder_id: str | None, queue_attempt: int | None, queue_owner: str | None) -> bool:
    """Whether a commit carries a queue attempt's fencing token, checked for shape."""
    if queue_attempt is None and queue_owner is None:
        return False
    if queue_attempt is None or queue_attempt < 1 or not queue_owner or fence_holder_id is None:
        raise ValueError("A queue attempt's commit needs its job id as fence holder, its attempt and its owner.")
    return True


async def _refuse_if_embedder_changed(
    conn: asyncpg.Connection,
    partition: str,
    fingerprint: Mapping[str, str | None],
) -> None:
    """Refuse to record a file whose vectors its partition's embedder no longer makes (#958).

    The vectors are already stored, built from whatever endpoint config the
    indexer held when it embedded them. An edit to that endpoint, or a move of
    the partition to another, can commit while the file is still indexing,
    unseen by the edit guard: it counts catalog rows, and this is the row.

    So the check runs here, in the transaction that makes the file visible, with
    the partition and its endpoint row locked FOR SHARE. An endpoint edit locks
    that row FOR UPDATE before it counts indexed files: either this file commits
    first and the edit counts it, or the edit commits first and this check sees
    it. ``partitions`` is locked before the endpoint row, the order
    ``set_default`` takes; the other way round, the two can deadlock.
    """
    await conn.execute("LOCK TABLE partitions IN ROW EXCLUSIVE MODE")
    # No row yet: this write creates the partition, on the column default.
    embedder = await conn.fetchval(_LOCK_PARTITION_EMBEDDER_SQL, partition) or DEFAULT_ENDPOINT_ALIAS
    endpoint = await conn.fetchrow(_LOCK_EMBEDDER_ENDPOINT_SQL, embedder, DEFAULT_ENDPOINT_ALIAS)
    if endpoint is None:
        # Nothing registered to compare with (an env-only embedder): nothing an
        # admin can have edited.
        return
    current = embedder_fingerprint(endpoint["endpoint"], endpoint["model_name"], endpoint["extra"])
    changed = [key for key, value in current.items() if fingerprint.get(key) != value]
    if changed:
        raise EmbedderChangedDuringIndexingError(
            f"Embedder '{endpoint['name']}' of partition '{partition}' changed ({', '.join(changed)}) while "
            "this file was being indexed, so its vectors came from the previous configuration and were not "
            "kept. Index the file again."
        )


async def fetch_partition_originals(
    executor: asyncpg.Pool | asyncpg.Connection, partition: str
) -> list[dict[str, str | None]]:
    """The distinct ``object_key`` and ``source`` pairs of a partition's files, read on ``executor``."""
    rows = await executor.fetch(
        "SELECT DISTINCT file_metadata ->> 'object_key' AS object_key, file_metadata ->> 'source' AS source "
        "FROM files WHERE partition_name = $1 "
        "AND (file_metadata ->> 'object_key' IS NOT NULL OR file_metadata ->> 'source' IS NOT NULL)",
        partition,
    )
    return [{"object_key": row["object_key"], "source": row["source"]} for row in rows]


@translates_postgres_errors
class PgDocumentRepository(DocumentRepository):
    """asyncpg-backed implementation of :class:`DocumentRepository`."""

    def __init__(self, pool_getter: Callable[[], asyncpg.Pool], *, default_file_quota: int = -1) -> None:
        self._pool_getter = pool_getter
        # Resolves a NULL ``users.file_quota`` when an insert re-checks the
        # quota (``recheck_quota_if_slot_gone``), as admission does.
        self._default_file_quota = default_file_quota

    @property
    def pool(self) -> asyncpg.Pool:
        return self._pool_getter()

    # ── DocumentRepository port methods ──────────────────────────────

    async def catalog_write_landed(
        self, partition: str, file_id: str, holder_id: str | None, indexed_at: datetime | None
    ) -> bool | None:
        if holder_id is None or indexed_at is None:
            return None
        async with self.pool.acquire() as conn, conn.transaction(isolation="read_committed"):
            # The writer holds FOR SHARE until commit or rollback. Take a
            # conflicting lock, then read the file in a fresh statement snapshot.
            held = await conn.fetchval(
                """SELECT 1 FROM file_fences
                   WHERE partition_name = $1 AND file_id = $2 AND holder_id = $3
                   FOR UPDATE""",
                partition,
                file_id,
                holder_id,
                timeout=5,
            )
            if not held:
                return None
            stamp = await conn.fetchval(
                "SELECT indexed_at FROM files WHERE partition_name = $1 AND file_id = $2",
                partition,
                file_id,
            )
            return stamp == indexed_at

    async def get_indexed_documents(self, keys: Collection[tuple[str, str]]) -> dict[tuple[str, str], datetime]:
        if not keys:
            return {}
        partitions, file_ids = zip(*keys)
        rows = await self.pool.fetch(
            """
            SELECT f.partition_name, f.file_id, f.indexed_at
            FROM files f
            JOIN unnest($1::text[], $2::text[]) AS requested(partition_name, file_id)
              ON f.partition_name = requested.partition_name AND f.file_id = requested.file_id
            """,
            list(partitions),
            list(file_ids),
        )
        return {(r["partition_name"], r["file_id"]): r["indexed_at"] for r in rows}

    async def get_indexed_versions(
        self, keys: Collection[tuple[str, str]]
    ) -> dict[tuple[str, str], tuple[datetime, int | None]]:
        if not keys:
            return {}
        partitions, file_ids = zip(*keys)
        rows = await self.pool.fetch(
            """
            SELECT f.partition_name, f.file_id, f.indexed_at, f.chunk_count
            FROM files f
            JOIN unnest($1::text[], $2::text[]) AS requested(partition_name, file_id)
              ON f.partition_name = requested.partition_name AND f.file_id = requested.file_id
            """,
            list(partitions),
            list(file_ids),
        )
        return {(r["partition_name"], r["file_id"]): (r["indexed_at"], r["chunk_count"]) for r in rows}

    async def get_sweep_states(
        self,
        keys: Collection[tuple[str, str]],
        *,
        stale_fence_seconds: float,
        drop_stale_fences: bool = False,
    ) -> dict[tuple[str, str], SweepFileState]:
        if not 0 <= stale_fence_seconds < float("inf"):
            raise ValueError("The stale fence age must be finite and nonnegative")
        if not keys:
            return {}
        partitions, file_ids = (list(column) for column in zip(*keys))
        stale = float(stale_fence_seconds)
        async with self.pool.acquire() as conn:
            if drop_stale_fences:
                await conn.execute(_DROP_STALE_SWEEP_FENCES_SQL, partitions, file_ids, stale, _TERMINAL_JOB_STATUSES)
            rows = await conn.fetch(
                _SWEEP_STATES_SQL, partitions, file_ids, _TERMINAL_JOB_STATUSES, stale, drop_stale_fences
            )
        return {
            (row["partition_name"], row["file_id"]): SweepFileState(
                indexed_at=row["indexed_at"], busy=row["busy"], stale_fence=row["fenced"] and not row["busy"]
            )
            for row in rows
        }

    async def list_indexed_documents(
        self, partition: str, *, before: datetime, after: str | None = None, limit: int = 500
    ) -> list[str]:
        if not partition or not 1 <= limit <= 1000:
            raise ValueError("A partition and a page size between 1 and 1000 are required")
        rows = await self.pool.fetch(
            """
            SELECT file_id FROM files
            WHERE partition_name = $1 AND indexed_at < $2
              AND ($3::text IS NULL OR file_id > $3)
            ORDER BY file_id LIMIT $4
            """,
            partition,
            before,
            after,
            limit,
        )
        return [r["file_id"] for r in rows]

    async def get_indexed_corpus_state(
        self,
        partition: str,
        *,
        document_ids_limit: int = 0,
    ) -> IndexedCorpusState:
        if not partition:
            raise ValueError("A partition is required")
        if document_ids_limit < 0:
            raise ValueError("The document ID limit cannot be negative")
        digest = hashlib.sha256()
        count = 0
        document_ids: list[str] = []
        document_ids_truncated = False
        async with self.pool.acquire() as conn:
            async with conn.transaction(isolation="repeatable_read", readonly=True):
                rows = conn.cursor(
                    """
                    SELECT file_id, indexed_at, content_sha256, chunk_count,
                           relationship_id, parent_id,
                           indexation_config->>'embedder_model_name' AS embedder_model_name,
                           indexation_config->>'embedder_vector_field' AS embedder_vector_field
                    FROM files
                    WHERE partition_name = $1
                    ORDER BY file_id COLLATE "C"
                    """,
                    partition,
                    prefetch=1000,
                )
                async for row in rows:
                    indexed_at = row["indexed_at"]
                    identity = [
                        row["file_id"],
                        indexed_at.isoformat() if indexed_at is not None else None,
                        row["content_sha256"],
                        row["chunk_count"],
                        row["relationship_id"],
                        row["parent_id"],
                        # A re-embed changes the vectors and only these.
                        row["embedder_model_name"],
                        row["embedder_vector_field"],
                    ]
                    digest.update(json.dumps(identity, separators=(",", ":"), ensure_ascii=False).encode())
                    digest.update(b"\n")
                    count += 1
                    if document_ids_limit:
                        if len(document_ids) < document_ids_limit:
                            document_ids.append(row["file_id"])
                        else:
                            document_ids_truncated = True
        return IndexedCorpusState(
            count=count,
            digest=digest.hexdigest(),
            document_ids=tuple(document_ids),
            document_ids_truncated=document_ids_truncated,
        )

    async def create_document(self, doc: DocumentRecord) -> DocumentRecord:
        """Insert a document row keyed by (file_id, partition).

        The port-level ``DocumentRecord.id`` is treated as the natural
        ``file_id`` — the legacy schema uses an integer surrogate PK but
        every caller identifies documents by ``file_id``. If ``doc.id`` is
        a default UUID and ``doc.file_id`` is also set, the explicit
        ``file_id`` wins.
        """
        file_id = doc.file_id or doc.id
        metadata = dict(doc.metadata or {})
        if doc.filename and "filename" not in metadata:
            metadata["filename"] = doc.filename
        if doc.status and doc.status != DocumentStatus.QUEUED:
            metadata["status"] = doc.status.value
        if doc.error_message:
            metadata["error_message"] = doc.error_message
        await self.pool.execute(
            """
            INSERT INTO files (file_id, partition_name, file_metadata,
                               indexation_config, created_by, relationship_id, parent_id,
                               content_sha256, chunk_count)
            VALUES ($1, $2, $3::json, $4::jsonb, $5, $6, $7, $8, $9)
            """,
            file_id,
            doc.partition,
            metadata,
            doc.indexation_config,
            doc.created_by,
            doc.relationship_id,
            doc.parent_id,
            doc.content_sha256,
            doc.chunk_count,
        )
        return doc.model_copy(update={"file_id": file_id, "metadata": metadata})

    async def get_document(self, document_id: str) -> DocumentRecord | None:
        """Fetch a document by ``file_id`` (any partition).

        The current schema does not enforce ``file_id`` uniqueness across
        partitions, so this returns the first match. Callers that need
        partition-scoped lookup should use
        :meth:`file_exists_in_partition` or the legacy
        :meth:`list_partition_files`.
        """
        row = await self.pool.fetchrow(
            "SELECT * FROM files WHERE file_id = $1 LIMIT 1",
            document_id,
        )
        return self._row_to_document(row) if row else None

    async def list_documents(
        self,
        partition: str | list[str] | None = None,
        status: str | None = None,
        offset: int = 0,
        limit: int = 50,
    ) -> list[DocumentRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if isinstance(partition, str):
            params.append(partition)
            clauses.append(f"partition_name = ${len(params)}")
        elif isinstance(partition, list) and partition:
            params.append(partition)
            clauses.append(f"partition_name = ANY(${len(params)}::text[])")
        if status:
            # status is stored inside file_metadata; we filter on the JSON path
            params.append(status)
            clauses.append(f"file_metadata->>'status' = ${len(params)}")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.extend([limit, offset])
        rows = await self.pool.fetch(
            f"SELECT * FROM files {where} ORDER BY id DESC LIMIT ${len(params) - 1} OFFSET ${len(params)}",
            *params,
        )
        return [self._row_to_document(r) for r in rows]

    async def update_document(self, document_id: str, **fields: Any) -> DocumentRecord | None:
        """Patch a document row by ``file_id``.

        Accepts the port's domain field names — ``metadata``,
        ``status``, ``error_message``, ``relationship_id``, ``parent_id``,
        ``filename``. ``status`` / ``error_message`` / ``filename`` are
        folded into ``file_metadata`` since the schema has no dedicated
        columns for them.
        """
        if not fields:
            return await self.get_document(document_id)
        async with self.pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT * FROM files WHERE file_id = $1 LIMIT 1",
                document_id,
            )
            if row is None:
                return None
            metadata = dict(row["file_metadata"] or {})
            sets: list[str] = []
            params: list[Any] = []

            for json_only in ("filename", "status", "error_message"):
                if json_only in fields:
                    value = fields.pop(json_only)
                    if json_only == "status" and hasattr(value, "value"):
                        value = value.value
                    metadata[json_only] = value
            if "metadata" in fields:
                merged = fields.pop("metadata") or {}
                metadata.update(merged)
            # We always rewrite file_metadata so JSON-only updates are persisted.
            params.append(metadata)
            sets.append(f"file_metadata = ${len(params)}::json")
            if "indexation_config" in fields:
                params.append(fields.pop("indexation_config"))
                sets.append(f"indexation_config = ${len(params)}::jsonb")

            for column in ("relationship_id", "parent_id", "created_by", "chunk_count"):
                if column in fields:
                    params.append(fields.pop(column))
                    sets.append(f"{column} = ${len(params)}")
            if "partition" in fields:
                params.append(fields.pop("partition"))
                sets.append(f"partition_name = ${len(params)}")

            # Silently ignore any unknown keys to match Pydantic-style flexibility.
            params.append(row["id"])
            await conn.execute(
                f"UPDATE files SET {', '.join(sets)} WHERE id = ${len(params)}",
                *params,
            )
            updated = await conn.fetchrow("SELECT * FROM files WHERE id = $1", row["id"])
        return self._row_to_document(updated) if updated else None

    async def delete_document(self, document_id: str) -> bool:
        """Delete a document by ``file_id`` across any partition.

        Decrements the uploader's ``file_count`` (clamped at zero) to keep
        quota accounting honest, matching :meth:`remove_file_from_partition`.
        Cancels no queue job of the file, unlike that one: not for a
        deployment with the queue.
        """
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                # The uploader before the file's row, as every catalog delete
                # takes them (``lock_delete_users_on``): one that took the row
                # first, then waited on the user for the decrement, would
                # deadlock with one holding the user and waiting on the row.
                await conn.execute(
                    """
                    SELECT 1 FROM users
                     WHERE id IN (SELECT created_by FROM files WHERE file_id = $1 ORDER BY id LIMIT 1)
                       FOR NO KEY UPDATE
                    """,
                    document_id,
                )
                row = await conn.fetchrow(
                    """
                    WITH target AS (
                        SELECT id
                        FROM files
                        WHERE file_id = $1
                        ORDER BY id
                        LIMIT 1
                    )
                    DELETE FROM files AS file
                    USING target
                    WHERE file.id = target.id
                    RETURNING file.created_by
                    """,
                    document_id,
                )
                deleted_rows = [row] if row is not None else []
                counters_adjusted = await decrement_file_counts(conn, deleted_rows)
                logger.bind(
                    operation="delete_document",
                    deleted_rows=len(deleted_rows),
                    counters_adjusted=counters_adjusted,
                ).debug("Catalog file deletion accounted")
                return row is not None

    async def delete_documents_by_partition(self, partition: str) -> int:
        """Bulk-delete every file in a partition and decrement uploader counts.

        Cancels no queue job: not for a deployment with the queue, where the
        partition's delete (``PgPartitionRepository.delete_partition``) does.
        """
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                # The uploaders before the file rows, in id order, as every
                # catalog delete takes them (``lock_delete_users_on``).
                await conn.execute(
                    """
                    SELECT 1 FROM users
                     WHERE id IN (SELECT created_by FROM files WHERE partition_name = $1)
                     ORDER BY id
                       FOR NO KEY UPDATE
                    """,
                    partition,
                )
                deleted_rows = await conn.fetch(
                    "DELETE FROM files WHERE partition_name = $1 RETURNING created_by",
                    partition,
                )
                counters_adjusted = await decrement_file_counts(conn, deleted_rows)
                logger.bind(
                    operation="delete_documents_by_partition",
                    deleted_rows=len(deleted_rows),
                    counters_adjusted=counters_adjusted,
                ).debug("Catalog file deletion accounted")
                return len(deleted_rows)

    async def count_documents(
        self,
        partition: str | list[str] | None = None,
        status: str | None = None,
    ) -> int:
        clauses: list[str] = []
        params: list[Any] = []
        if isinstance(partition, str):
            params.append(partition)
            clauses.append(f"partition_name = ${len(params)}")
        elif isinstance(partition, list) and partition:
            params.append(partition)
            clauses.append(f"partition_name = ANY(${len(params)}::text[])")
        if status:
            params.append(status)
            clauses.append(f"file_metadata->>'status' = ${len(params)}")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        return await self.pool.fetchval(f"SELECT COUNT(*)::int FROM files {where}", *params)

    async def file_exists_in_partition(self, file_id: str, partition: str) -> bool:
        return await self.pool.fetchval(
            "SELECT EXISTS (SELECT 1 FROM files WHERE file_id = $1 AND partition_name = $2)",
            file_id,
            partition,
        )

    async def file_revision(self, file_id: str, partition: str) -> str | None:
        """Opaque catalog revision for detecting edits during a fenced copy."""
        # Only compared within one copy. Each committed update creates a
        # new tuple, even if it restores the original metadata.
        return await self.pool.fetchval(
            "SELECT xmin::text FROM files WHERE file_id = $1 AND partition_name = $2", file_id, partition
        )

    async def get_file_metadata(
        self, file_id: str, partition: str, *, wait_for_writer: bool = False, wait_for_insert: bool = False
    ) -> dict[str, Any] | None:
        sql = "SELECT file_metadata, partition_name, indexed_at FROM files WHERE file_id = $1 AND partition_name = $2"
        if wait_for_insert:
            # An unfenced insert holds a foreign-key lock on the partition until
            # commit. Wait for it before taking a fresh snapshot of the file.
            async with self.pool.acquire() as conn, conn.transaction(isolation="read_committed"):
                await conn.execute("SELECT id FROM partitions WHERE partition = $1 FOR UPDATE", partition)
                row = await conn.fetchrow(sql, file_id, partition)
        elif wait_for_writer:
            async with self.pool.acquire() as conn, conn.transaction(isolation="read_committed"):
                await conn.execute("SELECT id FROM partitions WHERE partition = $1 FOR KEY SHARE", partition)
                # A pending insert has no visible file row to lock yet. The
                # catalog writer holds the fence row until its transaction ends.
                await conn.execute(
                    "SELECT 1 FROM file_fences WHERE partition_name = $1 AND file_id = $2 FOR UPDATE",
                    partition,
                    file_id,
                )
                row = await conn.fetchrow(sql + " FOR UPDATE", file_id, partition)
        else:
            row = await self.pool.fetchrow(sql, file_id, partition)
        if row is None:
            return None
        indexed_at = row["indexed_at"]
        # These fields are catalog columns, not upload metadata. Keep them
        # authoritative even when copied metadata contains stale values.
        return {
            **(row["file_metadata"] or {}),
            "partition": row["partition_name"],
            "indexed_at": indexed_at.isoformat() if indexed_at else None,
        }

    async def referenced_object_keys(self, sources_by_key: Mapping[str, Sequence[str]]) -> set[str]:
        keys = sorted(key for key in sources_by_key if key)
        if not keys:
            return set()
        key_by_source = {source: key for key, sources in sources_by_key.items() if key for source in sources if source}
        # Each side matches an expression index (``ix_files_object_key``,
        # ``ix_files_source``), so the lookup is a bitmap OR of index scans.
        rows = await self.pool.fetch(
            "SELECT DISTINCT file_metadata ->> 'object_key' AS object_key, file_metadata ->> 'source' AS source "
            "FROM files WHERE file_metadata ->> 'object_key' = ANY($1::text[]) "
            "OR (file_metadata ->> 'source' = ANY($2::text[]) AND file_metadata ->> 'object_key' IS NULL)",
            keys,
            sorted(key_by_source),
        )
        found = {row["object_key"] if row["object_key"] is not None else key_by_source[row["source"]] for row in rows}
        # A row written by 1.1.7 or earlier may record its source relative to
        # the working directory, in any spelling (``../data/x``,
        # ``../openrag/../data/x``). A download reads it normalized
        # (``absolute_source``), so this check does too, for the keyless rows
        # whose file name matches (``ix_files_keyless_relative_source``).
        names = sorted({os.path.basename(source) for source in key_by_source})
        if names:
            relative = await self.pool.fetch(
                "SELECT DISTINCT file_metadata ->> 'source' AS source FROM files "
                f"WHERE {KEYLESS_RELATIVE_SOURCE} "
                "AND regexp_replace(file_metadata ->> 'source', '^.*/', '') = ANY($1::text[])",
                names,
            )
            for row in relative:
                if (key := key_by_source.get(absolute_source(row["source"]))) is not None:
                    found.add(key)
        return found

    async def list_partition_originals(self, partition: str) -> list[dict[str, str | None]]:
        return await fetch_partition_originals(self.pool, partition)

    async def list_file_locators(
        self, *, after: tuple[str, str] | None = None, limit: int = 1000
    ) -> list[dict[str, str | None]]:
        # Keyset pagination on uix_file_id_partition (file_id, partition_name).
        columns = (
            "SELECT file_id, partition_name, file_metadata ->> 'object_key' AS object_key, "
            "file_metadata ->> 'source' AS source FROM files "
        )
        order = "ORDER BY file_id, partition_name LIMIT $"
        if after is None:
            rows = await self.pool.fetch(columns + order + "1", limit)
        else:
            rows = await self.pool.fetch(
                columns + "WHERE (file_id, partition_name) > ($1, $2) " + order + "3", after[0], after[1], limit
            )
        return [
            {
                "file_id": row["file_id"],
                "partition": row["partition_name"],
                "object_key": row["object_key"],
                "source": row["source"],
            }
            for row in rows
        ]

    async def get_indexation_config(self, file_id: str, partition: str) -> dict[str, Any] | None:
        config = await self.pool.fetchval(
            "SELECT indexation_config FROM files WHERE file_id = $1 AND partition_name = $2",
            file_id,
            partition,
        )
        return dict(config) if isinstance(config, dict) else None

    async def get_content_sha256(self, file_id: str, partition: str) -> str | None:
        return await self.pool.fetchval(
            "SELECT content_sha256 FROM files WHERE file_id = $1 AND partition_name = $2",
            file_id,
            partition,
        )

    async def claim_content_sha256(
        self,
        *,
        file_id: str,
        partition: str,
        content_sha256: str,
        claim_token: str,
        replace: bool = False,
        _connection: asyncpg.Connection | None = None,
    ) -> str | None:
        """Atomically reserve content while it is being indexed."""
        async with nullcontext(_connection) if _connection is not None else self.pool.acquire() as conn:
            async with conn.transaction(isolation="read_committed"):
                # Same check and lock order as enqueue: the claim row's foreign
                # key must not turn a missing partition into an ambiguous
                # admission, and FOR KEY SHARE makes a concurrent delete wait
                # for this transaction instead of racing the claim insert.
                partition_id = await conn.fetchval(
                    "SELECT id FROM partitions WHERE partition = $1 FOR KEY SHARE",
                    partition,
                )
                if partition_id is None:
                    raise OpenRAGError(
                        "The requested partition does not exist.",
                        code="PARTITION_NOT_FOUND",
                        status_code=404,
                    )
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtext($1), hashtext($2))",
                    partition,
                    content_sha256,
                )
                existing_file_id = await conn.fetchval(
                    """
                    SELECT file_id FROM files
                    WHERE partition_name = $1 AND content_sha256 = $2
                    LIMIT 1
                    """,
                    partition,
                    content_sha256,
                )
                if existing_file_id is not None and not (replace and existing_file_id == file_id):
                    return existing_file_id

                # Give admission the same one-minute grace as Ray. Never wait
                # on an enqueue while holding the digest lock. A fresh snapshot
                # after taking the lock sees a commit racing this read.
                stale = await conn.fetchval(
                    """SELECT claim_token FROM file_content_claims
                       WHERE partition_name = $1 AND content_sha256 = $2
                         AND claim_token LIKE $3 AND expires_at <= now() + interval '23 hours 59 minutes'""",
                    partition,
                    content_sha256,
                    f"{QUEUE_CONTENT_CLAIM_TOKEN_PREFIX}%",
                )
                if stale:
                    job_id = stale.removeprefix(QUEUE_CONTENT_CLAIM_TOKEN_PREFIX)
                    if await try_lock_enqueue_on(conn, job_id):
                        await conn.execute(
                            """DELETE FROM file_content_claims
                               WHERE partition_name = $1 AND content_sha256 = $2 AND claim_token = $3
                                 AND NOT EXISTS (SELECT 1 FROM jobs WHERE id = $4
                                                 AND status IN ('QUEUED', 'SERIALIZING'))""",
                            partition,
                            content_sha256,
                            stale,
                            job_id,
                        )
                else:
                    await conn.execute(
                        """DELETE FROM file_content_claims WHERE partition_name = $1 AND content_sha256 = $2
                           AND expires_at <= now() AND claim_token NOT LIKE $3""",
                        partition,
                        content_sha256,
                        f"{QUEUE_CONTENT_CLAIM_TOKEN_PREFIX}%",
                    )
                # A claim's release (a settle, a cancel, a supersede) doesn't
                # take the advisory lock: the claim that refused the insert can
                # be gone by the read after it. Insert again then, rather than
                # answer "reserved" without a row.
                while True:
                    claimed = await conn.fetchval(
                        """
                        INSERT INTO file_content_claims (partition_name, content_sha256, file_id, claim_token)
                        VALUES ($1, $2, $3, $4)
                        ON CONFLICT (partition_name, content_sha256) DO NOTHING
                        RETURNING file_id
                        """,
                        partition,
                        content_sha256,
                        file_id,
                        claim_token,
                    )
                    if claimed is not None:
                        return None
                    holder = await conn.fetchrow(
                        """
                        SELECT file_id, claim_token FROM file_content_claims
                        WHERE partition_name = $1 AND content_sha256 = $2
                        """,
                        partition,
                        content_sha256,
                    )
                    if holder is not None:
                        if (
                            claim_token.startswith(QUEUE_CONTENT_CLAIM_TOKEN_PREFIX)
                            and holder["claim_token"] == claim_token
                            and holder["file_id"] == file_id
                        ):
                            # Enqueue compares the complete submission under its job lock.
                            return None
                        return holder["file_id"]

    async def get_recoverable_content_sha256_claim(
        self,
        *,
        partition: str,
        content_sha256: str,
    ) -> ContentClaimLease | None:
        row = await self.pool.fetchrow(
            """
            SELECT file_id, partition_name, content_sha256, claim_token, expires_at
            FROM file_content_claims
            WHERE partition_name = $1 AND content_sha256 = $2
              AND claim_token LIKE $3
              AND expires_at <= NOW() + interval '23 hours 59 minutes'
            """,
            partition,
            content_sha256,
            f"{INDEXING_CONTENT_CLAIM_TOKEN_PREFIX}%",
        )
        if row is None:
            return None
        return ContentClaimLease(
            file_id=row["file_id"],
            partition=row["partition_name"],
            content_sha256=row["content_sha256"],
            claim_token=row["claim_token"],
            expires_at=row["expires_at"],
        )

    async def release_recoverable_content_sha256_claim(self, lease: ContentClaimLease) -> bool:
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtext($1), hashtext($2))",
                    lease.partition,
                    lease.content_sha256,
                )
                result = await conn.execute(
                    """
                    DELETE FROM file_content_claims
                    WHERE partition_name = $1 AND content_sha256 = $2
                      AND file_id = $3 AND claim_token = $4
                      AND expires_at = $5
                      AND claim_token LIKE $6
                      AND expires_at <= NOW() + interval '23 hours 59 minutes'
                    """,
                    lease.partition,
                    lease.content_sha256,
                    lease.file_id,
                    lease.claim_token,
                    lease.expires_at,
                    f"{INDEXING_CONTENT_CLAIM_TOKEN_PREFIX}%",
                )
                return result.endswith(" 1")

    async def renew_content_sha256_claim(
        self,
        *,
        file_id: str,
        partition: str,
        content_sha256: str,
        claim_token: str,
    ) -> bool:
        result = await self.pool.execute(
            """
            UPDATE file_content_claims
            SET expires_at = NOW() + interval '24 hours'
            WHERE partition_name = $1 AND content_sha256 = $2
              AND file_id = $3 AND claim_token = $4
            """,
            partition,
            content_sha256,
            file_id,
            claim_token,
        )
        return result.endswith(" 1")

    async def release_content_sha256_claim(
        self,
        *,
        file_id: str,
        partition: str,
        content_sha256: str,
        claim_token: str,
        _connection: asyncpg.Connection | None = None,
    ) -> None:
        async with nullcontext(_connection) if _connection is not None else self.pool.acquire() as conn:
            async with conn.transaction(isolation="read_committed"):
                if claim_token.startswith(QUEUE_CONTENT_CLAIM_TOKEN_PREFIX):
                    # Wait for an uncertain COMMIT before undoing admission.
                    # A retry may also have accepted this same job meanwhile.
                    job_id = claim_token.removeprefix(QUEUE_CONTENT_CLAIM_TOKEN_PREFIX)
                    await lock_enqueue_on(conn, job_id)
                    if await conn.fetchval(
                        """
                        SELECT 1 FROM jobs WHERE id = $1 AND partition = $2 AND file_id = $3
                          AND lane IS NOT NULL AND status IN ('QUEUED', 'SERIALIZING')
                          AND payload -> 'metadata' ->> 'content_sha256' = $4
                        """,
                        job_id,
                        partition,
                        file_id,
                        content_sha256,
                    ):
                        return
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtext($1), hashtext($2))",
                    partition,
                    content_sha256,
                )
                await conn.execute(
                    """
                    DELETE FROM file_content_claims
                    WHERE partition_name = $1 AND content_sha256 = $2
                      AND file_id = $3 AND claim_token = $4
                    """,
                    partition,
                    content_sha256,
                    file_id,
                    claim_token,
                )

    # ── Legacy method names used by the Phase 7C shim ────────────────
    # These are NOT on the ABC. Phase 8 orchestrators must not depend on
    # them — they exist solely so the shim can keep every legacy caller
    # working unchanged until Phase 9 deletes the actor. Mark TODO so they
    # are easy to grep for and remove later.

    async def add_file_to_partition(  # noqa: PLR0913 — legacy signature pinned
        self,
        file_id: str,
        partition: str,
        file_metadata: dict | None = None,
        user_id: int | None = None,
        relationship_id: str | None = None,
        parent_id: str | None = None,
        indexation_config: dict | None = None,
        indexed_at: datetime | None = None,
        require_existing_partition: bool = False,
        content_sha256: str | None = None,
        independently_indexed: bool = True,
        chunk_count: int | None = None,
        embedder_fingerprint: Mapping[str, str | None] | None = None,
        quota_reservation_id: str | None = None,
        recheck_quota_if_slot_gone: bool = False,
        fence_holder_id: str | None = None,
        queue_attempt: int | None = None,
        queue_owner: str | None = None,
        queue_workspace_ids: Sequence[str] | None = None,
        queue_topic_tags: Sequence[str] | None = None,
    ) -> bool:
        """TODO(phase-9): remove. Mirror of legacy ``add_file_to_partition``.

        Creates the partition row on first use (legacy behaviour). Returns
        ``False`` if a row with the same (file_id, partition) already exists.

        ``quota_reservation_id`` names the file slot the uploader reserved at
        admission (#664). The insert consumes it in the same transaction, so
        ``users.file_count`` is not bumped twice. With no such reservation
        (none was taken, or it was already released) the count is bumped here
        instead, so it keeps matching the files either way.

        ``queue_workspace_ids`` (a queue insert): the workspaces the job's
        attachment is for, recorded on the job in this transaction by the rows
        they name now (``jobs.workspace_attachment``, #1645).

        ``queue_topic_tags`` (a queue commit): the file's topic tags, replaced
        in this transaction, so a committed file always has them: a later
        attempt of a committed job doesn't parse the file again, and has none
        to write (#1635). ``None`` leaves the file's tags as they are.

        ``recheck_quota_if_slot_gone`` is for a caller that passes an id only
        when it really took a slot (a copy). If that slot is gone (the orphan
        sweep released it), the file is counted only if the quota still has
        room, and refused with ``FILE_QUOTA_EXCEEDED`` otherwise, rolling the
        insert back. An upload task passes its task id whether or not a slot
        was taken, so it leaves this off.

        ``indexed_at`` pins the indexation timestamp so it matches the Milvus
        chunks; when ``None`` the ``files.indexed_at`` server default applies.

        ``embedder_fingerprint`` is the config the file's vectors were built
        with; the file is refused if the partition's embedder no longer matches
        it (see ``_refuse_if_embedder_changed``).

        ``fence_holder_id`` is the holder of the file's fence (#1430), for an
        operation that took one. The insert then refuses with
        :class:`FileFenceLostError` unless that holder still holds it, checked
        in the same transaction. ``None`` writes without the check.

        ``queue_attempt`` and ``queue_owner`` make it a queue attempt's commit
        (``fence_holder_id`` is then the job id): the job must still carry that
        fencing token and no cancel, or :class:`FileFenceLostError`, and the
        row records the job in ``indexed_by_job`` so a retried attempt can
        recognise a commit its job already made (IDX_03B_SPEC R8).

        A failure to get a connection or to BEGIN raises
        :class:`CatalogWriteNotStartedError`: a caller can then tell that
        nothing was written from a connection lost at the COMMIT.
        """
        queued = _queue_attempt_args(fence_holder_id, queue_attempt, queue_owner)
        async with _BeforeTheWrite(self.pool.acquire()) as conn:
            async with _BeforeTheWrite(conn.transaction()):
                if fence_holder_id is not None:
                    await _require_file_fence(conn, partition, file_id, fence_holder_id)
                if queued:
                    # The job's users before its row, as every queue write
                    # takes them: the commit counts the file on its uploader
                    # when no slot was reserved (an admin, no quota), and
                    # holding the row while waiting on that user could close a
                    # cycle with a delete through a worker's heartbeat.
                    await lock_job_users_on(conn, fence_holder_id)
                    await _require_live_queue_attempt(
                        conn, partition, file_id, fence_holder_id, queue_attempt, queue_owner
                    )
                existing = await conn.fetchval(
                    "SELECT 1 FROM files WHERE file_id = $1 AND partition_name = $2",
                    file_id,
                    partition,
                )
                if existing:
                    return False

                created = None
                if require_existing_partition:
                    partition_exists = await conn.fetchval(
                        "SELECT 1 FROM partitions WHERE partition = $1",
                        partition,
                    )
                    if not partition_exists:
                        return False
                else:
                    if is_reserved_partition_name(partition):
                        raise ValidationError(
                            f"Partition name '{partition}' is reserved.",
                            status_code=400,
                            code="RESERVED_PARTITION_NAME",
                        )
                    # Auto-create partition + first-owner membership when missing —
                    # legacy side-effect documented in the phase-7 spec.
                    created = await conn.fetchval(
                        """
                        INSERT INTO partitions (partition, created_at)
                        VALUES ($1, clock_timestamp())
                        ON CONFLICT (partition) DO NOTHING
                        RETURNING 1
                        """,
                        partition,
                    )
                if created and user_id is None:
                    raise ValueError("Cannot auto-create a partition without a user_id")
                if created and user_id is not None:
                    await conn.execute(
                        """
                        INSERT INTO partition_memberships (partition_name, user_id, role, added_at)
                        VALUES ($1, $2, 'owner', NOW())
                        ON CONFLICT (partition_name, user_id) DO NOTHING
                        """,
                        partition,
                        user_id,
                    )
                if embedder_fingerprint is not None:
                    await _refuse_if_embedder_changed(conn, partition, embedder_fingerprint)

                columns = [
                    "file_id",
                    "partition_name",
                    "file_metadata",
                    "indexation_config",
                    "created_by",
                    "relationship_id",
                    "parent_id",
                    "content_sha256",
                    "independently_indexed",
                    "chunk_count",
                ]
                values: list[Any] = [
                    file_id,
                    partition,
                    file_metadata or {},
                    indexation_config,
                    user_id,
                    relationship_id,
                    parent_id,
                    content_sha256,
                    independently_indexed,
                    chunk_count,
                ]
                # Omit indexed_at to let the server default fire (legacy path).
                if indexed_at is not None:
                    columns.append("indexed_at")
                    values.append(indexed_at)
                if queued:
                    columns.append("indexed_by_job")
                    values.append(fence_holder_id)
                # file_metadata is JSON, indexation_config is JSONB; the rest bind directly.
                casts = {"file_metadata": "::json", "indexation_config": "::jsonb"}
                placeholders = ", ".join(f"${i}{casts.get(col, '')}" for i, col in enumerate(columns, start=1))
                # The check above can miss a row another writer commits meanwhile
                # (a copy holds no fence with FILE_FENCES=ray): that row refuses
                # this one as the check would have. Any other conflict still raises.
                inserted = await conn.execute(
                    f"INSERT INTO files ({', '.join(columns)}) VALUES ({placeholders}) "
                    "ON CONFLICT ON CONSTRAINT uix_file_id_partition DO NOTHING",
                    *values,
                )
                if inserted == "INSERT 0 0":
                    return False
                if user_id is not None:
                    consumed = quota_reservation_id is not None and await conn.fetchval(
                        "DELETE FROM file_quota_reservations WHERE id = $1 AND user_id = $2 RETURNING 1",
                        quota_reservation_id,
                        user_id,
                    )
                    if not consumed and recheck_quota_if_slot_gone and quota_reservation_id is not None:
                        counted = await conn.fetchval(
                            """
                            UPDATE users
                               SET file_count = file_count + 1
                             WHERE id = $1
                               AND (is_admin
                                    OR COALESCE(file_quota, $2::int) < 0
                                    OR file_count < COALESCE(file_quota, $2::int))
                            RETURNING 1
                            """,
                            user_id,
                            self._default_file_quota,
                        )
                        if not counted:
                            raise OpenRAGError(
                                "File quota exceeded. Delete a file or ask an administrator to raise your quota.",
                                code="FILE_QUOTA_EXCEEDED",
                                status_code=403,
                            )
                    elif not consumed:
                        await conn.execute(
                            "UPDATE users SET file_count = file_count + 1 WHERE id = $1",
                            user_id,
                        )
                if queued:
                    await _record_degraded_stages(conn, fence_holder_id, file_metadata)
                    await _record_workspace_attachment(conn, fence_holder_id, partition, queue_workspace_ids)
                    if queue_topic_tags is not None:
                        await replace_topic_tags_on(conn, file_id, partition, queue_topic_tags)
                return True

    async def get_indexed_by_job(self, file_id: str, partition: str) -> str | None:
        return await self.pool.fetchval(
            "SELECT indexed_by_job FROM files WHERE file_id = $1 AND partition_name = $2",
            file_id,
            partition,
        )

    async def mark_file_independently_indexed(
        self, file_id: str, partition: str, *, queue_attempt: tuple[str, int, str] | None = None
    ) -> bool:
        """Protect an indexed file when requested workspace attachment fails.

        ``queue_attempt`` (``(job_id, attempt, lease_owner)``): refused with
        ``FileFenceLostError``, changing nothing, unless that attempt still
        holds the file's fence and the job's token, in this transaction.
        """
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                await _require_queue_attempt_after_commit(conn, partition, file_id, queue_attempt)
                result = await conn.execute(
                    """
                    UPDATE files
                    SET independently_indexed = TRUE,
                        workspace_cleanup_state = 'NONE',
                        workspace_cleanup_claimed = FALSE,
                        workspace_cleanup_claimed_at = NULL
                    WHERE file_id = $1 AND partition_name = $2
                      AND workspace_cleanup_state IN ('NONE', 'CLAIMED')
                    """,
                    file_id,
                    partition,
                )
        return int(result.split()[-1]) > 0

    async def finalize_file_workspace_ownership(
        self,
        file_id: str,
        partition: str,
        workspace_ids: list[str],
        *,
        queue_attempt: tuple[str, int, str] | None = None,
    ) -> bool:
        """``queue_attempt``: as :meth:`mark_file_independently_indexed`.

        A queue job's workspaces are the rows its commit recorded
        (``jobs.workspace_attachment``, #1645), not whatever row has that id
        now: a workspace deleted with ``keep_files`` and recreated under the
        same id must not hand the file back to workspace ownership.
        """
        if not workspace_ids:
            return False
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                await _require_queue_attempt_after_commit(conn, partition, file_id, queue_attempt)
                # Serialize with workspace deletion, then use a fresh snapshot
                # to recheck membership after waiting for the file row lock.
                await conn.fetchrow(
                    "SELECT id FROM files WHERE file_id = $1 AND partition_name = $2 FOR UPDATE",
                    file_id,
                    partition,
                )
                row = await conn.fetchrow(
                    """
                    UPDATE files f SET independently_indexed = FALSE
                    WHERE f.file_id = $1 AND f.partition_name = $2
                      AND f.workspace_cleanup_state = 'NONE'
                      AND NOT EXISTS (
                          SELECT 1 FROM unnest($3::text[]) AS requested(workspace_id)
                          WHERE NOT EXISTS (
                              SELECT 1 FROM workspace_files wf
                              JOIN workspaces w ON w.id = wf.workspace_id
                              WHERE wf.file_id = f.id
                                AND w.workspace_id = requested.workspace_id
                                AND w.partition_name = f.partition_name
                                AND (
                                    $4::text IS NULL
                                    OR NOT EXISTS (
                                        SELECT 1 FROM jobs j
                                        WHERE j.id = $4 AND jsonb_exists(j.workspace_attachment, requested.workspace_id)
                                    )
                                    OR w.id = (
                                        SELECT (j.workspace_attachment -> requested.workspace_id ->> 'pk')::int
                                        FROM jobs j WHERE j.id = $4
                                    )
                                )
                          )
                      )
                    RETURNING f.id
                    """,
                    file_id,
                    partition,
                    workspace_ids,
                    queue_attempt[0] if queue_attempt is not None else None,
                )
                return row is not None

    async def remove_file_from_partition(self, file_id: str, partition: str) -> bool:
        """TODO(phase-9): remove. Mirror of legacy ``remove_file_from_partition``.

        Cancels the file's queue jobs in the same transaction (#1604).

        ``False``, with nothing changed, when the partition doesn't exist: a
        file row can't outlive its partition, and with nothing locked, a
        partition recreated meanwhile could have a new file of that id, which
        the delete would remove. Once locked, the partition stays until the
        transaction ends.
        """
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                if not await lock_file_for_delete_on(conn, partition=partition, file_id=file_id):
                    return False
                await cancel_queue_jobs_on(conn, partition=partition, file_id=file_id)
                row = await conn.fetchrow(
                    """
                    DELETE FROM files
                    WHERE file_id = $1 AND partition_name = $2
                    RETURNING created_by
                    """,
                    file_id,
                    partition,
                )
                deleted_rows = [row] if row is not None else []
                counters_adjusted = await decrement_file_counts(conn, deleted_rows)
                logger.bind(
                    operation="remove_file_from_partition",
                    deleted_rows=len(deleted_rows),
                    counters_adjusted=counters_adjusted,
                ).debug("Catalog file deletion accounted")
                return row is not None

    async def update_file_metadata_in_db(
        self,
        file_id: str,
        partition: str,
        metadata_patch: dict,
    ) -> bool:
        """TODO(phase-9): remove. Merges ``file_metadata`` + syncs structured columns.

        Mirrors the legacy behaviour: when the metadata patch contains
        ``relationship_id`` or ``parent_id`` keys, the dedicated columns are
        rewritten too so the JSON never diverges from the structured fields.
        """
        metadata_patch = {key: value for key, value in metadata_patch.items() if key != "degraded_stages"}
        rel_id = metadata_patch.get("relationship_id") if "relationship_id" in metadata_patch else None
        parent_id = metadata_patch.get("parent_id") if "parent_id" in metadata_patch else None
        sets = ["file_metadata = (COALESCE(file_metadata::jsonb, '{}'::jsonb) || $1::jsonb)::json"]
        params: list[Any] = [metadata_patch]
        if "relationship_id" in metadata_patch:
            params.append(rel_id)
            sets.append(f"relationship_id = ${len(params)}")
        if "parent_id" in metadata_patch:
            params.append(parent_id)
            sets.append(f"parent_id = ${len(params)}")
        params.extend([file_id, partition])
        result = await self.pool.execute(
            f"""
            UPDATE files SET {", ".join(sets)}
            WHERE file_id = ${len(params) - 1} AND partition_name = ${len(params)}
            """,
            *params,
        )
        return result.endswith(" 1")

    _UNSET = object()

    async def update_file_in_partition(
        self,
        file_id: str,
        partition: str,
        file_metadata: dict | None = None,
        relationship_id: object = _UNSET,
        parent_id: object = _UNSET,
        indexation_config: object = _UNSET,
        indexed_at: datetime | None = None,
        content_sha256: object = _UNSET,
        chunk_count: object = _UNSET,
        embedder_fingerprint: Mapping[str, str | None] | None = None,
        fence_holder_id: str | None = None,
        queue_attempt: int | None = None,
        queue_owner: str | None = None,
        queue_topic_tags: Sequence[str] | None = None,
    ) -> bool:
        """TODO(phase-9): remove. PUT-style in-place update.

        Preserves the underlying ``files.id`` so workspace FK rows stay
        valid. Pass ``relationship_id=None`` / ``parent_id=None``
        explicitly to clear; omit the kwarg to leave the column alone.

        ``indexed_at`` refreshes the indexation timestamp on re-index so it
        matches the freshly re-upserted Milvus chunks; ``None`` leaves it.

        ``embedder_fingerprint`` refuses the update the way it refuses
        ``add_file_to_partition``'s insert, and ``fence_holder_id`` checks the
        file's fence the same way, as ``queue_attempt`` and ``queue_owner``
        check a queue attempt's fencing token and record ``indexed_by_job``.
        ``queue_topic_tags`` are written with the commit, as the insert's are.
        """
        queued = _queue_attempt_args(fence_holder_id, queue_attempt, queue_owner)
        sets: list[str] = []
        params: list[Any] = []
        if file_metadata is not None:
            params.append(file_metadata)
            sets.append(f"file_metadata = ${len(params)}::json")
        if relationship_id is not self._UNSET:
            params.append(relationship_id)
            sets.append(f"relationship_id = ${len(params)}")
        if parent_id is not self._UNSET:
            params.append(parent_id)
            sets.append(f"parent_id = ${len(params)}")
        if indexation_config is not self._UNSET:
            params.append(indexation_config)
            sets.append(f"indexation_config = ${len(params)}::jsonb")
        if indexed_at is not None:
            params.append(indexed_at)
            sets.append(f"indexed_at = ${len(params)}")
        if content_sha256 is not self._UNSET:
            params.append(content_sha256)
            sets.append(f"content_sha256 = ${len(params)}")
        if chunk_count is not self._UNSET:
            params.append(chunk_count)
            sets.append(f"chunk_count = ${len(params)}")
        if queued:
            # A queue commit records its job even with nothing else to write:
            # ``indexed_by_job`` is what makes the job committed (I8, R8).
            params.append(fence_holder_id)
            sets.append(f"indexed_by_job = ${len(params)}")
        if not sets:
            # Match legacy: report whether the row exists at all. A holder that
            # lost the fence is refused here too, as it would be with fields.
            if fence_holder_id is not None:
                async with self.pool.acquire() as conn, conn.transaction():
                    await _require_file_fence(conn, partition, file_id, fence_holder_id)
            return await self.file_exists_in_partition(file_id, partition)
        params.extend([file_id, partition])
        sql = f"""
            UPDATE files SET {", ".join(sets)}
            WHERE file_id = ${len(params) - 1} AND partition_name = ${len(params)}
            """
        if embedder_fingerprint is None and fence_holder_id is None:
            result = await self.pool.execute(sql, *params)
        else:
            async with self.pool.acquire() as conn:
                async with conn.transaction():
                    if fence_holder_id is not None:
                        await _require_file_fence(conn, partition, file_id, fence_holder_id)
                    if queued:
                        # The job's users before its row, as the insert commit
                        # and every other queue write take them: an account
                        # delete of the file's owner holds that user, nulls the
                        # file's ``created_by`` and then waits on the job row,
                        # while this commit, holding the row, would wait on
                        # the file's row (review of #1560).
                        await lock_job_users_on(conn, fence_holder_id)
                        await _require_live_queue_attempt(
                            conn, partition, file_id, fence_holder_id, queue_attempt, queue_owner
                        )
                    if embedder_fingerprint is not None:
                        await _refuse_if_embedder_changed(conn, partition, embedder_fingerprint)
                    result = await conn.execute(sql, *params)
                    if queued and result.endswith(" 1"):
                        await _record_degraded_stages(conn, fence_holder_id, file_metadata)
                        if queue_topic_tags is not None:
                            await replace_topic_tags_on(conn, file_id, partition, queue_topic_tags)
        return result.endswith(" 1")

    async def list_partition_files(
        self,
        partition: str,
        limit: int | None = None,
        degraded_stage: str | None = None,
    ) -> dict:
        """TODO(phase-9): remove. Returns ``{"files": [...]}`` shape used by routers."""
        sql = "SELECT * FROM files WHERE partition_name = $1"
        params: list[Any] = [partition]
        if degraded_stage is not None:
            params.append(degraded_stage)
            sql += f" AND COALESCE(file_metadata::jsonb -> 'degraded_stages', '[]'::jsonb) ? ${len(params)}"
        if limit is not None:
            params.append(limit)
            sql += f" LIMIT ${len(params)}"
        rows = await self.pool.fetch(sql, *params)
        if not rows:
            return {}
        return {"files": [self._row_to_dict(r) for r in rows]}

    async def list_file_embedders(self, partition: str) -> list[dict]:
        rows = await self.pool.fetch(
            """
            SELECT file_id,
                   indexation_config->>'embedder_model_name'   AS embedder_model_name,
                   indexation_config->>'embedder_vector_field' AS embedder_vector_field
            FROM files
            WHERE partition_name = $1
            ORDER BY file_id
            """,
            partition,
        )
        return [dict(r) for r in rows]

    async def record_file_embedder(self, file_id: str, partition: str, provenance: dict) -> bool:
        result = await self.pool.execute(
            """
            UPDATE files
            SET indexation_config = COALESCE(indexation_config, '{}'::jsonb) || $3::jsonb
            WHERE file_id = $1 AND partition_name = $2
            """,
            file_id,
            partition,
            provenance,
        )
        return result.split()[-1] != "0"

    async def count_files_by_embedder(self, partition: str) -> list[dict]:
        """How many files in *partition* were indexed with each embedder.

        One aggregate over ``files.indexation_config``, the per-file snapshot
        the indexing run already writes. Files indexed before provenance
        existed have no keys there and come back as ``None`` — unknown, not
        assumed to match the partition's current setting.

        Ordered most-files-first, so a drifted remainder reads as the exception.
        """
        rows = await self.pool.fetch(
            """
            SELECT indexation_config->>'embedder'             AS embedder,
                   indexation_config->>'embedder_model_name'  AS model_name,
                   (indexation_config->>'embedder_dimension')::int AS dimension,
                   indexation_config->>'embedder_vector_field' AS vector_field,
                   COUNT(*)::int                              AS file_count
            FROM files
            WHERE partition_name = $1
            GROUP BY 1, 2, 3, 4
            ORDER BY file_count DESC, embedder NULLS LAST
            """,
            partition,
        )
        return [
            {
                "embedder": r["embedder"],
                "model_name": r["model_name"],
                "dimension": r["dimension"],
                "vector_field": r["vector_field"],
                "file_count": r["file_count"],
            }
            for r in rows
        ]

    async def get_files_by_relationship(
        self,
        partition: str,
        relationship_id: str,
    ) -> list[dict]:
        """TODO(phase-9): remove."""
        rows = await self.pool.fetch(
            "SELECT * FROM files WHERE partition_name = $1 AND relationship_id = $2",
            partition,
            relationship_id,
        )
        return [self._row_to_dict(r) for r in rows]

    async def get_file_ids_by_relationship(
        self,
        partition: str,
        relationship_id: str,
    ) -> list[str]:
        """TODO(phase-9): remove."""
        rows = await self.pool.fetch(
            "SELECT file_id FROM files WHERE partition_name = $1 AND relationship_id = $2",
            partition,
            relationship_id,
        )
        return [r["file_id"] for r in rows]

    async def get_file_ancestors(
        self,
        partition: str,
        file_id: str,
        max_ancestor_depth: int | None = None,
    ) -> list[dict]:
        """TODO(phase-9): remove. Recursive CTE walking ``parent_id`` upward.

        Returns a list ordered from root → self (depth DESC). When
        ``max_ancestor_depth`` is given, the recursion stops once the
        accumulated depth meets the cap. The cap is additionally clamped
        at ``retriever.max_ancestor_depth_cap`` (operator-tunable, default
        1000) so a self-referential or cyclic ``parent_id`` chain can't
        loop indefinitely.
        """
        from core.config import load_config

        hard_cap = int(load_config().retriever.max_ancestor_depth_cap)
        effective_cap = hard_cap
        if max_ancestor_depth is not None:
            effective_cap = min(max_ancestor_depth, hard_cap)
        params: list[Any] = [file_id, partition, effective_cap]
        depth_filter = f"AND a.depth < ${len(params)}"
        rows = await self.pool.fetch(
            f"""
            WITH RECURSIVE ancestors AS (
                SELECT id, file_id, partition_name, parent_id, file_metadata,
                       relationship_id, 0 AS depth
                FROM files
                WHERE file_id = $1 AND partition_name = $2
                  AND relationship_id IS NOT NULL
                UNION ALL
                SELECT f.id, f.file_id, f.partition_name, f.parent_id,
                       f.file_metadata, f.relationship_id, a.depth + 1
                FROM files f
                INNER JOIN ancestors a
                  ON f.file_id = a.parent_id
                 AND f.partition_name = a.partition_name
                 AND f.relationship_id IS NOT NULL
                 {depth_filter}
            )
            SELECT * FROM ancestors ORDER BY depth DESC
            """,
            *params,
        )
        out: list[dict] = []
        for r in rows:
            metadata = r["file_metadata"] or {}
            out.append(
                {
                    "file_id": r["file_id"],
                    "partition": r["partition_name"],
                    "parent_id": r["parent_id"],
                    "relationship_id": r["relationship_id"],
                    "depth": r["depth"],
                    **metadata,
                },
            )
        return out

    async def get_ancestor_file_ids(
        self,
        partition: str,
        file_id: str,
        max_ancestor_depth: int | None = None,
    ) -> list[str]:
        """TODO(phase-9): remove."""
        ancestors = await self.get_file_ancestors(partition, file_id, max_ancestor_depth)
        return [a["file_id"] for a in ancestors]

    # ── Row → domain helpers ─────────────────────────────────────────

    @staticmethod
    def _row_to_dict(row: asyncpg.Record) -> dict:
        """Replica of the legacy ``File.to_dict()`` ORM shape.

        The legacy routers consume this exact shape (``partition``,
        ``file_id``, ``relationship_id``, ``parent_id`` plus every metadata
        key flattened in). Used by the shim's pass-through calls.
        """
        metadata = row["file_metadata"] or {}
        indexed_at = row["indexed_at"]
        indexation_config = row.get("indexation_config") if hasattr(row, "get") else None
        return {
            "partition": row["partition_name"],
            "file_id": row["file_id"],
            "relationship_id": row["relationship_id"],
            "parent_id": row["parent_id"],
            **metadata,
            # Just the recorded embedder, not the whole config snapshot: a file
            # list flags rows that disagree with the current setting, it does
            # not need every chunking knob per row. Both the endpoint reference
            # and the model it ran: the reference is a renameable label and the
            # endpoint may since have been repointed or deleted, so the model is
            # the only durable record of which vector space the file is in.
            "embedder": (indexation_config or {}).get("embedder") if isinstance(indexation_config, dict) else None,
            "embedder_model_name": (
                (indexation_config or {}).get("embedder_model_name") if isinstance(indexation_config, dict) else None
            ),
            "content_sha256": row.get("content_sha256"),
            "chunk_count": row.get("chunk_count"),
            # Authoritative system insert time, materialized on the row. Placed
            # after the spread so the column wins over any ``indexed_at`` the
            # copy/restore path copies into file_metadata from chunk metadata
            # (``_file_metadata_from_chunk``). Distinct from the client-supplied
            # ``created_at`` temporal field, which stays in file_metadata.
            "indexed_at": indexed_at.isoformat() if indexed_at else None,
        }

    @staticmethod
    def _row_to_document(row: asyncpg.Record) -> DocumentRecord:
        metadata = dict(row["file_metadata"] or {})
        status_raw = metadata.pop("status", None)
        error_message = metadata.pop("error_message", None)
        filename = metadata.pop("filename", "") or ""
        try:
            status = DocumentStatus(status_raw) if status_raw else DocumentStatus.QUEUED
        except ValueError:
            status = DocumentStatus.QUEUED
        return DocumentRecord(
            id=row["file_id"],
            file_id=row["file_id"],
            filename=filename,
            partition=row["partition_name"],
            metadata=metadata,
            status=status,
            error_message=error_message,
            created_by=row["created_by"],
            relationship_id=row["relationship_id"],
            parent_id=row["parent_id"],
            content_sha256=row.get("content_sha256"),
            chunk_count=row.get("chunk_count"),
            indexation_config=row["indexation_config"],
        )


__all__ = ["PgDocumentRepository"]
