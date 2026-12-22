"""Postgres implementation of :class:`WorkspaceRepository`.

Backs the ``workspaces`` table and the ``workspace_files`` many-to-many
join. The legacy
:class:`components.indexer.vectordb.utils.PartitionFileManager` exposed
ten workspace methods that all map onto this class:
``create_workspace``, ``list_workspaces``, ``get_workspace``,
``delete_workspace``, ``add_files_to_workspace``,
``remove_file_from_workspace``, ``list_workspace_files``,
``get_file_workspaces``, ``get_existing_file_ids``,
``remove_file_from_all_workspaces``.

The join references the canonical ``files.id`` and ``workspaces.id``
integer PKs (not the client-facing ``file_id`` / ``workspace_id`` strings,
neither of which is unique across partitions), so deletion cascades
correctly — when a ``files`` or ``workspaces`` row goes away the
workspace_files entries it backed go with it without any application-side
bookkeeping. Conversely the workspace APIs accept and emit the human
string ids; the repo translates at the boundary, and because
``workspace_id`` is only unique per partition every translation is keyed
on ``(partition, workspace_id)``.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import datetime
from typing import TYPE_CHECKING

from core.models.workspace import Workspace
from core.ports.workspace_repo import WorkspaceRepository
from core.utils.exceptions import PostgresUnavailableError
from services.persistence.document_repo import _require_queue_attempt_after_commit
from services.persistence.errors import session_closed, translates_postgres_errors
from services.persistence.file_count import decrement_file_counts
from services.persistence.queue_cancel import cancel_queue_jobs_on, lock_delete_users_on, lock_file_for_delete_on

CLEANUP_NONE = "NONE"
CLEANUP_CLAIMED = "CLAIMED"
CLEANUP_STARTED = "CLEANUP_STARTED"
CLEANUP_FAILED = "CLEANUP_FAILED"
CLEANUP_FINALIZED = "CLEANUP_FINALIZED"

if TYPE_CHECKING:
    import asyncpg


@translates_postgres_errors
class PgWorkspaceRepository(WorkspaceRepository):
    """asyncpg-backed implementation of :class:`WorkspaceRepository`."""

    def __init__(self, pool_getter: Callable[[], asyncpg.Pool]) -> None:
        self._pool_getter = pool_getter
        self._cleanup_conn = None
        self._cleanup_target = None

    @asynccontextmanager
    async def cleanup_session(self, file_id: str, partition: str):
        # Session locks survive commits, keeping durable state visible while
        # excluding other workers for the entire external deletion operation.
        key = json.dumps([partition, file_id])
        async with self.pool.acquire() as conn:
            acquired = await conn.fetchval("SELECT pg_try_advisory_lock(hashtextextended($1, 0))", key)
            if not acquired:
                yield None
                return
            owned = PgWorkspaceRepository(self._pool_getter)
            owned._cleanup_conn = conn
            owned._cleanup_target = (file_id, partition)
            try:
                yield owned
            finally:
                owned._cleanup_conn = None
                owned._cleanup_target = None
                # A disconnected owner cannot mutate state through a new
                # connection. PostgreSQL releases its lock on disconnect.
                if not session_closed(conn):
                    await conn.execute("SELECT pg_advisory_unlock(hashtextextended($1, 0))", key)

    def _owned_connection(self, file_id: str, partition: str):
        if self._cleanup_conn is None or self._cleanup_target != (file_id, partition):
            raise RuntimeError("Cleanup requires an active owning session")
        if session_closed(self._cleanup_conn):
            # Lost while the cleanup waited on the vector store: asyncpg then
            # raises a bare InterfaceError("connection is closed"), with no
            # connection error behind it to translate.
            raise PostgresUnavailableError("Postgres is unavailable (the cleanup session's connection is closed)")
        return self._cleanup_conn

    @property
    def pool(self) -> asyncpg.Pool:
        return self._pool_getter()

    # ── WorkspaceRepository port methods ─────────────────────────────

    async def create_workspace(self, workspace: Workspace) -> Workspace:
        row = await self.pool.fetchrow(
            """
            INSERT INTO workspaces (workspace_id, partition_name,
                                    created_by, display_name, created_at)
            VALUES ($1, $2, $3, $4, COALESCE($5, NOW()))
            RETURNING *
            """,
            workspace.workspace_id,
            workspace.partition,
            workspace.created_by,
            workspace.display_name,
            workspace.created_at,
        )
        return self._row_to_workspace(row)

    async def get_workspace(self, partition: str, workspace_id: str) -> Workspace | None:
        row = await self.pool.fetchrow(
            "SELECT * FROM workspaces WHERE partition_name = $1 AND workspace_id = $2",
            partition,
            workspace_id,
        )
        return self._row_to_workspace(row) if row else None

    async def find_workspaces(self, workspace_id: str, partitions: list[str] | None) -> list[Workspace]:
        if partitions is None:
            rows = await self.pool.fetch(
                "SELECT * FROM workspaces WHERE workspace_id = $1 ORDER BY partition_name",
                workspace_id,
            )
        elif not partitions:
            return []
        else:
            rows = await self.pool.fetch(
                """
                SELECT * FROM workspaces
                WHERE workspace_id = $1 AND partition_name = ANY($2::text[])
                ORDER BY partition_name
                """,
                workspace_id,
                partitions,
            )
        return [self._row_to_workspace(r) for r in rows]

    async def list_workspaces(self, partition: str) -> list[Workspace]:
        rows = await self.pool.fetch(
            """
            SELECT * FROM workspaces
            WHERE partition_name = $1
            ORDER BY created_at
            """,
            partition,
        )
        return [self._row_to_workspace(r) for r in rows]

    async def delete_workspace(
        self,
        partition: str,
        workspace_id: str,
        *,
        keep_files: bool = False,
        expected_created_at: datetime | None = None,
        expected_created_at_is_null: bool = False,
    ) -> list[str] | None:
        """Delete the workspace and return the orphaned ``file_id`` list.

        Only files uploaded for workspaces, with no independent ownership
        and no remaining workspace reference, are eligible for cleanup. The
        transaction claims every eligible file before removing the workspace;
        attachment refuses claimed files until cleanup succeeds or fails.

        Returning the orphans (rather than auto-deleting them) keeps the
        deletion of the underlying file optional — the legacy router
        loops over the list and calls the indexer's file-delete path so
        the Milvus side is cleaned up too.
        """
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                workspace_pk = await self._workspace_pk(
                    conn,
                    partition,
                    workspace_id,
                    for_update=True,
                    expected_created_at=expected_created_at,
                    expected_created_at_is_null=expected_created_at_is_null,
                )
                if workspace_pk is None:
                    return None if expected_created_at is not None or expected_created_at_is_null else []
                await conn.fetch(
                    """
                    SELECT f.id
                    FROM workspace_files wf
                    JOIN files f ON f.id = wf.file_id
                    WHERE wf.workspace_id = $1
                    ORDER BY f.id
                    FOR UPDATE OF f
                    """,
                    workspace_pk,
                )
                if keep_files:
                    orphan_rows = await conn.fetch(
                        """
                        SELECT f.file_id
                        FROM workspace_files wf
                        JOIN files f ON f.id = wf.file_id
                        WHERE wf.workspace_id = $1
                          AND NOT f.independently_indexed
                          AND wf.file_id NOT IN (
                              SELECT file_id FROM workspace_files
                              WHERE workspace_id <> $1
                          )
                        """,
                        workspace_pk,
                    )
                    await conn.execute(
                        """
                        UPDATE files f
                        SET independently_indexed = TRUE,
                            workspace_cleanup_claimed = FALSE,
                            workspace_cleanup_claimed_at = NULL,
                            workspace_cleanup_started = FALSE,
                            workspace_cleanup_failed = FALSE,
                            workspace_cleanup_state = $2
                        WHERE f.id IN (
                            SELECT wf.file_id
                            FROM workspace_files wf
                            WHERE wf.workspace_id = $1
                              AND NOT EXISTS (
                                  SELECT 1
                                  FROM workspace_files other_wf
                                  WHERE other_wf.file_id = wf.file_id
                                    AND other_wf.workspace_id <> $1
                              )
                        )
                        """,
                        workspace_pk,
                        CLEANUP_NONE,
                    )
                else:
                    orphan_rows = await conn.fetch(
                        """
                        WITH candidates AS (
                            SELECT f.id, f.file_id
                            FROM workspace_files wf
                            JOIN files f ON f.id = wf.file_id
                            WHERE wf.workspace_id = $1
                              AND NOT f.independently_indexed
                              AND (
                                  f.workspace_cleanup_state = $2
                                  OR (
                                      f.workspace_cleanup_state = $3
                                      AND (
                                          f.workspace_cleanup_claimed_at IS NULL
                                          OR f.workspace_cleanup_claimed_at < NOW() - INTERVAL '1 hour'
                                      )
                                  )
                              )
                              AND wf.file_id NOT IN (
                                  SELECT file_id FROM workspace_files
                                  WHERE workspace_id <> $1
                              )
                            FOR UPDATE OF f
                        )
                        UPDATE files f
                        SET workspace_cleanup_claimed = TRUE,
                            workspace_cleanup_claimed_at = NOW(),
                            workspace_cleanup_started = FALSE,
                            workspace_cleanup_failed = FALSE,
                            workspace_cleanup_state = $4
                        FROM candidates
                        WHERE f.id = candidates.id
                        RETURNING candidates.file_id
                        """,
                        workspace_pk,
                        CLEANUP_NONE,
                        CLEANUP_CLAIMED,
                        CLEANUP_CLAIMED,
                    )
                await conn.execute("DELETE FROM workspaces WHERE id = $1", workspace_pk)
        return [r["file_id"] for r in orphan_rows]

    async def add_files_to_workspace(
        self,
        partition: str,
        workspace_id: str,
        file_ids: list[str],
        *,
        expected_created_at: datetime | None = None,
        expected_created_at_is_null: bool = False,
        queue_attempt: tuple[str, int, str] | None = None,
    ) -> list[str] | None:
        """Attach files identified by their string ``file_id`` to a workspace.

        ``queue_attempt`` (``(job_id, attempt, lease_owner)``): a queue
        worker's attachment, refused with ``FileFenceLostError`` unless that
        attempt still holds each file's fence and the job's token, in this
        transaction. An attempt whose lease ran out and was reclaimed can't add
        back a membership removed since. Taken before the workspace, in the
        order the catalog commit locks (partition, fence, job).

        When the job's commit recorded its attachment (``jobs.workspace_attachment``,
        #1645), the file goes to the workspace row the commit recorded for
        ``workspace_id``, not to whatever row has that id now, and the entry is
        marked done in the same transaction. One already done is left alone,
        so a later attempt of the job doesn't add back a link removed since;
        a null primary key or a deleted row resolves nothing, so a workspace
        recreated with the same id doesn't get the file. The job's row is then
        taken ``FOR NO KEY UPDATE``: this updates it, and a job's attachments
        to several workspaces run at once.

        Returns the list of supplied ``file_ids`` that do not exist in
        the workspace's partition — callers surface these to the user as
        "not found". An unknown workspace resolves nothing, so every id
        comes back. Returns ``None`` instead when ``expected_created_at``
        generation is supplied and the workspace no longer matches it (a
        same-ID replacement), so the caller can distinguish a stale
        confirmation from a missing file.
        """
        if not file_ids:
            return []
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                for file_id in sorted(file_ids) if queue_attempt is not None else ():
                    await _require_queue_attempt_after_commit(conn, partition, file_id, queue_attempt, for_update=True)
                recorded = (
                    await conn.fetchval(
                        "SELECT workspace_attachment -> $2::text FROM jobs WHERE id = $1",
                        queue_attempt[0],
                        workspace_id,
                    )
                    if queue_attempt is not None
                    else None
                )
                if recorded is not None:
                    if recorded.get("done"):
                        # This job attached it already: a link removed since stays removed.
                        return []
                    # The row the commit recorded, not one recreated with the same id since.
                    workspace_pk = (
                        await conn.fetchval("SELECT id FROM workspaces WHERE id = $1 FOR KEY SHARE", recorded["pk"])
                        if recorded.get("pk") is not None
                        else None
                    )
                    if workspace_pk is None:
                        return list(file_ids)
                    return await self._attach_files(
                        conn, partition, workspace_pk, file_ids, done=queue_attempt[0], workspace_id=workspace_id
                    )
                # Lock the workspace row before the file rows: ``delete_workspace``
                # takes them in that order, and the ``workspace_files`` insert
                # below would otherwise grab a KEY SHARE on the workspace only
                # after the file locks, deadlocking against a concurrent delete.
                workspace_pk = await self._workspace_pk(
                    conn,
                    partition,
                    workspace_id,
                    for_key_share=True,
                    expected_created_at=expected_created_at,
                    expected_created_at_is_null=expected_created_at_is_null,
                )
                if workspace_pk is None:
                    return None if expected_created_at is not None or expected_created_at_is_null else list(file_ids)
                return await self._attach_files(conn, partition, workspace_pk, file_ids)

    async def _attach_files(
        self,
        conn: asyncpg.Connection,
        partition: str,
        workspace_pk: int,
        file_ids: list[str],
        *,
        done: str | None = None,
        workspace_id: str | None = None,
    ) -> list[str]:
        """Insert the memberships, the workspace row already locked; return the ``file_ids`` not found.

        ``done`` (a job id): mark the job's recorded attachment to ``workspace_id``
        done, in this transaction, once the file is in.
        """
        resolved = await conn.fetch(
            """
            SELECT file_id, id FROM files
            WHERE file_id = ANY($1::text[])
              AND partition_name = $2
              AND (
                  workspace_cleanup_state = $3
                  OR (
                      workspace_cleanup_state = $4
                      AND (
                          workspace_cleanup_claimed_at IS NULL
                          OR workspace_cleanup_claimed_at < NOW() - INTERVAL '1 hour'
                      )
                  )
              )
            ORDER BY id
            FOR UPDATE
                """,
            file_ids,
            partition,
            CLEANUP_NONE,
            CLEANUP_CLAIMED,
        )
        id_map = {r["file_id"]: r["id"] for r in resolved}
        missing = [fid for fid in file_ids if fid not in id_map]
        if id_map:
            # A claim without a recent timestamp is recoverable. The
            # row lock held by the SELECT above makes clearing it
            # serialize with the cleanup worker before attachment.
            await conn.execute(
                """
                UPDATE files
                SET workspace_cleanup_claimed = FALSE,
                    workspace_cleanup_claimed_at = NULL,
                    workspace_cleanup_started = FALSE,
                    workspace_cleanup_failed = FALSE,
                    workspace_cleanup_state = $2
                WHERE id = ANY($1::int[])
                  AND workspace_cleanup_state = $3
                  AND (
                      workspace_cleanup_claimed_at IS NULL
                      OR workspace_cleanup_claimed_at < NOW() - INTERVAL '1 hour'
                  )
                """,
                list(id_map.values()),
                CLEANUP_NONE,
                CLEANUP_CLAIMED,
            )
            # Insert each row separately with ON CONFLICT DO NOTHING.
            # asyncpg has no native bulk-with-conflict; the row count
            # is bounded by file_ids so the loop is fine here.
            for file_pk in id_map.values():
                await conn.execute(
                    """
                    INSERT INTO workspace_files (workspace_id, file_id)
                    VALUES ($1, $2)
                    ON CONFLICT ON CONSTRAINT uix_workspace_file DO NOTHING
                    """,
                    workspace_pk,
                    file_pk,
                )
        if done is not None and not missing:
            await conn.execute(
                """
                UPDATE jobs
                   SET workspace_attachment = jsonb_set(workspace_attachment, ARRAY[$2::text, 'done'], 'true'::jsonb)
                 WHERE id = $1
                """,
                done,
                workspace_id,
            )
        return missing

    async def finalize_claimed_file_cleanup(self, file_id: str, partition: str) -> bool:
        """Delete one claimed orphan and account for its uploader quota.

        Cancels the file's queue jobs in the same transaction (#1604), and
        only when it deletes the file: a cleanup that declines leaves them, and
        what they hold, as they are.
        """
        conn = self._owned_connection(file_id, partition)
        async with conn.transaction():
            if not await lock_file_for_delete_on(conn, partition=partition, file_id=file_id):
                # The partition is gone, and its files with it: nothing locked
                # keeps a recreated partition's file of that id out of the
                # writes below.
                return False
            # The uploader and the users of the file's jobs before its row:
            # the decrement below and the cancel need them, and an account
            # delete takes the user first.
            await lock_delete_users_on(conn, partition=partition, file_id=file_id)
            row = await conn.fetchrow(
                """
                    UPDATE files
                    SET workspace_cleanup_state = $3,
                        workspace_cleanup_claimed = FALSE,
                        workspace_cleanup_claimed_at = NULL,
                        workspace_cleanup_started = FALSE,
                        workspace_cleanup_failed = FALSE
                    WHERE file_id = $1
                      AND partition_name = $2
                      AND workspace_cleanup_state IN ($4, $5)
                    RETURNING id, created_by
                    """,
                file_id,
                partition,
                CLEANUP_FINALIZED,
                CLEANUP_STARTED,
                CLEANUP_FAILED,
            )
            if row is not None:
                await cancel_queue_jobs_on(conn, partition=partition, file_id=file_id)
                await conn.execute(
                    "DELETE FROM files WHERE id = $1 AND workspace_cleanup_state = $2",
                    row["id"],
                    CLEANUP_FINALIZED,
                )
            await decrement_file_counts(conn, [row] if row is not None else [])
            return row is not None

    async def start_claimed_file_cleanup(self, file_id: str, partition: str) -> bool:
        """Prevent a claim from being recovered before vector deletion."""
        row = await self._owned_connection(file_id, partition).fetchrow(
            """
            UPDATE files
            SET workspace_cleanup_started = TRUE,
                workspace_cleanup_claimed_at = NOW(),
                workspace_cleanup_failed = FALSE,
                workspace_cleanup_state = $3
            WHERE file_id = $1
              AND partition_name = $2
              AND workspace_cleanup_state = $4
            RETURNING id
            """,
            file_id,
            partition,
            CLEANUP_STARTED,
            CLEANUP_CLAIMED,
        )
        return row is not None

    async def mark_cleanup_failed(self, file_id: str, partition: str) -> bool:
        """Persist a destructive cleanup failure without allowing attachment."""
        row = await self._owned_connection(file_id, partition).fetchrow(
            """
            UPDATE files
            SET workspace_cleanup_failed = TRUE,
                workspace_cleanup_claimed = TRUE,
                workspace_cleanup_started = TRUE,
                workspace_cleanup_claimed_at = NOW(),
                workspace_cleanup_state = $3
            WHERE file_id = $1
              AND partition_name = $2
              AND workspace_cleanup_state = $4
            RETURNING id
            """,
            file_id,
            partition,
            CLEANUP_FAILED,
            CLEANUP_STARTED,
        )
        return row is not None

    async def claim_failed_file_cleanup(self, file_id: str, partition: str) -> bool:
        """Reclaim failed or abandoned cleanup before restarting deletion."""
        row = await self._owned_connection(file_id, partition).fetchrow(
            """
            UPDATE files
            SET workspace_cleanup_claimed = TRUE,
                workspace_cleanup_claimed_at = NOW(),
                workspace_cleanup_started = TRUE,
                workspace_cleanup_failed = FALSE,
                workspace_cleanup_state = $3
            WHERE file_id = $1
              AND partition_name = $2
              AND workspace_cleanup_state IN ($4, $5)
              AND (
                  workspace_cleanup_state = $4
                  OR (
                      workspace_cleanup_state = $5
                      AND (
                          workspace_cleanup_claimed_at IS NULL
                          OR workspace_cleanup_claimed_at < NOW() - INTERVAL '1 hour'
                      )
                  )
              )
            RETURNING id
            """,
            file_id,
            partition,
            CLEANUP_STARTED,
            CLEANUP_FAILED,
            CLEANUP_STARTED,
        )
        return row is not None

    async def release_claimed_file_cleanup(self, file_id: str, partition: str) -> None:
        """Release a failed cleanup claim so the file can be attached again."""
        await self._owned_connection(file_id, partition).execute(
            """
            UPDATE files
            SET workspace_cleanup_claimed = FALSE,
                workspace_cleanup_claimed_at = NULL,
                workspace_cleanup_started = FALSE,
                workspace_cleanup_failed = FALSE,
                workspace_cleanup_state = $3
            WHERE file_id = $1
              AND partition_name = $2
              AND workspace_cleanup_state = $4
            """,
            file_id,
            partition,
            CLEANUP_NONE,
            CLEANUP_CLAIMED,
        )

    async def remove_file_from_workspace(
        self,
        partition: str,
        workspace_id: str,
        file_id: str,
        *,
        expected_created_at: datetime | None = None,
        expected_created_at_is_null: bool = False,
    ) -> bool | None:
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                workspace_pk = await self._workspace_pk(
                    conn,
                    partition,
                    workspace_id,
                    for_key_share=True,
                    expected_created_at=expected_created_at,
                    expected_created_at_is_null=expected_created_at_is_null,
                )
                if workspace_pk is None:
                    return None if expected_created_at is not None or expected_created_at_is_null else False
                file_pk = await conn.fetchval(
                    """
                    SELECT id FROM files
                    WHERE file_id = $1 AND partition_name = $2
                    """,
                    file_id,
                    partition,
                )
                if file_pk is None:
                    return False
                result = await conn.execute(
                    """
                    DELETE FROM workspace_files
                    WHERE workspace_id = $1 AND file_id = $2
                    """,
                    workspace_pk,
                    file_pk,
                )
        try:
            return int(result.split()[-1]) > 0
        except (ValueError, IndexError):
            return False

    async def list_workspace_files(
        self,
        partition: str,
        workspace_id: str,
        *,
        expected_created_at: datetime | None = None,
        expected_created_at_is_null: bool = False,
    ) -> list[str] | None:
        """Read one workspace's membership, optionally guarding its generation.

        The left joins and workspace timestamp are read in one statement so a
        replacement cannot put its membership under a stale UI cache key.
        """
        rows = await self.pool.fetch(
            """
            SELECT w.created_at, f.file_id
            FROM workspaces w
            LEFT JOIN workspace_files wf ON w.id = wf.workspace_id
            LEFT JOIN files f ON f.id = wf.file_id
            WHERE w.partition_name = $1 AND w.workspace_id = $2
            """,
            partition,
            workspace_id,
        )
        if not rows:
            return None
        actual_created_at = rows[0]["created_at"]
        if expected_created_at_is_null and actual_created_at is not None:
            return None
        if expected_created_at is not None and actual_created_at != expected_created_at:
            return None
        return [r["file_id"] for r in rows if r["file_id"] is not None]

    async def get_file_workspaces(
        self,
        file_id: str,
        partition: str,
    ) -> list[str]:
        """Workspace ids containing ``file_id``, scoped to ``partition``.

        Scoping is necessary because a given ``file_id`` string is unique
        only within a partition — the underlying ``files`` rows are
        distinct PKs across partitions. A workspace can only hold files
        of its own partition, so the returned ids all belong to
        ``partition`` and are unambiguous there.
        """
        rows = await self.pool.fetch(
            """
            SELECT w.workspace_id
            FROM workspace_files wf
            JOIN files f ON f.id = wf.file_id
            JOIN workspaces w ON w.id = wf.workspace_id
            WHERE f.file_id = $1
              AND f.partition_name = $2
              AND w.partition_name = $2
            ORDER BY w.workspace_id
            """,
            file_id,
            partition,
        )
        return [r["workspace_id"] for r in rows]

    async def get_existing_file_ids(
        self,
        partition: str,
        file_ids: list[str],
    ) -> set[str]:
        if not file_ids:
            return set()
        rows = await self.pool.fetch(
            """
            SELECT file_id FROM files
            WHERE file_id = ANY($1::text[]) AND partition_name = $2
            """,
            file_ids,
            partition,
        )
        return {r["file_id"] for r in rows}

    async def get_existing_file_ids_any_partition(self, file_ids: list[str]) -> set[str]:
        """Return the subset of ``file_ids`` that exist in *any* partition.

        Unscoped by design — only for the ``SUPER_ADMIN_MODE`` ``"all"`` wildcard.
        """
        if not file_ids:
            return set()
        rows = await self.pool.fetch(
            """
            SELECT DISTINCT file_id FROM files
            WHERE file_id = ANY($1::text[])
            """,
            file_ids,
        )
        return {r["file_id"] for r in rows}

    async def remove_file_from_all_workspaces(
        self,
        file_id: str,
        partition: str,
    ) -> None:
        """Detach a file from every workspace in its partition.

        Called from the file-delete path so workspace integrity is
        restored before the underlying file row goes away. A no-op when
        the file does not exist in the partition.
        """
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                file_pk = await conn.fetchval(
                    """
                    SELECT id FROM files
                    WHERE file_id = $1 AND partition_name = $2
                    """,
                    file_id,
                    partition,
                )
                if file_pk is None:
                    return
                await conn.execute(
                    """
                    DELETE FROM workspace_files
                    WHERE file_id = $1
                      AND workspace_id IN (
                          SELECT id FROM workspaces
                          WHERE partition_name = $2
                      )
                    """,
                    file_pk,
                    partition,
                )

    # ── Legacy method names used by the Phase 7C shim ────────────────

    async def create_workspace_legacy(
        self,
        workspace_id: str,
        partition: str,
        user_id: int | None,
        display_name: str | None = None,
    ) -> None:
        """TODO(phase-9): remove. Positional-arg mirror of legacy ``create_workspace``."""
        await self.pool.execute(
            """
            INSERT INTO workspaces (workspace_id, partition_name,
                                    created_by, display_name, created_at)
            VALUES ($1, $2, $3, $4, NOW())
            """,
            workspace_id,
            partition,
            user_id,
            display_name,
        )

    async def list_workspaces_dict(self, partition: str) -> list[dict]:
        """TODO(phase-9): remove. Legacy router-facing dict shape."""
        rows = await self.pool.fetch(
            """
            SELECT * FROM workspaces
            WHERE partition_name = $1
            ORDER BY created_at
            """,
            partition,
        )
        return [self._row_to_dict(r) for r in rows]

    async def get_workspace_dict(self, partition: str, workspace_id: str) -> dict | None:
        """TODO(phase-9): remove. Legacy router-facing dict shape."""
        row = await self.pool.fetchrow(
            "SELECT * FROM workspaces WHERE partition_name = $1 AND workspace_id = $2",
            partition,
            workspace_id,
        )
        return self._row_to_dict(row) if row else None

    # ── Helpers ──────────────────────────────────────────────────────

    @staticmethod
    async def _workspace_pk(
        conn: asyncpg.Connection,
        partition: str,
        workspace_id: str,
        *,
        for_update: bool = False,
        for_key_share: bool = False,
        expected_created_at: datetime | None = None,
        expected_created_at_is_null: bool = False,
    ) -> int | None:
        """Translate ``(partition, workspace_id)`` to the ``workspaces.id`` the join table uses.

        ``for_update`` is what deletion takes; ``for_key_share`` is the lock a
        ``workspace_files`` insert acquires through its FK, taken up front so
        every path locks the workspace row before any file row.
        """
        query = "SELECT id FROM workspaces WHERE partition_name = $1 AND workspace_id = $2"
        params: tuple[object, ...] = (partition, workspace_id)
        if expected_created_at_is_null:
            query += " AND created_at IS NULL"
        elif expected_created_at is not None:
            query += " AND created_at = $3"
            params += (expected_created_at,)
        if for_update:
            query += " FOR UPDATE"
        elif for_key_share:
            query += " FOR KEY SHARE"
        return await conn.fetchval(query, *params)

    @staticmethod
    def _row_to_workspace(row: asyncpg.Record) -> Workspace:
        return Workspace(
            workspace_id=row["workspace_id"],
            partition=row["partition_name"],
            display_name=row["display_name"],
            created_by=row["created_by"],
            created_at=row["created_at"],
        )

    @staticmethod
    def _row_to_dict(row: asyncpg.Record) -> dict:
        return {
            "workspace_id": row["workspace_id"],
            "partition_name": row["partition_name"],
            "display_name": row["display_name"],
            "created_by": row["created_by"],
            "created_at": str(row["created_at"]) if row["created_at"] else None,
        }


__all__ = ["PgWorkspaceRepository"]
