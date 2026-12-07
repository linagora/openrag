"""WorkspaceService — workspace CRUD + file association (Phase 8B.2).

Business logic extracted from ``routers/workspaces.py`` and the
workspace slice of the legacy Ray ``vectordb`` shim. The simple
endpoints were already 1:1 repo delegations; the substantive extraction
is :meth:`delete_workspace`, the cross-cutting op that drops the
workspace, then deletes every file orphaned by that removal from *both*
the vector store and the relational catalog (the legacy router looped the Ray vectordb
delete-file call itself).

The thin router keeps the HTTP guards whose exact non-bracketed
``{"detail": ...}`` body must stay identical (409 on duplicate, the
``require_workspace_in_partition`` 404, the unknown/missing-file 404s).

Constructor note: ``collection`` (vector-store collection name) is one
arg beyond the plan's three — the legacy ``delete_file`` read it from
``config.vectordb.collection_name``; the container supplies it from
settings so the service stays Ray/config-free (8H).
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import TYPE_CHECKING, TypeVar

from core.indexing.file_fences import DEFAULT_WAIT_TIMEOUT_SECONDS, FileFences
from core.models.catalog import FileFenceKind
from core.models.workspace import WorkspaceScope
from core.utils.exceptions import AmbiguousWorkspaceError
from core.utils.logging import get_logger

if TYPE_CHECKING:
    from core.ports.document_repo import DocumentRepository
    from core.ports.file_fence_repo import FileFenceRepository
    from core.ports.workspace_repo import WorkspaceRepository
    from core.vector_stores import VectorStore
    from services.storage.originals import OriginalsCleaner

logger = get_logger()

T = TypeVar("T")

# How many orphaned files this process cleans up at a time, across every
# workspace delete. Each holds a pooled connection for its whole deletion, and
# its fence renewals need another from the same pool: unbounded, or bounded per
# delete, concurrent deletes starved the renewals, and those files failed after
# their lease deadline. The slot is taken before the fence, so no lease runs
# while waiting.
_ORPHAN_CLEANUP_CONCURRENCY = 4


class WorkspaceService:
    """Workspace lifecycle, file association and orphan cleanup."""

    def __init__(
        self,
        *,
        workspace_repo: WorkspaceRepository,
        document_repo: DocumentRepository,
        vector_store: VectorStore,
        collection: str,
        file_fence_repo: FileFenceRepository | None = None,
        fence_wait_timeout: float = DEFAULT_WAIT_TIMEOUT_SECONDS,
        originals_cleaner: OriginalsCleaner | None = None,
    ) -> None:
        self._workspace_repo = workspace_repo
        self._document_repo = document_repo
        self._vector_store = vector_store
        self._collection = collection
        # A repository only with ``FILE_FENCES=postgres`` (#1430).
        self._file_fences = FileFences(file_fence_repo, wait_timeout=fence_wait_timeout)
        # Deletes an orphaned file's uploaded original; ``None`` keeps it.
        self._originals_cleaner = originals_cleaner
        # One service per process (di.container), so this bounds every delete together.
        self._orphan_cleanup_slots = asyncio.Semaphore(_ORPHAN_CLEANUP_CONCURRENCY)

    # ------------------------------------------------------------------
    # CRUD / lookups (thin repo delegations)
    # ------------------------------------------------------------------

    async def get_workspace(self, partition: str, workspace_id: str) -> dict | None:
        return await self._workspace_repo.get_workspace_dict(partition, workspace_id)

    async def list_workspaces(self, partition: str) -> list[dict]:
        return await self._workspace_repo.list_workspaces_dict(partition)

    async def create_workspace(
        self,
        workspace_id: str,
        partition: str,
        user_id: int | None = None,
        display_name: str | None = None,
    ) -> None:
        """Create a workspace.

        The 409-on-exists guard lives in the thin router (byte-identical
        non-bracketed body); this is the plain repo create.
        """
        await self._workspace_repo.create_workspace_legacy(
            workspace_id,
            partition,
            user_id,
            display_name,
        )

    async def get_existing_file_ids(self, partition: str, file_ids: list[str]) -> list[str]:
        return list(await self._workspace_repo.get_existing_file_ids(partition, file_ids))

    async def get_existing_file_ids_any_partition(self, file_ids: list[str]) -> list[str]:
        return list(await self._workspace_repo.get_existing_file_ids_any_partition(file_ids))

    async def add_files(
        self,
        partition: str,
        workspace_id: str,
        file_ids: list[str],
        *,
        expected_created_at: datetime | None = None,
        expected_created_at_is_null: bool = False,
    ) -> list[str] | None:
        """Associate files; returns any file_ids that were not found.

        Returns ``None`` when the supplied generation no longer matches the
        workspace (a same-ID replacement was confirmed against a stale picker).
        """
        return await self._workspace_repo.add_files_to_workspace(
            partition,
            workspace_id,
            file_ids,
            expected_created_at=expected_created_at,
            expected_created_at_is_null=expected_created_at_is_null,
        )

    async def remove_file(
        self,
        partition: str,
        workspace_id: str,
        file_id: str,
        *,
        expected_created_at: datetime | None = None,
        expected_created_at_is_null: bool = False,
    ) -> bool | None:
        return await self._workspace_repo.remove_file_from_workspace(
            partition,
            workspace_id,
            file_id,
            expected_created_at=expected_created_at,
            expected_created_at_is_null=expected_created_at_is_null,
        )

    async def list_files(
        self,
        partition: str,
        workspace_id: str,
        *,
        expected_created_at: datetime | None = None,
        expected_created_at_is_null: bool = False,
    ) -> list[str] | None:
        return await self._workspace_repo.list_workspace_files(
            partition,
            workspace_id,
            expected_created_at=expected_created_at,
            expected_created_at_is_null=expected_created_at_is_null,
        )

    async def get_file_workspaces(self, file_id: str, partition: str) -> list[str]:
        return await self._workspace_repo.get_file_workspaces(file_id, partition)

    # ------------------------------------------------------------------
    # Search-scope resolution (single source of truth for workspace-scoped
    # search / chat — issue #706)
    # ------------------------------------------------------------------

    async def resolve_scope(self, workspace_id: str, allowed_partitions: list[str]) -> WorkspaceScope | None:
        """Resolve ``workspace_id`` to its owning partition and file allowlist.

        Returns ``None`` when the workspace does not exist *or* exists only in
        partitions outside ``allowed_partitions`` — the two cases are
        intentionally indistinguishable to the caller so a workspace living
        in another tenant's partition is never revealed to exist. ``"all"``
        in ``allowed_partitions`` (the ``openrag-all`` / multi-partition
        sentinel) accepts a workspace from any partition, matching how
        partition access is resolved elsewhere.

        ``workspace_id`` is only unique per partition. The lookup is
        restricted to the partitions the caller may search, so a same-named
        workspace elsewhere never gets in the way; if several of *those*
        partitions own one, the request cannot be scoped and
        :class:`AmbiguousWorkspaceError` asks the caller to name a single
        partition rather than silently picking one.

        The returned ``file_ids`` may be empty — a workspace with no files
        yet is valid and must scope the search to zero results, not fall
        back to the full partition.
        """
        partitions = None if "all" in allowed_partitions else list(allowed_partitions)
        matches = await self._workspace_repo.find_workspaces(workspace_id, partitions)
        if not matches:
            return None
        if len(matches) > 1:
            raise AmbiguousWorkspaceError(workspace_id, sorted(ws.partition for ws in matches))
        partition = matches[0].partition
        file_ids = await self._workspace_repo.list_workspace_files(partition, workspace_id)
        if file_ids is None:
            # The workspace may have been deleted after ``find_workspaces``.
            # Do not treat that race as a valid, empty workspace scope.
            return None
        return WorkspaceScope(workspace_id=workspace_id, partition=partition, file_ids=file_ids)

    # ------------------------------------------------------------------
    # Cross-cutting: delete workspace + clean up orphaned files
    # ------------------------------------------------------------------

    async def delete_workspace(
        self,
        partition: str,
        workspace_id: str,
        keep_files: bool = False,
        *,
        expected_created_at: datetime | None = None,
        expected_created_at_is_null: bool = False,
    ) -> dict | None:
        """Delete the workspace, then fully delete any files it orphaned.

        ``workspace_repo.delete_workspace`` removes the workspace and its
        associations and returns the file_ids that are no longer
        referenced by *any* workspace and were not independently indexed.
        Each of those is deleted from the
        vector store and the relational catalog, ``_ORPHAN_CLEANUP_CONCURRENCY``
        at a time, with per-file failures collected rather than raised.

        With ``keep_files=True`` the orphan cleanup is skipped entirely:
        the workspace and its membership rows are still removed, but the
        files stay indexed in the partition and are reported under
        ``kept_files``.

        When ``expected_created_at`` is supplied, return ``None`` without
        deleting files if the workspace instance changed since confirmation.
        """
        orphaned = await self._workspace_repo.delete_workspace(
            partition,
            workspace_id,
            keep_files=keep_files,
            expected_created_at=expected_created_at,
            expected_created_at_is_null=expected_created_at_is_null,
        )
        if orphaned is None:
            return None

        deleted_count = 0
        failed_file_ids: list[str] = []
        kept_files = 0
        if orphaned and keep_files:
            # Orphaned files stay indexed in the partition; only the workspace
            # and its membership rows are removed.
            kept_files = len(orphaned)
        elif orphaned:

            async def delete_orphan(file_id: str) -> None:
                try:
                    await self._orphan_cleanup_slots.acquire()
                except asyncio.CancelledError:
                    # Stopped before its cleanup started: the claim delete_workspace
                    # took must not stay CLAIMED, which no retry accepts.
                    await self._release_cleanup_claim(file_id, partition)
                    raise
                try:
                    await self._delete_file(file_id, partition)
                finally:
                    self._orphan_cleanup_slots.release()

            results = await asyncio.gather(
                *[delete_orphan(file_id) for file_id in orphaned],
                return_exceptions=True,
            )
            for file_id, result in zip(orphaned, results, strict=True):
                if isinstance(result, asyncio.CancelledError):
                    raise result
                if isinstance(result, Exception):
                    logger.warning(
                        "Failed to delete orphaned file from vector store",
                        file_id=file_id,
                        error=str(result),
                    )
                    failed_file_ids.append(file_id)
                else:
                    deleted_count += 1

        return {
            "orphaned_files_deleted": deleted_count,
            "orphaned_files_failed": failed_file_ids,
            "kept_files": kept_files,
        }

    async def _delete_file(self, file_id: str, partition: str) -> None:
        # The original's catalog reads run outside the cleanup session and
        # outside the file's delete fence: each holds a pool connection while
        # the file is deleted, and orphans are deleted concurrently, so a read
        # inside either could wait on the pool forever.
        try:
            source = await self._source_of_original(file_id, partition)
        except asyncio.CancelledError:
            # The claim delete_workspace took must not stay CLAIMED.
            await self._release_cleanup_claim(file_id, partition)
            raise
        await self._with_delete_fence(
            file_id,
            partition,
            work=lambda: self._delete_claimed_file(file_id, partition),
            give_back=lambda: self._release_cleanup_claim(file_id, partition),
        )
        await self._delete_original(source)

    async def _release_cleanup_claim(self, file_id: str, partition: str) -> None:
        """Give back the claim ``delete_workspace`` took, as a cleanup that fails before touching vectors does."""
        try:
            async with self._workspace_repo.cleanup_session(file_id, partition) as owned:
                if owned is not None:
                    await owned.release_claimed_file_cleanup(file_id, partition)
        except Exception as release_error:  # noqa: BLE001 - preserve the fence failure
            logger.error(
                "Failed to release workspace cleanup claim",
                file_id=file_id,
                partition=partition,
                error=str(release_error),
            )

    async def _delete_claimed_file(self, file_id: str, partition: str) -> None:
        # Once _delete_owned_file runs, it settles the claim itself. Before
        # that (the session failing to open, or the work stopped while it
        # opens, when the fence can't be renewed), nothing would: the claim
        # would stay CLAIMED, which no retry accepts, with its workspace gone.
        handed_over = False
        try:
            async with self._workspace_repo.cleanup_session(file_id, partition) as owned:
                if owned is None:
                    # Another cleanup holds it: the claim is not ours to give back.
                    handed_over = True
                    raise RuntimeError(f"Workspace cleanup already running for {file_id}")
                handed_over = True
                await self._delete_owned_file(file_id, partition, owned)
        except (Exception, asyncio.CancelledError):
            if not handed_over:
                await self._release_cleanup_claim(file_id, partition)
            raise

    async def _with_delete_fence(
        self,
        file_id: str,
        partition: str,
        *,
        work: Callable[[], Awaitable[T]],
        give_back: Callable[[], Awaitable[None]] | None = None,
        take_over_indexing: bool = True,
    ) -> T:
        """Run a file delete under the file's delete fence, as a file delete does (#1430).

        It takes an indexing task's fence over without cancelling the task: the
        task's catalog commit is refused then, and it removes its own vectors.
        When the fence can't be taken, *give_back* returns the file's cleanup
        claim to a state its recovery accepts before the failure is raised.
        ``take_over_indexing=False`` refuses a file being indexed instead.
        """
        holder_id = uuid.uuid4().hex
        try:
            await self._file_fences.acquire_for_delete(
                partition=partition, file_id=file_id, holder_id=holder_id, take_over_indexing=take_over_indexing
            )
        except (Exception, asyncio.CancelledError):
            if give_back is not None:
                await give_back()
            raise
        return await self._file_fences.hold(
            partition=partition, file_id=file_id, holder_id=holder_id, holder_kind=FileFenceKind.DELETE, work=work
        )

    async def _delete_owned_file(
        self, file_id: str, partition: str, owned: WorkspaceRepository, *, cleanup_started: bool = False
    ) -> None:
        """Port of the legacy ``vectordb.delete_file``.

        Drops the file's chunks from the vector store (via the clean
        port: query ids by filter + delete), then finalizes its catalog
        deletion. The catalog row was claimed before vector cleanup started,
        so a concurrent workspace attachment cannot be lost.
        """
        vector_cleanup_started = cleanup_started
        try:
            ids = await self._vector_store.query_ids_by_filter(
                self._collection,
                {"partition": partition, "file_id": file_id},
            )
            if not vector_cleanup_started:
                if not await owned.start_claimed_file_cleanup(file_id, partition):
                    raise RuntimeError(f"Workspace cleanup claim disappeared for {file_id}")
                vector_cleanup_started = True
            if ids:
                await self._vector_store.delete(ids, self._collection)
            if not await owned.finalize_claimed_file_cleanup(file_id, partition):
                raise RuntimeError(f"Workspace cleanup claim disappeared for {file_id}")
        except (Exception, asyncio.CancelledError):
            if vector_cleanup_started:
                try:
                    await owned.mark_cleanup_failed(file_id, partition)
                except Exception as mark_error:  # noqa: BLE001 - preserve original cleanup failure
                    logger.error(
                        "Failed to persist workspace cleanup failure state",
                        file_id=file_id,
                        partition=partition,
                        error=str(mark_error),
                    )
            else:
                try:
                    await owned.release_claimed_file_cleanup(file_id, partition)
                except Exception as release_error:  # noqa: BLE001 - preserve original cleanup failure
                    logger.error(
                        "Failed to release workspace cleanup claim",
                        file_id=file_id,
                        partition=partition,
                        error=str(release_error),
                    )
            raise
        logger.info("Deleted orphaned file", file_id=file_id, partition=partition)

    async def _source_of_original(self, file_id: str, partition: str) -> str | None:
        """The uploaded original of a file about to go; ``None`` keeps it."""
        if self._originals_cleaner is None:
            return None
        return await self._originals_cleaner.source_of(file_id, partition)

    async def _delete_original(self, source: str | None) -> None:
        """Once the file's row is gone, its original goes too, unless a copy references it."""
        if self._originals_cleaner is not None and source is not None:
            await self._originals_cleaner.delete_unreferenced([source])

    async def retry_failed_file_cleanup(self, file_id: str, partition: str) -> bool:
        """Retry a failed or abandoned cleanup while keeping attachment fenced.

        The fence comes first, so its wait holds no pooled connection: the
        cleanup session holds one for the whole deletion. It does not take an
        indexing task's fence over (a file being indexed answers 409), so a
        file that turns out not to be eligible costs no task its fence.
        """
        # Outside the cleanup session and the fence, as in _delete_file.
        source = await self._source_of_original(file_id, partition)
        retried = await self._with_delete_fence(
            file_id,
            partition,
            work=lambda: self._retry_claimed_file_cleanup(file_id, partition),
            take_over_indexing=False,
        )
        if retried:
            await self._delete_original(source)
        return retried

    async def _retry_claimed_file_cleanup(self, file_id: str, partition: str) -> bool:
        async with self._workspace_repo.cleanup_session(file_id, partition) as owned:
            if owned is None or not await owned.claim_failed_file_cleanup(file_id, partition):
                return False
            await self._delete_owned_file(file_id, partition, owned, cleanup_started=True)
            return True


__all__ = ["WorkspaceService"]
