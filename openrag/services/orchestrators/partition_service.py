"""PartitionService — partition CRUD, membership, file/chunk reads (Phase 8B.1).

Business logic extracted from ``routers/partition.py`` and the partition
slice of the legacy Ray ``vectordb`` shim. The service talks to the
Phase 7 repositories and the :class:`VectorStore` port directly; it does
not depend on Ray or pymilvus.

``delete_partition`` is the one cross-cutting method — it must drop the
partition's vectors from the store *and* the relational rows. Vector cleanup
runs first through :class:`VectorStore.delete_by_filter`, so a failed vector
delete does not leave catalog rows removed while chunks remain queryable.
Once the rows are gone, the uploaded originals no other partition references
are deleted in the background.

Chunk reads return plain dicts (never LangChain ``Document`` objects —
8H forbids LangChain in orchestrators); the thin router builds the
``request.url_for`` links and final response shape.

Constructor notes (two args beyond the plan's four, both to preserve
legacy behaviour without widening into Ray/config): ``collection`` (the
vector-store collection name the legacy shim read from
``config.vectordb.collection_name``) and ``user_repo`` (needed to
reproduce the ``VDBUserNotFound`` 404 the legacy ``add_partition_member``
raised). The container supplies both from settings/the catalog store.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager, nullcontext
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

import numpy as np
from core.config.indexation_pipeline import IndexationPipelineConfig
from core.config.model_endpoints import DEFAULT_ENDPOINT_ALIAS
from core.config.retrieval_pipeline import RetrievalPipelineConfig
from core.indexing.validators import validate_partition_name
from core.models.embedder_swap import EmbedderSwapStatus
from core.models.preset import PartitionConfig
from core.utils.consts import (
    DEFAULT_ADMIN_USER_ID,
    DEFAULT_PARTITION_NAME,
    is_internal_metadata_key,
    is_reserved_partition_name,
)
from core.utils.exceptions import (
    ConfigError,
    ConflictError,
    NotFoundError,
    PartitionNotFoundError,
    ServiceUnavailableError,
    UserNotFoundError,
    ValidationError,
)
from core.utils.logging import get_logger
from core.vector_stores.vector_field import is_vector_field_key
from services.storage.committed_chunks import STAMP_FIELDS, drop_stale_rows
from services.workers.task_cancellation import cancel_active_indexing_tasks, count_active_indexing_tasks

if TYPE_CHECKING:
    from core.config.root import Settings
    from core.ports.document_repo import DocumentRepository
    from core.ports.job_repo import JobRepository
    from core.ports.partition_membership_repo import PartitionMembershipRepository
    from core.ports.partition_repo import PartitionRepository
    from core.ports.user_repo import UserRepository
    from core.vector_stores import VectorStore
    from services.storage.originals import OriginalsCleaner

logger = get_logger()

_MAX_MEMBER_CANDIDATE_PAGE_SIZE = 100
_MAX_POSTGRES_INTEGER = 2_147_483_647
_MIN_MEMBER_CANDIDATE_SEARCH_LENGTH = 3

# Columns where an explicit ``None`` in a PATCH is a real value (SQL NULL =
# "reset to default"), not the omitted-field sentinel that the None-filter
# in ``update_partition`` gives every other column.
_NULLABLE_COLUMNS = frozenset({"chat_llm"})
_ACTIVE_PARTITION_OPERATIONS: ContextVar[dict[str, Any] | None] = ContextVar(
    "_ACTIVE_PARTITION_OPERATIONS",
    default=None,
)


def _validate_limit(limit: int | None) -> None:
    """Reject negative ``limit`` values before they reach ``rows[:limit]``.

    A negative bound would silently drop tail rows (e.g. ``-1`` returns all but
    the last chunk) instead of capping the result, so treat it as a 422.
    """
    if limit is not None and limit < 0:
        raise ValidationError("`limit` must be greater than or equal to 0.", code="INVALID_LIMIT")


class PartitionService:
    """Partition lifecycle, membership and read-through orchestration."""

    def __init__(
        self,
        *,
        partition_repo: PartitionRepository,
        membership_repo: PartitionMembershipRepository,
        document_repo: DocumentRepository,
        vector_store: VectorStore,
        user_repo: UserRepository,
        collection: str,
        config: Settings | None = None,
        task_state_manager: Any = None,
        task_state_manager_factory: Callable[[], Any] | None = None,
        count_unfinished_jobs: Callable[[str], Awaitable[int]] | None = None,
        task_cancel_timeout: float = 60.0,
        prompt_repo: Any = None,
        topic_tag_repo: Any = None,
        originals_cleaner: OriginalsCleaner | None = None,
        job_repo: JobRepository | None = None,
    ) -> None:
        """Wire the repositories and optional collaborators used by every method."""
        self._partition_repo = partition_repo
        self._prompt_repo = prompt_repo
        self._topic_tag_repo = topic_tag_repo
        self._membership_repo = membership_repo
        self._document_repo = document_repo
        self._vector_store = vector_store
        self._user_repo = user_repo
        self._collection = collection
        self._config = config
        self._task_state_manager = task_state_manager
        self._task_state_manager_factory = task_state_manager_factory
        # With the queue backend: a partition's unfinished queue jobs, in place of the Ray tasks.
        self._count_unfinished_jobs = count_unfinished_jobs
        self._task_cancel_timeout = task_cancel_timeout
        self._partition_locks: dict[str, asyncio.Lock] = {}
        self._originals_cleaner = originals_cleaner
        # With Ray: drops the kept callbacks of the tasks a delete cancels (#1535).
        self._job_repo = job_repo
        # Held so a running cleanup isn't garbage-collected before it ends.
        self._original_cleanups: set[asyncio.Task[int]] = set()

    @staticmethod
    def lookup_cached_config(
        configs: Mapping[str, PartitionConfig],
        partition: str,
    ) -> PartitionConfig | None:
        """Look up a concrete partition in the caller's captured cache view."""
        return configs.get(partition)

    @classmethod
    def require_cached_config(
        cls,
        configs: Mapping[str, PartitionConfig],
        partition: str,
    ) -> PartitionConfig:
        """Return the cached configuration or report an unknown partition."""
        config = cls.lookup_cached_config(configs, partition)
        if config is None:
            raise PartitionNotFoundError(f"Partition '{partition}' does not exist.")
        return config

    # ------------------------------------------------------------------
    # Existence guards (mirror the legacy _check_* helpers, core exceptions)
    # ------------------------------------------------------------------

    async def _ensure_partition(self, partition: str) -> None:
        operation = self._active_partition_operation(partition)
        if not await self._partition_exists_for_operation(partition, operation=operation):
            logger.warning(f"Partition '{partition}' does not exist.")
            raise PartitionNotFoundError(f"Partition '{partition}' does not exist.")

    async def _ensure_user_exists(self, user_id: int) -> None:
        if not await self._user_repo.user_exists(user_id):
            logger.warning(f"User with ID {user_id} does not exist.")
            raise UserNotFoundError(f"User with ID {user_id} does not exist.")

    async def _ensure_membership(self, partition: str, user_id: int) -> None:
        await self._ensure_partition(partition)
        await self._ensure_user_exists(user_id)
        if not await self._membership_repo.user_is_partition_member(user_id, partition):
            raise NotFoundError(
                f"User with ID {user_id} is not a member of partition '{partition}'.",
                code="MEMBERSHIP_NOT_FOUND",
            )

    async def file_exists(self, file_id: str, partition: str) -> bool:
        try:
            return await self._document_repo.file_exists_in_partition(
                file_id=file_id,
                partition=partition,
            )
        except Exception as e:  # pragma: no cover - defensive, matches legacy
            logger.exception("File existence check failed.", file_id=file_id, partition=partition, error=str(e))
            return False

    # ------------------------------------------------------------------
    # Partition CRUD
    # ------------------------------------------------------------------

    async def partition_exists(self, partition: str) -> bool:
        try:
            operation = self._active_partition_operation(partition)
            return await self._partition_exists_for_operation(partition, operation=operation)
        except Exception as e:  # pragma: no cover - defensive, matches legacy
            logger.exception("Partition existence check failed.", partition=partition, error=str(e))
            return False

    @asynccontextmanager
    async def indexing_admission(self, partition: str) -> AsyncIterator[bool]:
        """Serialize upload admission with partition deletion.

        Yields whether the partition row existed while the admission fence was
        held. Uploads that observed an existing partition must not auto-create it
        later if a concurrent delete removes the row before the worker writes the
        catalog record.
        """
        async with self._partition_operation_lock(partition) as operation:
            active_operations = dict(_ACTIVE_PARTITION_OPERATIONS.get() or {})
            active_operations[partition] = operation
            token = _ACTIVE_PARTITION_OPERATIONS.set(active_operations)
            try:
                yield await self._partition_exists_for_operation(partition, operation=operation)
            finally:
                _ACTIVE_PARTITION_OPERATIONS.reset(token)

    async def pin_embedder_for_write(self, partition: str) -> None:
        """Take *partition* off the ``default`` embedder alias before it gets data (#762).

        A partition on the alias follows every change of default embedder. That
        is only harmless while it holds nothing: once it has vectors, following
        the alias sends its queries to a model its files were never embedded
        with. So the first upload or copy replaces the alias with the endpoint
        it resolves to, and a later default change passes the partition by —
        empty partitions keep following the default, indexed ones keep their
        embedder.

        Runs at admission, before the job captures the partition's embedder, so
        the worker is handed that concrete name. Handed ``default``, it would
        resolve the alias itself, later, against its own copy of the catalog —
        possibly after the default moved, writing the file into another
        embedder than the one the partition was just pinned to.

        A partition emptied afterwards stays pinned: a concrete name cannot be
        told apart from one an admin chose, and PATCHing ``embedder`` back to
        ``default`` is how an admin opts back in.
        """
        if self._config is None:
            return
        cached = self._config.partitions.get(partition)
        if cached is not None and cached.embedder != DEFAULT_ENDPOINT_ALIAS:
            return
        operation = self._active_partition_operation(partition)
        embedder = await self._pin_default_embedder_for_operation(partition, operation=operation)
        if embedder is None or embedder == DEFAULT_ENDPOINT_ALIAS:
            # No such partition, or no default embedder to resolve to: nothing
            # to pin, and the upload fails on its own further down.
            return
        logger.bind(partition=partition, embedder=embedder).info("Pinned partition to its embedder on first write.")
        await self.load_partitions()

    @asynccontextmanager
    async def copy_in_flight(self, partition: str) -> AsyncIterator[None]:
        """Held by a copy into *partition* until its file row exists.

        Take it under :meth:`indexing_admission`, the fence an embedder change
        checks it under.
        """
        copy_lock = getattr(self._partition_repo, "copy_lock", None)
        if copy_lock is None:
            yield
            return
        async with copy_lock(partition):
            yield

    @asynccontextmanager
    async def operation_lock(self, partition: str) -> AsyncIterator[None]:
        """Hold the cross-process partition fence uploads and deletes serialize on.

        For operations that must not interleave with an upload admission or a
        partition delete — an embedder swap starting or completing.
        """
        async with self._partition_operation_lock(partition):
            yield

    async def ensure_no_embedder_swap(self, partition: str) -> None:
        """Refuse a write to *partition* while an embedder swap is re-embedding it.

        The swap re-embeds the chunks the partition has when it starts, and
        completes by pointing the partition at the new embedder. A file written
        meanwhile would land in the old embedder's field and be left behind; a
        metadata update would rewrite chunks under the swap. Repositories
        without swap support never report one.
        """
        getter = getattr(self._partition_repo, "get_embedder_swap", None)
        if getter is None:
            return
        swap = await getter(partition)
        if swap is not None and swap.get("status") == EmbedderSwapStatus.RUNNING:
            raise ConflictError(
                f"Partition '{partition}' is being re-embedded with '{swap.get('target_embedder')}'. "
                "Files can be added or changed once the embedder swap completes.",
                code="EMBEDDER_SWAP_IN_PROGRESS",
            )

    @asynccontextmanager
    async def _partition_operation_lock(self, partition: str) -> AsyncIterator[Any]:
        lock_factory = getattr(self._partition_repo, "partition_operation_lock", None)
        if lock_factory is not None:
            async with lock_factory(partition) as operation:
                yield operation
            return

        lock = self._partition_locks.setdefault(partition, asyncio.Lock())
        async with lock:
            yield None

    async def _partition_exists_for_operation(self, partition: str, *, operation: Any = None) -> bool:
        exists = getattr(operation, "partition_exists", None)
        if exists is not None:
            return bool(await exists(partition))
        return await self._partition_repo.partition_exists(name=partition)

    async def _create_partition_for_operation(
        self,
        partition: str,
        *,
        user_id: int | None,
        max_owned: int | None,
        operation: Any = None,
    ) -> dict:
        create_partition = getattr(operation, "create_partition", None)
        if create_partition is not None:
            return await create_partition(partition, user_id=user_id, max_owned=max_owned)
        return await self._partition_repo.create_partition(name=partition, user_id=user_id, max_owned=max_owned)

    async def _delete_partition_for_operation(self, partition: str, *, operation: Any = None) -> bool:
        delete_partition = getattr(operation, "delete_partition", None)
        if delete_partition is not None:
            return bool(await delete_partition(partition))
        return await self._partition_repo.delete_partition(name=partition)

    async def _update_partition_for_operation(
        self,
        partition: str,
        *,
        operation: Any = None,
        **fields: object,
    ) -> dict | None:
        update_partition = getattr(operation, "update_partition", None)
        if update_partition is not None:
            return await update_partition(partition, **fields)
        return await self._partition_repo.update_partition(partition, **fields)

    async def _list_partition_rows_for_operation(self, *, operation: Any = None) -> list[dict]:
        list_partition_rows = getattr(operation, "list_partition_rows", None)
        if list_partition_rows is not None:
            return await list_partition_rows()
        return await self._partition_repo.list_partition_rows()

    async def _pin_default_embedder_for_operation(self, partition: str, *, operation: Any = None) -> str | None:
        pin = getattr(operation, "pin_default_embedder", None)
        if pin is not None:
            return await pin(partition)
        return await self._partition_repo.pin_default_embedder(partition)

    def _active_partition_operation(self, partition: str | None = None) -> Any:
        active_operations = _ACTIVE_PARTITION_OPERATIONS.get() or {}
        if partition is not None:
            return active_operations.get(partition)
        return next((operation for operation in active_operations.values() if operation is not None), None)

    async def _ensure_partition_for_operation(self, partition: str, *, operation: Any = None) -> None:
        if not await self._partition_exists_for_operation(partition, operation=operation):
            logger.warning(f"Partition '{partition}' does not exist.")
            raise PartitionNotFoundError(f"Partition '{partition}' does not exist.")

    async def list_partitions(self) -> list[dict]:
        return await self._partition_repo.list_partitions()

    async def file_counts_by_partition(self) -> dict[str, int]:
        """Return a ``{partition: document_count}`` map for all partitions (one query)."""
        return await self._partition_repo.count_files_by_partition()

    async def list_partition_summaries(self) -> dict[str, dict]:
        """Per-partition stored config columns + ``document_count``, keyed by name.

        Lightweight list view: returns the stored columns (description, embedder,
        preset references, chat config) plus the live vector dimension, WITHOUT
        resolving the indexation/retrieval pipelines — so this stays two queries regardless of
        partition count. Pipeline resolution is reserved for the single-partition
        detail (``get_partition_config``). Values are JSON-ready.
        """
        rows = await self._partition_repo.list_partition_rows()
        counts = await self.file_counts_by_partition()
        dimensions = {
            embedder: await self._live_vector_dimension(embedder)
            for embedder in {r.get("embedder") or "default" for r in rows}
        }
        summaries: dict[str, dict] = {}
        for r in rows:
            name = r["partition"]
            created = r.get("created_at")
            summaries[name] = {
                "partition": name,
                "description": r.get("description") or "",
                "embedder": r.get("embedder") or "default",
                "indexation_preset": r.get("indexation_preset") or "default",
                "retrieval_preset": r.get("retrieval_preset") or "default",
                "dimension": dimensions[r.get("embedder") or "default"],
                "chat_history_depth": r.get("chat_history_depth") or self._legacy_chat_history_depth_fallback(),
                "chat_llm": r.get("chat_llm"),
                "created_at": created.isoformat() if hasattr(created, "isoformat") else created,
                "document_count": counts.get(name, 0),
            }
        return summaries

    async def create_partition(
        self,
        partition: str,
        user_id: int,
        *,
        max_owned: int | None = None,
        description: str = "",
        embedder: str = "default",
        indexation_preset: str = "default",
        retrieval_preset: str = "default",
        chat_history_depth: int = 4,
        chat_llm: str | None = None,
    ) -> None:
        """Create a partition owned by ``user_id`` with preset references.

        The 409-on-exists check lives in the thin router (it returns a
        non-bracketed ``{"detail": ...}`` body that must stay identical);
        this raises only if the race is lost between that check and here.

        When ``config`` was supplied to the service, the referenced presets
        and model endpoints are validated *before* the row is written (so a bad
        preset or embedder name fails fast and atomically), the non-default
        config columns are persisted, and the in-memory partition cache is
        re-resolved.
        """
        # Reserved-name check first so a name that normalises to a reserved
        # sentinel (e.g. "  all  ") returns the specific RESERVED_PARTITION_NAME
        # error rather than the generic identifier-allowlist rejection.
        if is_reserved_partition_name(partition):
            raise ValidationError(
                f"Partition name '{partition}' is reserved.",
                status_code=400,
                code="RESERVED_PARTITION_NAME",
            )
        validate_partition_name(partition)
        operation = self._active_partition_operation(partition)
        if await self._partition_exists_for_operation(partition, operation=operation):
            raise ValidationError(
                f"Partition '{partition}' already exists.",
                status_code=409,
                code="PARTITION_EXISTS",
            )

        config_fields = {
            "description": description,
            "embedder": embedder,
            "indexation_preset": indexation_preset,
            "retrieval_preset": retrieval_preset,
            "chat_history_depth": chat_history_depth,
            "chat_llm": chat_llm,
        }

        # Validate the preset references before touching the DB.
        if self._config is not None:
            self._validate_preset_refs({"partition": partition, **config_fields})
            if chat_llm:
                self._validate_chat_llm_ref(chat_llm)
            self._validate_embedder_ref(embedder)

        await self._create_partition_for_operation(
            partition,
            user_id=user_id,
            max_owned=max_owned,
            operation=operation,
        )

        # Persist the config columns (the insert only sets server defaults)
        # and re-resolve the in-memory cache. Only done in the Phase 14 flow
        # where a config was supplied.
        if self._config is not None:
            try:
                await self._update_partition_for_operation(partition, operation=operation, **config_fields)
            except Exception:
                # The update re-checks preset and endpoint references under its
                # own transaction, so a concurrent delete of one lands here
                # after the row exists. Leaving it would answer the caller with
                # an error and their retry with "already exists" — against a
                # partition holding none of what they asked for.
                await self._discard_half_created_partition(partition, operation=operation)
                raise
            await self.load_partitions()

        logger.info(f"Partition '{partition}' created by user_id {user_id}.")

    async def _discard_half_created_partition(self, partition: str, *, operation: Any = None) -> None:
        """Undo the row this call created when its config could not be written.

        Best-effort: whatever made the update fail may well fail this too, and
        the original error is the one worth reporting. The partition holds no
        files — nothing has been able to write to it yet — so this only ever
        drops an empty row.
        """
        try:
            await self._delete_partition_for_operation(partition, operation=operation)
        except Exception as exc:
            logger.warning(
                "Could not remove a partition whose configuration failed to persist",
                partition=partition,
                error=str(exc),
            )

    async def delete_partition(self, partition: str) -> None:
        """Drop a partition's vectors *and* relational rows (cross-cutting).

        The ``default`` partition is refused with a 409: it is seeded at
        startup and keeps the partition catalog from ever being empty. Without
        this guard, deleting the last partition would empty the partition
        cache, and indexing, search and chat would fall back to the static
        startup configuration instead of the partition presets.
        """
        async with self._partition_operation_lock(partition) as operation:
            await self._delete_partition_locked(partition, operation=operation)

    async def _drop_ray_callbacks(self, partition: str, *, operation: Any = None) -> None:
        """Drop the partition's kept callbacks. Best-effort: history must never fail a delete.

        On the operation lock's connection when there is one: another from the
        pool, while that one is held, could wait for ever. An operation that
        can't drop them drops none.
        """
        if operation is not None:
            drop = getattr(operation, "drop_ray_callbacks", None)
        elif self._job_repo is not None:
            drop = self._job_repo.drop_ray_callbacks_for
        else:
            drop = None
        if drop is None:
            return
        try:
            dropped = await drop(partition)
        except Exception as exc:
            logger.warning(
                "Failed to drop a deleted partition's kept indexing callbacks",
                partition=partition,
                error_type=type(exc).__name__,
            )
            return
        logger.debug("Dropped a deleted partition's kept indexing callbacks", partition=partition, count=dropped)

    async def _delete_partition_locked(self, partition: str, *, operation: Any = None) -> None:
        await self._ensure_partition_for_operation(partition, operation=operation)
        if partition == DEFAULT_PARTITION_NAME:
            raise ConflictError(
                f"The '{DEFAULT_PARTITION_NAME}' partition cannot be deleted. Delete its files instead.",
                code="DEFAULT_PARTITION_PROTECTED",
            )
        task_state_manager = self._task_state_manager
        if task_state_manager is None and self._task_state_manager_factory is not None:
            task_state_manager = self._task_state_manager_factory()
        if task_state_manager is not None:
            # A partition's delete sends no callback for its tasks (#1535),
            # best effort. Before the cancel too, which can itself fail a stale
            # ref-less task whose settle would owe it; the operation lock keeps
            # any new upload out meanwhile.
            await self._drop_ray_callbacks(partition, operation=operation)
            cancelled = await cancel_active_indexing_tasks(
                task_state_manager,
                partition=partition,
                timeout=self._task_cancel_timeout,
            )
            if cancelled:
                logger.info("Cancelled active indexing tasks before deleting partition", partition=partition)
            await self._drop_ray_callbacks(partition, operation=operation)

        # The shared Milvus collection is created lazily on the first insert
        # system-wide, so on a fresh stack (nothing ever indexed) it doesn't
        # exist; deleting by filter would raise (e.g. DescribeCollectionException)
        # even though there are no chunks to clean up.
        # No collection means no chunks to clean up — skip the vector cleanup.
        collection_exists = await self._vector_store.collection_exists(self._collection)
        if collection_exists:
            deleted = await self._vector_store.delete_by_filter({"partition": partition})
            logger.info(
                "Deleted points from partition",
                partition=partition,
                count=deleted,
            )
        else:
            logger.info(
                "No vector collection to clean up before deleting partition",
                partition=partition,
            )
        cleaner = self._originals_cleaner
        originals: list[str] = []
        if cleaner is not None:
            # On the operation lock's connection when there is one: another
            # from the pool, while that one is held, could wait for ever.
            originals = await cleaner.originals_in_partition(
                partition, getattr(operation, "list_partition_originals", None)
            )
        deleted = await self._delete_partition_for_operation(partition, operation=operation)
        if deleted and self._config is not None:
            self._config.partitions.pop(partition, None)
        if cleaner is not None and originals:
            # Right after the rows: a failure of the leftover-vector cleanup
            # below fails the delete, and a retry finds the partition gone.
            self._delete_originals_in_background(cleaner, partition, originals)
        if collection_exists:
            try:
                deleted = await self._vector_store.delete_by_filter({"partition": partition})
            except Exception as exc:
                logger.warning(
                    "Post-delete vector cleanup failed after partition row removal",
                    partition=partition,
                    error=str(exc),
                )
                raise
            else:
                logger.info(
                    "Deleted race-leftover points from partition",
                    partition=partition,
                    count=deleted,
                )
        logger.info("Partition successfully deleted.", partition=partition)

    def _delete_originals_in_background(self, cleaner: OriginalsCleaner, partition: str, keys: list[str]) -> None:
        """Delete a deleted partition's originals without holding the request.

        A partition can hold thousands of files. A cleanup the process stops
        before it ends leaves files for the orphan script.
        """
        task = asyncio.create_task(
            cleaner.delete_unreferenced(keys),
            name=f"delete-originals:{partition}",
        )
        self._original_cleanups.add(task)
        task.add_done_callback(self._original_cleanups.discard)
        logger.bind(partition=partition, count=len(keys)).info(
            "Deleting a deleted partition's uploaded originals in the background."
        )

    async def update_partition(self, partition: str, **fields: object) -> dict | None:
        """Update a partition's config columns and re-resolve the cache.

        ``None`` values are ignored (so partial PATCH semantics work) —
        except for the ``_NULLABLE_COLUMNS`` (``chat_llm``), where an
        explicit ``None`` clears the column back to its default. When a
        preset reference changes, the merged row is validated against the
        in-memory cache *before* the write so an unknown preset name fails
        fast, and an assigned ``chat_llm`` / ``embedder`` must name a
        catalogued endpoint of the matching type; the repository additionally
        re-checks preset and endpoint existence atomically under the write's
        transaction, closing the race with a concurrent preset delete or
        endpoint rename (see
        :meth:`PgPartitionRepository.update_partition`).
        """
        await self._ensure_partition(partition)
        updates = {k: v for k, v in fields.items() if v is not None or k in _NULLABLE_COLUMNS}

        # An embedder change is checked and written under the fence upload
        # admission takes, so no upload can resolve the old embedder in between.
        changes_embedder = self._config is not None and bool(updates.get("embedder"))
        async with self._partition_operation_lock(partition) if changes_embedder else nullcontext():
            if self._config is not None and updates:
                current = await self._partition_repo.get_partition_row(partition)
                if current is None:
                    raise PartitionNotFoundError(f"Partition '{partition}' does not exist.")
                self._validate_preset_refs({**current, **updates})
                # Only the incoming value is checked — a *stored* name that went
                # stale (endpoint deleted later) must not block unrelated PATCHes;
                # ChatService falls back to the default LLM for those at runtime.
                if updates.get("chat_llm"):
                    self._validate_chat_llm_ref(updates["chat_llm"])
                if updates.get("embedder"):
                    self._validate_embedder_ref(updates["embedder"])
                    await self._refuse_embedder_change_with_data(partition, current, updates["embedder"])
                if updates.get("generation_prompt_names"):
                    await self._validate_generation_prompt_names(updates["generation_prompt_names"])

            result = await self._partition_repo.update_partition(partition, **updates)

        if self._config is not None:
            await self.load_partitions()

        logger.info("Partition updated.", partition=partition, fields=sorted(updates))
        return result

    async def get_partition_created_at(self, partition: str):
        row = await self._partition_repo.get_partition_row(partition)
        if row is None:
            raise PartitionNotFoundError(f"Partition '{partition}' does not exist.")
        return row.get("created_at")

    async def get_partition_config(self, partition: str, *, strict_vector_dimension: bool = False) -> dict:
        """Return the resolved Phase 14 detail for a partition.

        Shapes a ``PartitionDetailResponse``: the stored preset references plus
        the fully resolved indexation/retrieval pipelines. Raises 404 if the
        partition does not exist.
        """
        self._require_config()
        row = await self._partition_repo.get_partition_row(partition)
        if row is None:
            raise PartitionNotFoundError(f"Partition '{partition}' does not exist.")
        detail = self._partition_detail(row, self.resolve_partition_row(row))
        detail["dimension"] = await self._live_vector_dimension(row.get("embedder"), strict=strict_vector_dimension)
        detail["document_count"] = await self._partition_repo.get_partition_file_count(partition)
        detail["indexed_embedders"] = await self._indexed_embedders(partition)
        return detail

    async def _refuse_embedder_change_with_data(self, partition: str, current: dict, embedder: str) -> None:
        """Refuse moving a partition that holds data to another embedder's vector field.

        Its vectors would stay in the old field, which its searches stop reading.
        """
        if embedder == current.get("embedder"):
            return  # the value it already holds: nothing to refuse
        # Ahead of the same-field shortcut below: a swap ends by pointing the
        # partition at its target, so no other write may move the reference
        # meanwhile — not even one the fields agree on, like the `default` alias
        # for the endpoint it resolves to today, which a later set-default
        # would then carry to another field under the partition's files.
        await self.ensure_no_embedder_swap(partition)
        embedders = self._require_config().models.embedder
        old_field = getattr(embedders.get(current.get("embedder") or DEFAULT_ENDPOINT_ALIAS), "vector_field", None)
        new_field = getattr(embedders.get(embedder), "vector_field", None)
        if old_field is not None and old_field == new_field:
            return
        # First for the quick answer: a partition with files is refused whatever
        # is in progress, without asking Ray while this holds the partition's lock.
        await self._refuse_if_it_has_files(partition)
        # An upload in flight has no file row yet, but already writes with the old embedder.
        active = await self._count_active_indexing_tasks(partition)
        if active:
            raise ConflictError(
                f"Partition '{partition}' has {active} indexing task(s) in progress. "
                "Change its embedder once they finish.",
                code="INDEXING_IN_PROGRESS",
            )
        copy_in_progress = getattr(self._partition_repo, "copy_in_progress", None)
        if copy_in_progress is not None and await copy_in_progress(partition):
            raise ConflictError(
                f"A file is being copied into partition '{partition}'. Change its embedder once the copy finishes.",
                code="INDEXING_IN_PROGRESS",
            )
        # Again, last: a task or copy that ended since the first count has its
        # file row by now, and the fence lets no new one start. Counted only
        # first, it would be in neither count.
        await self._refuse_if_it_has_files(partition)

    async def _refuse_if_it_has_files(self, partition: str) -> None:
        if await self._partition_repo.get_partition_file_count(partition) > 0:
            raise ConflictError(
                f"Partition '{partition}' has indexed files, which would disappear from search "
                f"if its embedder changed. Use POST /partition/{partition}/embedder-swap to re-embed them.",
                code="PARTITION_HAS_INDEXED_FILES",
            )

    async def _count_active_indexing_tasks(self, partition: str) -> int:
        if self._count_unfinished_jobs is not None:
            return await self._count_unfinished_jobs(partition)
        task_state_manager = self._task_state_manager
        if task_state_manager is None and self._task_state_manager_factory is not None:
            task_state_manager = self._task_state_manager_factory()
        if task_state_manager is None:
            return 0
        return await count_active_indexing_tasks(
            task_state_manager, partition=partition, timeout=self._task_cancel_timeout
        )

    async def update_partition_config(self, partition: str, **fields: object) -> dict:
        """Update a partition's preset references and return the resolved detail."""
        await self.update_partition(partition, **fields)
        return await self.get_partition_config(partition)

    async def _indexed_embedders(self, partition: str) -> list[dict]:
        """Which embedders actually produced this partition's files.

        The partition row says what is configured *now*; this says what the
        files were built with, so the difference is the set a swap left behind.

        Empty when the catalog cannot answer. Files indexed before provenance
        existed report ``embedder: null`` rather than being backfilled with the
        current setting — a guess dressed as a record, and wrong for exactly
        the files worth finding.
        """
        counter = getattr(self._document_repo, "count_files_by_embedder", None)
        if counter is None:
            return []
        try:
            return await counter(partition)
        except Exception as exc:
            logger.debug("Could not read per-file embedder provenance", partition=partition, error=str(exc))
            return []

    async def _live_vector_dimension(self, embedder: str | None, *, strict: bool = False) -> int | None:
        """Dimension of the vectors ``embedder`` actually stored, or ``None``.

        Replaces ``partitions.dimension``, which no code path has ever written:
        it sits at its ``server_default`` of 1024 forever, so a client reading
        it got a *wrong* number rather than a missing one whenever the embedder
        was anything but 1024-d (#762 G). The column stays — it is the hook a
        per-partition-collection topology would need — but it is no longer
        reported as fact.

        Read from the dense field of ``embedder``: ``None`` before anything was
        indexed with it.

        Ordinary partition-config reads are best effort because the dimension
        is informational. Snapshot callers pass ``strict=True`` so an outage
        cannot be mistaken for a real ``None`` dimension and alter its hash.
        """
        endpoint = self._config.models.embedder.get(embedder or "default") if self._config is not None else None
        return await self.get_vector_dimension(getattr(endpoint, "vector_field", None), strict=strict)

    async def get_vector_dimension(self, field: str | None, *, strict: bool = False) -> int | None:
        """Read the dimension of a resolved vector field without resolving its endpoint again."""
        getter = getattr(self._vector_store, "vector_dimension", None)
        if getter is None or field is None:
            if strict:
                raise ServiceUnavailableError(
                    "The live vector dimension cannot be read for this partition.",
                    code="PARTITION_DIMENSION_UNAVAILABLE",
                )
            return None
        try:
            return await getter(field)
        except Exception as exc:
            logger.debug("Could not read the live vector dimension", error=str(exc))
            if strict:
                raise ServiceUnavailableError(
                    "The live vector dimension is temporarily unavailable.",
                    code="PARTITION_DIMENSION_UNAVAILABLE",
                ) from exc
            return None

    async def _active_vector_field(self, partition: str) -> str | None:
        """The dense field *partition*'s current embedder reads and writes.

        ``None`` when it cannot be resolved, which callers read as "do not
        surface an embedding" rather than as "any field will do".
        """
        if self._config is None:
            return None
        row = await self._partition_repo.get_partition_row(partition)
        embedder = (row or {}).get("embedder") or DEFAULT_ENDPOINT_ALIAS
        endpoint = self._config.models.embedder.get(embedder)
        return getattr(endpoint, "vector_field", None)

    def _validate_preset_refs(self, row: dict) -> None:
        """Validate a row's preset references for create/update.

        The preset names come from user input, so a missing preset is a client
        error: translate the resolver's ConfigError (which maps to 500) into a
        422 ValidationError.
        """
        try:
            self.resolve_partition_row(row)
        except ConfigError as exc:
            raise ValidationError(exc.message, code="PRESET_NOT_FOUND") from exc

    def _validate_chat_llm_ref(self, chat_llm: str) -> None:
        """Assignment-time check: ``chat_llm`` must name a catalogued LLM endpoint.

        Only guards assignment — a stored name can go stale afterwards (the
        endpoint may be renamed or deleted), which ChatService tolerates by
        falling back to the default LLM at request time.
        """
        if chat_llm not in self._require_config().models.llm:
            raise ValidationError(
                f"LLM endpoint '{chat_llm}' referenced by chat_llm not found.",
                code="MODEL_ENDPOINT_NOT_FOUND",
            )

    def _validate_embedder_ref(self, embedder: str) -> None:
        """Assignment-time check: ``embedder`` must name a catalogued embedder endpoint.

        Unlike :meth:`_validate_chat_llm_ref`, this is not merely a nicety.
        ``chat_llm`` has a runtime fallback — an unknown name resolves to the
        default LLM — so it can only be validated at assignment. The embedder
        has no fallback: ``_build_embedder_factory`` raises a bare ``KeyError``
        for an unknown name, taking down every upload *and* every query on the
        partition. That is why the write is additionally re-checked against the
        DB inside its own transaction (see
        :meth:`PgPartitionRepository.update_partition`) rather than trusting
        this in-memory catalog alone.

        ``"default"`` is checked like any other name: it is the alias
        ``ModelEndpointService.load_all`` files the default endpoint under, so
        its absence means there is no embedder to index with at all.
        """
        if embedder not in self._require_config().models.embedder:
            raise ValidationError(
                f"Embedder endpoint '{embedder}' not found.",
                code="MODEL_ENDPOINT_NOT_FOUND",
            )

    async def _validate_generation_prompt_names(self, mapping: dict[str, str]) -> None:
        """Assignment-time check: each named generation prompt must exist.

        Mirrors ``_validate_chat_llm_ref`` — guards assignment only; a stored
        name can go stale later (the prompt may be deleted), which the resolver
        tolerates by falling back to the global default at request time.
        """
        if self._prompt_repo is None:
            return
        for prompt_type, name in mapping.items():
            if await self._prompt_repo.get_by_name(prompt_type, name) is None:
                raise ValidationError(
                    f"No '{prompt_type}' prompt named '{name}' exists.",
                    code="PROMPT_NOT_FOUND",
                )

    def _partition_detail(self, row: dict, cfg: PartitionConfig) -> dict:
        """Shape a resolved row into the ``PartitionDetailResponse`` payload."""
        return {
            "name": cfg.name,
            "description": cfg.description,
            "embedder": cfg.embedder,
            "indexation_preset": row.get("indexation_preset") or "default",
            "retrieval_preset": row.get("retrieval_preset") or "default",
            "indexation_pipeline": cfg.indexation.model_dump(mode="json"),
            # top_n as it applies: a preset that leaves it unset follows RERANKER_TOP_K.
            "retrieval_pipeline": {
                **cfg.retrieval.model_dump(mode="json"),
                "top_n": cfg.retrieval.effective_top_n(self._config.reranker.top_k),
            },
            # Placeholder: the column is not the dimension of anything (see
            # _live_vector_dimension). get_partition_config overwrites it with
            # the live value; nothing else should read it.
            "dimension": None,
            "created_at": row.get("created_at"),
            "chat_history_depth": row.get("chat_history_depth") or self._legacy_chat_history_depth_fallback(),
            "chat_llm": row.get("chat_llm"),
            "generation_prompt_names": row.get("generation_prompt_names") or {},
        }

    # ------------------------------------------------------------------
    # Preset resolution + in-memory cache
    # ------------------------------------------------------------------

    def resolve_partition_row(self, row: dict) -> PartitionConfig:
        """Resolve a partition DB row into a fully-validated PartitionConfig.

        Looks the referenced preset names up in ``config.presets`` and builds
        the Pydantic pipeline configs. Raises :class:`ConfigError` if either
        referenced preset is missing — the caller decides whether that is a
        startup failure or a 4xx on create/update.
        """
        cfg = self._require_config()
        name = row["partition"]
        idx_name = row.get("indexation_preset") or "default"
        ret_name = row.get("retrieval_preset") or "default"

        idx_preset = cfg.presets.indexation.get(idx_name)
        if idx_preset is None:
            raise ConfigError(f"Indexation preset '{idx_name}' referenced by partition '{name}' not found.")
        ret_preset = cfg.presets.retrieval.get(ret_name)
        if ret_preset is None:
            raise ConfigError(f"Retrieval preset '{ret_name}' referenced by partition '{name}' not found.")

        return PartitionConfig(
            name=name,
            description=row.get("description") or "",
            embedder=row.get("embedder") or "default",
            indexation=IndexationPipelineConfig(**idx_preset),
            retrieval=RetrievalPipelineConfig(**ret_preset),
            collection_name=row.get("collection_name"),
            # This value feeds Settings.partitions, so it's what
            # ChatService._resolve_chat_history_depth actually reads at chat time.
            chat_history_depth=row.get("chat_history_depth") or self._legacy_chat_history_depth_fallback(),
            chat_llm=row.get("chat_llm"),
            generation_prompt_names=row.get("generation_prompt_names") or {},
        )

    async def load_partitions(self) -> None:
        """Resolve every partition row and swap the in-memory cache atomically.

        Uses clear()+update() so any reference already held to the
        ``config.partitions`` dict stays valid after the swap.
        """
        cfg = self._require_config()
        rows = await self._list_partition_rows_for_operation(operation=self._active_partition_operation())
        resolved = {row["partition"]: self.resolve_partition_row(row) for row in rows}

        cache = cfg.partitions
        cache.clear()
        cache.update(resolved)
        logger.info("Loaded partition configs.", n_partitions=len(resolved))

    async def seed_default_partition(self, user_id: int = DEFAULT_ADMIN_USER_ID) -> None:
        """Ensure the 'default' partition exists with default presets."""
        if await self._partition_repo.partition_exists(name=DEFAULT_PARTITION_NAME):
            return
        await self._partition_repo.create_partition(name=DEFAULT_PARTITION_NAME, user_id=user_id)
        logger.info(f"Seeded '{DEFAULT_PARTITION_NAME}' partition.")

    def _require_config(self) -> Settings:
        if self._config is None:
            raise ConfigError("PartitionService was constructed without a config; preset resolution unavailable.")
        return self._config

    #: Depth used when neither a partition row nor the global config yields a usable value.
    _CHAT_HISTORY_DEPTH_DEFAULT = 4

    def _legacy_chat_history_depth_fallback(self) -> int:
        """Value substituted for a partition row still holding the pre-guard ``0``.

        ``0`` used to mean "inherit the global default" (``config.rag.chat_history_depth``,
        see ``ChatService._resolve_chat_history_depth``). New writes can no longer
        produce ``0`` (``ge=1`` on ``CreatePartitionRequest``/``UpdatePartitionRequest``),
        but a row written before that guard existed may still have it stored — read it
        from the live config, not a hardcoded constant, so a legacy row keeps resolving
        to the *current* global default exactly as it did before, even if an operator
        changes ``rag.chat_history_depth`` later.

        ``RAGConfig.chat_history_depth`` itself carries no lower bound, so a deployment
        may configure it to ``0`` (or negative). Since this value feeds
        ``PartitionConfig(chat_history_depth: ge=1)``, returning ``< 1`` here would make
        ``load_partitions()`` raise ``ValidationError`` at startup. Clamp such values to
        the hardcoded default so a legacy row can never crash partition loading.
        """
        if self._config is None:
            return self._CHAT_HISTORY_DEPTH_DEFAULT
        configured = self._config.rag.chat_history_depth
        return configured if configured >= 1 else self._CHAT_HISTORY_DEPTH_DEFAULT

    # ------------------------------------------------------------------
    # File / chunk reads
    # ------------------------------------------------------------------

    async def list_files(
        self,
        partition: str,
        limit: int | None = None,
        degraded_stage: str | None = None,
    ) -> list[dict]:
        await self._ensure_partition(partition)
        result = await self._document_repo.list_partition_files(
            partition=partition,
            limit=limit,
            degraded_stage=degraded_stage,
        )
        return result.get("files", [])

    async def get_file_metadata(self, partition: str, file_id: str) -> dict:
        """Return authoritative metadata from the partition-scoped catalog row."""
        metadata = await self._document_repo.get_file_metadata(file_id, partition)
        if metadata is None:
            raise NotFoundError(
                f"'{file_id}' not found in partition '{partition}'",
                code="FILE_NOT_FOUND",
            )
        return metadata

    async def get_file_topic_tags(self, partition: str, file_id: str) -> list[str]:
        """Return the document-level topic tags stored for one file.

        Reads through the existing topic-tag repository (populated at indexing
        by the worker, a queue attempt's with its catalog commit). An empty list
        means the file has no tags — tagging disabled, not yet run, or the
        tagger returned nothing. Repository errors propagate like any other
        catalog read failure; they are never masked as "no tags".
        """
        if self._topic_tag_repo is None:
            return []
        rows = await self._topic_tag_repo.get_by_document(file_id, partition)
        return [row["tag"] for row in rows if row.get("tag")]

    async def get_file_chunks(self, partition: str, file_id: str, limit: int = 2000) -> list[dict]:
        """Return chunk IDs and page numbers for one file.

        The file-detail route needs only extract links and the first page
        number. Chunk text, vectors and other per-chunk fields do not belong
        in the file's metadata response.
        """
        _validate_limit(limit)
        if not await self.file_exists(file_id, partition):
            raise NotFoundError(
                f"'{file_id}' not found in partition '{partition}'",
                code="FILE_NOT_FOUND",
            )
        rows = await self._vector_store.query_chunks_by_filter(
            self._collection,
            {"partition": partition, "file_id": file_id},
            output_fields=["_id", "page", *STAMP_FIELDS],
        )
        # Only the committed version: a replacement's older chunks can outlive it until cleanup runs.
        rows = await drop_stale_rows(self._document_repo, rows, partition=partition, file_id=file_id)
        if len(rows) > limit:
            rows = rows[:limit]
        return [{k: row[k] for k in ("_id", "page") if k in row} for row in rows]

    async def drop_stale_chunk_rows(self, rows: list[dict], *, partition: str, file_id: str) -> list[dict]:
        """The rows of one file's chunks that belong to the version the catalog holds.

        For the readers outside this service that list a file's chunks themselves (the MCP tools).
        """
        return await drop_stale_rows(self._document_repo, rows, partition=partition, file_id=file_id)

    async def list_all_chunks(
        self,
        partition: str,
        include_embedding: bool = True,
        file_id: str | None = None,
        limit: int | None = None,
    ) -> list[dict]:
        """Return ``{"content", "metadata"}`` dicts for chunks in a partition.

        ``file_id`` scopes the query to a single file, pushing the filter down
        to the vector store so the document detail view costs O(file) instead of
        O(partition). ``limit`` caps the number of chunks returned (a defensive
        bound for pathologically large files).

        Only each file's committed version is returned. A file the store read
        caught part-way through an upload or a replacement that has committed
        since is read once more (see ``drop_stale_rows``).
        """
        _validate_limit(limit)
        await self._ensure_partition(partition)
        # Which field to export: a chunk keeps the old embedder's vector after a
        # swap (nothing clears it), so "the non-null one" is ambiguous and can
        # return the stale space. None leaves the embedding out rather than
        # guessing — the same stance resolve_vector_field takes.
        active_field = await self._active_vector_field(partition) if include_embedding else None
        excluded = {"text"}
        filters: dict[str, Any] = {"partition": partition}
        if file_id is not None:
            filters["file_id"] = file_id

        async def read(filters: dict[str, Any]) -> list[dict[str, Any]]:
            return await self._vector_store.query_chunks_by_filter(self._collection, filters, output_fields=["*"])

        # Only the committed version of each file, before the limit so it counts what is shown. A file
        # uploaded or replaced while the partition was being read is read again, or it would be missing
        # or cut short.
        rows = await drop_stale_rows(
            self._document_repo,
            await read(filters),
            partition=partition,
            file_id=file_id,
            reread=lambda file_ids: read({"partition": partition, "file_id": file_ids}),
        )
        if limit is not None and len(rows) > limit:
            rows = rows[:limit]

        def _meta(row: dict[str, Any]) -> dict[str, Any]:
            meta: dict[str, Any] = {}
            for k, v in row.items():
                if k in excluded:
                    continue
                if is_internal_metadata_key(k):
                    continue
                if is_vector_field_key(k):
                    # "*" returns one dense field per embedder. Legacy
                    # surfaced the embedding as a flat string under "vector".
                    if k == active_field and v is not None:
                        meta["vector"] = str(np.array(v).flatten().tolist())
                    continue
                meta[k] = v
            return meta

        return [{"content": row.get("text"), "metadata": _meta(row)} for row in rows]

    # ------------------------------------------------------------------
    # Membership
    # ------------------------------------------------------------------

    async def list_members(self, partition: str) -> list[dict]:
        """Return role data without identity lookups for authorization callers."""
        await self._ensure_partition(partition)
        return await self._membership_repo.list_partition_members(partition)

    async def list_member_candidates(
        self,
        partition: str,
        *,
        search: str | None,
        cursor: int | None = None,
        limit: int = 25,
    ) -> dict:
        """Return matching non-members without exposing the full user directory."""
        if cursor is not None and (cursor < 0 or cursor > _MAX_POSTGRES_INTEGER):
            raise ValidationError("Cursor is outside the supported user ID range.")
        if limit < 1 or limit > _MAX_MEMBER_CANDIDATE_PAGE_SIZE:
            raise ValidationError(
                f"Limit must be between 1 and {_MAX_MEMBER_CANDIDATE_PAGE_SIZE}.",
            )

        await self._ensure_partition(partition)
        normalized_search = search.strip() if search else ""
        if not normalized_search:
            raise ValidationError("Search is required to find users.")

        search_user_id: int | None = None
        search_prefix: str | None = None
        if normalized_search.isascii() and normalized_search.isdecimal():
            numeric_search = int(normalized_search)
            if numeric_search <= _MAX_POSTGRES_INTEGER:
                search_user_id = numeric_search
            if len(normalized_search) >= _MIN_MEMBER_CANDIDATE_SEARCH_LENGTH:
                search_prefix = normalized_search
        elif len(normalized_search) < _MIN_MEMBER_CANDIDATE_SEARCH_LENGTH:
            raise ValidationError(
                f"Enter at least {_MIN_MEMBER_CANDIDATE_SEARCH_LENGTH} characters or an exact user ID.",
            )
        else:
            search_prefix = normalized_search

        rows = await self._membership_repo.list_partition_member_candidates(
            partition,
            search_prefix=search_prefix,
            search_user_id=search_user_id,
            after_id=cursor,
            limit=limit + 1,
        )
        has_more = len(rows) > limit
        candidates = rows[:limit]
        return {
            "candidates": candidates,
            "limit": limit,
            "has_more": has_more,
            "next_cursor": candidates[-1]["user_id"] if has_more and candidates else None,
        }

    async def list_members_with_identities(self, partition: str) -> list[dict]:
        """Enrich the admin-facing member list with one bulk user lookup."""
        members = await self.list_members(partition)
        users = {
            user.id: user for user in await self._user_repo.get_users_by_ids([member["user_id"] for member in members])
        }
        for member in members:
            user = users.get(member["user_id"])
            member["display_name"] = user.display_name if user else None
            member["email"] = user.email if user else None
        return members

    async def add_member(self, partition: str, user_id: int, role: str) -> None:
        await self._ensure_partition(partition)
        await self._ensure_user_exists(user_id)
        created = await self._membership_repo.add_partition_member(partition, user_id, role)
        if not created:
            raise ConflictError(
                (
                    f"User {user_id} is already a member of partition '{partition}'. "
                    f"Use PATCH /partition/{partition}/users/{user_id} to change their role."
                ),
                code="PARTITION_MEMBER_EXISTS",
            )
        logger.info(f"User_id {user_id} added to partition '{partition}'.")

    async def remove_member(self, partition: str, user_id: int) -> None:
        """Remove a member; the partition's last owner is refused with a 409."""
        await self._ensure_membership(partition, user_id)
        status = await self._membership_repo.remove_partition_member(partition, user_id)
        self._raise_if_last_owner(status, partition, user_id)
        logger.info(f"User_id {user_id} removed from partition '{partition}'.")

    async def update_role(self, partition: str, user_id: int, new_role: str) -> None:
        """Change a member's role; demoting the last owner is refused with a 409."""
        await self._ensure_membership(partition, user_id)
        status = await self._membership_repo.update_partition_member_role(partition, user_id, new_role)
        self._raise_if_last_owner(status, partition, user_id)
        logger.info(f"User_id {user_id} role updated to '{new_role}' in partition '{partition}'.")

    @staticmethod
    def _raise_if_last_owner(status: str, partition: str, user_id: int) -> None:
        # A partition without an owner has nobody left to manage its members
        # but an admin.
        if status == "last_owner":
            raise ConflictError(
                f"User {user_id} is the last owner of partition '{partition}'. Make another member owner first.",
                code="LAST_PARTITION_OWNER",
            )

    # ------------------------------------------------------------------
    # Document relationships
    # ------------------------------------------------------------------

    async def get_related_files(self, partition: str, relationship_id: str) -> list[dict]:
        return await self._document_repo.get_files_by_relationship(
            partition=partition,
            relationship_id=relationship_id,
        )

    async def get_file_ancestors(
        self,
        partition: str,
        file_id: str,
        max_ancestor_depth: int | None = None,
    ) -> list[dict]:
        if not await self.file_exists(file_id, partition):
            raise NotFoundError(
                f"'{file_id}' not found in partition '{partition}'",
                code="FILE_NOT_FOUND",
            )
        return await self._document_repo.get_file_ancestors(
            partition=partition,
            file_id=file_id,
            max_ancestor_depth=max_ancestor_depth,
        )


__all__ = ["PartitionService"]
