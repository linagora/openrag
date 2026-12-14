"""IndexingService — file ingest orchestration.

Business logic extracted from ``routers/indexer.py``: metadata assembly,
existence/workspace checks, and task dispatch. Indexing jobs are routed
through :class:`~core.indexing.dispatcher.IndexingDispatcher` so this
service stays Ray-free.

The thin router keeps HTTP transport only: the upload's write to the store,
``request.url_for`` link building, the shared ``Depends`` auth wrappers,
and the guards whose exact ``{"detail": ...}`` body the legacy endpoints
returned via ``HTTPException``.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager, nullcontext
from typing import TYPE_CHECKING, Any

from core.config.model_endpoints import embedder_fingerprint
from core.indexing.pdf_integrity import check_pdf_opens
from core.models.preset import PartitionConfig
from core.utils import object_keys
from core.utils.consts import (
    UPLOAD_METADATA_SERVER_KEYS,
    is_reserved_partition_name,
    strip_internal_metadata,
    strip_protected_metadata,
)
from core.utils.exceptions import (
    AuthError,
    ConfigError,
    DocumentNotFoundError,
    ValidationError,
    indexing_worker_may_be_running,
    mark_indexing_worker_may_be_running,
)
from core.utils.filename import extract_temporal_fields
from core.utils.logging import get_logger
from core.utils.partition_limits import max_partitions_for_user
from services.orchestrators.partition_service import PartitionService

if TYPE_CHECKING:
    from core.config.root import Settings
    from core.embeddings.embedder import Embedder
    from core.indexing.dispatcher import IndexingDispatcher
    from core.ports.document_repo import DocumentRepository
    from core.ports.object_store import ObjectStore
    from core.ports.workspace_repo import WorkspaceRepository
    from services.orchestrators.preset_service import PresetService

logger = get_logger()

# Client-supplied datetime fields lifted into queryable metadata.
TEMPORAL_FIELDS = ["created_at"]
# Stored keys a replace does not keep: they describe the previous bytes (the
# server's upload keys, and ``mimetype``, which picks the parser) or the catalog
# row (``partition``), and are set again for the new file.
_NOT_KEPT_ON_REPLACE = UPLOAD_METADATA_SERVER_KEYS | {"mimetype", "partition"}
_ROLE_HIERARCHY: dict[str, int] = {"viewer": 1, "editor": 2, "owner": 3}


def _human_readable_size(size_bytes: int) -> str:
    """Bytes → human-readable string (e.g. ``'2.40 MB'``).

    Kept private here so the orchestrator does not depend on the HTTP
    layer.
    """
    size = float(size_bytes)
    for unit in ["B", "KB", "MB", "GB", "TB"]:
        if size < 1024:
            return f"{size:.2f} {unit}"
        size /= 1024
    return f"{size:.2f} PB"


def _refuse_reserved_partition(partition: str) -> None:
    """Refuse to change or copy a file in a partition named like the `all` wildcard.

    The vector store reads that name as every partition, so deleting, updating
    or copying file X there would reach file X in every partition.
    """
    if is_reserved_partition_name(partition):
        raise ValidationError(
            f"Partition name '{partition}' is reserved.",
            status_code=400,
            code="RESERVED_PARTITION_NAME",
        )


class IndexingService:
    """File upload/delete/copy/metadata orchestration over the worker layer."""

    def __init__(
        self,
        *,
        document_repo: DocumentRepository,
        workspace_repo: WorkspaceRepository,
        dispatcher: IndexingDispatcher,
        config: Settings | None = None,
        partition_service: PartitionService | None = None,
        preset_service: PresetService | None = None,
        embedder_factory: Callable[[str], Embedder] | None = None,
        upload_store: ObjectStore | None = None,
    ) -> None:
        self._document_repo = document_repo
        self._workspace_repo = workspace_repo
        self._dispatcher = dispatcher
        self._config = config
        self._partition_service = partition_service
        self._preset_service = preset_service
        self._embedder_factory = embedder_factory
        self._upload_store = upload_store

    async def _ensure_pdf_opens(self, object_key: str | None, source: str) -> None:
        """Check a PDF upload opens, through a local copy when the store keeps it elsewhere."""
        store = self._upload_store
        key = store.key_of({"object_key": object_key, "source": source}) if store is not None else None
        if key is None:
            return
        async with self._upload_store.local_copy(key) as local:
            await asyncio.to_thread(check_pdf_opens, local)

    # ------------------------------------------------------------------
    # Lookups (used by the thin router for its byte-identical guards)
    # ------------------------------------------------------------------

    async def file_exists(self, file_id: str, partition: str) -> bool:
        try:
            return await self._document_repo.file_exists_in_partition(
                file_id=file_id,
                partition=partition,
            )
        except Exception as e:  # pragma: no cover - defensive, matches legacy
            logger.exception("File existence check failed.", file_id=file_id, partition=partition, error=str(e))
            return False

    async def get_workspace(self, partition: str, workspace_id: str) -> dict | None:
        return await self._workspace_repo.get_workspace_dict(partition, workspace_id)

    # ------------------------------------------------------------------
    # Ingest
    # ------------------------------------------------------------------

    async def _metadata_kept_on_replace(self, file_id: str, partition: str, metadata: dict) -> dict:
        """The previous version's metadata with the request's keys on top.

        A replace changes the file, not what the caller said about it: keys such
        as ``created_at``, ``title`` or ``relationship_id`` stay unless the
        request sends them. Like the metadata PATCH, it merges: an omitted key
        is kept, never removed.
        """
        previous = await self._document_repo.get_file_metadata(file_id, partition) or {}
        kept = {
            key: value for key, value in strip_internal_metadata(previous).items() if key not in _NOT_KEPT_ON_REPLACE
        }
        kept, _ = strip_protected_metadata(kept)
        return {**kept, **metadata}

    def _build_metadata(
        self,
        *,
        metadata: dict,
        file_path: str,
        file_id: str,
        sanitized_filename: str,
        original_filename: str | None,
        content_sha256: str | None,
        file_size: int,
        object_key: str | None = None,
    ) -> dict:
        """Assemble the indexing metadata exactly as the legacy router did.

        The keys added below must match ``UPLOAD_METADATA_SERVER_KEYS`` exactly.
        *file_size* is the size the store measured while writing the upload:
        nothing here reads the file. *object_key* is the key the store wrote
        it under, which the row and its chunks then name it by.
        """
        metadata, dropped = strip_protected_metadata(metadata)
        if dropped:
            logger.bind(file_id=file_id).warning(f"Dropped protected metadata keys from file upload: {dropped}")
        metadata.update(
            {
                "source": str(file_path),
                "filename": sanitized_filename,
                "original_filename": original_filename,
            }
        )
        if object_key is not None:
            metadata["object_key"] = object_key
        metadata["file_size"] = _human_readable_size(file_size)
        metadata["file_id"] = file_id
        metadata["content_sha256"] = content_sha256
        metadata.update(extract_temporal_fields(metadata, temporal_fields=TEMPORAL_FIELDS))
        return metadata

    def _partition_configs(self) -> dict[str, PartitionConfig]:
        if self._config is None:
            return {}
        return getattr(self._config, "partitions", {}) or {}

    def _deduplication_enabled(self) -> bool:
        return bool(
            self._config is not None
            and getattr(getattr(self._config, "loader", None), "content_deduplication_enabled", False)
        )

    async def _ensure_no_embedder_swap(self, partition: str) -> None:
        ensure = getattr(self._partition_service, "ensure_no_embedder_swap", None)
        if ensure is not None:
            await ensure(partition)

    @asynccontextmanager
    async def _embedder_swap_fence(self, partition: str) -> AsyncIterator[None]:
        """Refuse a chunk rewrite while *partition*'s embedder is being swapped.

        Held for the whole write, not just the check: a metadata update reads
        whole rows and writes them back, so one interleaving with a swap's
        partial writes would put the old, empty field back over new vectors.
        A swap starts under the same fence.
        """
        lock = getattr(self._partition_service, "operation_lock", None)
        if lock is None:
            await self._ensure_no_embedder_swap(partition)
            yield
            return
        async with lock(partition):
            await self._ensure_no_embedder_swap(partition)
            yield

    @asynccontextmanager
    async def _partition_admission(self, partition: str) -> AsyncIterator[bool]:
        if self._partition_service is None:
            yield False
            return

        admission = getattr(self._partition_service, "indexing_admission", None)
        if admission is not None:
            async with admission(partition) as partition_existed:
                yield bool(partition_existed)
            return

        yield await self._partition_service.partition_exists(partition)

    async def _ensure_editor_access_after_create_race(self, partition: str, user: dict | None) -> None:
        if user is None:
            return
        members = await self._partition_service.list_members(partition)
        membership = next((m for m in members if m.get("user_id") == user.get("id")), None)
        if membership is None or _ROLE_HIERARCHY.get(membership.get("role", ""), 0) < _ROLE_HIERARCHY["editor"]:
            # AuthError (status 403) so the global handler returns a clean
            # Forbidden; a builtin PermissionError would fall through to the
            # catch-all handler and surface as a 500.
            raise AuthError(f"Editor role required for partition: {partition}")

    async def _pin_partition_embedder(self, partition: str) -> None:
        """Pin *partition* off the ``default`` embedder alias before data lands in it.

        See :meth:`PartitionService.pin_embedder_for_write`. Must run before the
        job's embedder is captured, so the worker gets the pinned name.
        """
        pin = getattr(self._partition_service, "pin_embedder_for_write", None)
        if pin is not None:
            await pin(partition)

    def _resolve_indexation_dispatch_config(
        self, partitions: dict[str, PartitionConfig], partition: str
    ) -> tuple[dict | None, str | None]:
        if not partitions:
            # Legacy passthrough: the worker indexes with its static config and
            # the default embedder. A running service never has an empty cache
            # (startup seeds the undeletable ``default`` partition and loads
            # it); only unit tests that build the service without partitions,
            # or a partition table emptied by hand in the database, land here.
            return None, None
        partition_cfg = PartitionService.require_cached_config(partitions, partition)
        return partition_cfg.indexation.model_dump(mode="json"), partition_cfg.embedder

    async def _ensure_partition_exists(self, partition: str, user: dict | None) -> None:
        """Auto-create the partition on first index, matching legacy behaviour.

        Indexing into an unknown partition historically created it (with the
        uploader as owner) and then indexed. Phase 14J's per-partition
        resolution requires the partition to be present in ``config.partitions``,
        so create it here with default presets before resolving. No-op when
        there is no preset registry to resolve against (legacy passthrough) or
        no partition service wired.
        """
        configs = self._partition_configs()
        if self._partition_service is None or not configs:
            return
        if PartitionService.lookup_cached_config(configs, partition) is not None:
            return
        if await self._partition_service.partition_exists(partition):
            # Row exists but the in-memory cache is stale — refresh it.
            await self._partition_service.load_partitions()
            return
        user_id = (user or {}).get("id") or 1
        cap_user = user if user is not None else {"id": user_id, "is_admin": True}
        try:
            await self._partition_service.create_partition(
                partition,
                user_id=user_id,
                max_owned=max_partitions_for_user(cap_user),
            )
        except ValidationError as exc:
            if exc.code != "PARTITION_EXISTS":
                raise
            await self._partition_service.load_partitions()
            await self._ensure_editor_access_after_create_race(partition, user)
        else:
            logger.bind(partition=partition, user_id=user_id).info("Auto-created partition on index.")

    async def _refresh_preset_config_if_stale(self) -> None:
        """Refresh this replica's partition cache before capturing a job config.

        Best-effort, like every other cache refresh on this path: the revision
        probe is an optimization that lets a replica notice presets another
        replica changed, never a precondition for accepting an upload. It reads
        ``preset_configuration_revision``, and ``latest_revision()`` raises
        outright when that row is missing (a partial restore, a hand-edited DB)
        as well as on any transient asyncpg error. Left unguarded this runs
        inside ``add_file``'s admission block, so such a blip turns *every*
        upload — of every file type, in every partition — into a 500. Falling
        through instead costs at most a stale preset for this one dispatch,
        which is exactly the state the caller was already in.
        """
        if self._preset_service is None:
            return
        try:
            await self._preset_service.refresh_if_stale()
        except Exception as exc:  # noqa: BLE001 - a stale-cache probe must not fail an upload
            logger.warning(f"Preset cache staleness check failed; using the cached config: {exc}")

    async def add_file(
        self,
        *,
        file_path: str,
        file_id: str,
        partition: str,
        metadata: dict,
        sanitized_filename: str,
        original_filename: str | None,
        user: dict | None,
        file_size: int,
        workspace_ids: list[str] | None = None,
        replace: bool = False,
        content_sha256: str | None = None,
        callback_url: str | None = None,
        callback_token: str | None = None,
        task_id: str | None = None,
        object_key: str | None = None,
    ) -> str:
        """Assemble metadata and queue an (re)indexing job; return its task id.

        *object_key* is the key the store wrote the upload under, and
        *file_path* its ``source``; *file_size* and *content_sha256* are what
        the store measured while writing it. The file itself is never read
        here: it may not be a local path.

        Workspace association happens inside the worker's ``add_file``
        after a successful index — the router only pre-validates the ids.
        *callback_url*/*callback_token* are forwarded to the worker as-is.

        *task_id* is the id of the file-slot reservation the caller took at
        admission, when it took one (#664); the task runs under it so the
        worker consumes that slot. Otherwise the dispatcher picks an id.

        Raises ``InvalidDocumentError`` (422) for a PDF that no PDF loader can
        open, before anything is queued.
        """
        if file_path.lower().endswith(".pdf"):
            # A PDF no loader can open is refused now, with a 422, rather than
            # queued to fail once a worker reaches it; the caller discards the
            # upload.
            await self._ensure_pdf_opens(object_key, file_path)
        if not self._deduplication_enabled():
            content_sha256 = None

        if replace:
            metadata = await self._metadata_kept_on_replace(file_id, partition, metadata)
        full_metadata = self._build_metadata(
            metadata=metadata,
            file_path=file_path,
            file_id=file_id,
            sanitized_filename=sanitized_filename,
            original_filename=original_filename,
            content_sha256=content_sha256,
            file_size=file_size,
            object_key=object_key,
        )
        dispatched_task_id: str | None = None
        worker_may_run = False
        try:
            async with self._partition_admission(partition) as partition_existed_at_admission:
                await self._ensure_no_embedder_swap(partition)
                await self._ensure_partition_exists(partition, user)
                await self._refresh_preset_config_if_stale()
                await self._pin_partition_embedder(partition)
                configs = self._partition_configs()
                require_existing_partition = bool(configs) or partition_existed_at_admission
                indexation_config, embedder_name = self._resolve_indexation_dispatch_config(configs, partition)
                legacy_actor_preserves_partition_guard = require_existing_partition and indexation_config is not None
                try:
                    dispatched_task_id = await self._dispatcher.dispatch_indexing(
                        path=file_path,
                        metadata=full_metadata,
                        partition=partition,
                        user=user,
                        workspace_ids=workspace_ids,
                        replace=replace,
                        indexation_config=indexation_config,
                        embedder_name=embedder_name,
                        callback_url=callback_url,
                        callback_token=callback_token,
                        require_existing_partition=require_existing_partition,
                        allow_legacy_require_existing_partition_retry=legacy_actor_preserves_partition_guard,
                        task_id=task_id,
                    )
                except BaseException as exc:
                    worker_may_run = indexing_worker_may_be_running(exc)
                    raise
                worker_may_run = True
        except BaseException as exc:
            # Leaving admission (e.g. the advisory unlock) can fail after the
            # task was queued, or replace a dispatch error that said its worker
            # may still run: either way the caller must keep the upload and its
            # quota slot (#664).
            if worker_may_run:
                mark_indexing_worker_may_be_running(exc)
            raise
        return dispatched_task_id

    async def delete_file(self, file_id: str, partition: str) -> None:
        _refuse_reserved_partition(partition)
        await self._dispatcher.delete_file(file_id, partition)

    async def update_metadata(
        self,
        file_id: str,
        metadata: dict,
        partition: str,
        user: dict | None,
    ) -> None:
        _refuse_reserved_partition(partition)
        # The file's row stays in its partition while its chunks would be
        # rewritten into the other one, so it would drop out of every search.
        # A null is refused too: it would be written into every chunk.
        if "partition" in (metadata or {}) and metadata["partition"] != partition:
            raise ValidationError(
                "A metadata update cannot change the partition of a file. "
                "Copy the file to the other partition, then delete it from this one.",
                status_code=400,
                code="PARTITION_CHANGE_UNSUPPORTED",
            )
        # Drop server-managed keys before they reach the store (#713). Without
        # this a partition editor could repoint ``source`` at another tenant's
        # upload under the shared data dir and read it back through
        # ``GET /static/{extract_id}`` — that route authorizes on the chunk's
        # partition, which is unchanged by the write. The upload path
        # (``dispatcher.dispatch_indexing``) and the MCP tools already filtered
        # these; only this REST path did not.
        metadata, dropped = strip_protected_metadata(metadata)
        if dropped:
            logger.bind(file_id=file_id, partition=partition).warning(
                f"Dropped protected metadata keys from file metadata update: {dropped}"
            )
        metadata["file_id"] = file_id
        async with self._embedder_swap_fence(partition):
            await self._dispatcher.update_file_metadata(file_id, metadata, partition, user)

    async def copy_file(
        self,
        *,
        source_file_id: str,
        source_partition: str,
        target_file_id: str,
        target_partition: str,
        metadata: dict,
        user: dict | None,
        quota_reservation_id: str | None = None,
    ) -> None:
        """Copy a file into another partition.

        *quota_reservation_id* names the file slot the caller reserved for the
        copy (#664); the catalog insert consumes it.
        """
        _refuse_reserved_partition(source_partition)
        _refuse_reserved_partition(target_partition)
        # An id too long for a key is refused before the target partition is
        # made, as index_url does; the dispatcher builds the key itself.
        object_keys.original_key(target_partition, target_file_id, object_keys.new_upload_id())
        # Refuse a missing source before creating or pinning the destination.
        if not await self._document_repo.file_exists_in_partition(file_id=source_file_id, partition=source_partition):
            raise DocumentNotFoundError(f"File '{source_file_id}' not found in partition '{source_partition}'.")
        # Same guard as update_metadata (#713): the copy carries caller-supplied
        # metadata onto the new rows, so a spoofed ``source`` would land there too.
        metadata, dropped = strip_protected_metadata(metadata)
        if dropped:
            logger.bind(file_id=target_file_id, partition=target_partition).warning(
                f"Dropped protected metadata keys from file copy: {dropped}"
            )
        content_sha256 = None
        if self._deduplication_enabled():
            content_sha256 = await self._document_repo.get_content_sha256(source_file_id, source_partition)
        metadata["file_id"] = target_file_id
        metadata["partition"] = target_partition
        metadata["content_sha256"] = content_sha256
        # Admitted like an upload, so a missing target is created and pinned.
        # The copy itself runs outside the fence, which uploads wait on: it can
        # re-embed for minutes. It holds the copy lock instead, taken under the
        # fence, which keeps the target's embedder from changing, or a swap from
        # starting, meanwhile.
        async with AsyncExitStack() as copying:
            async with self._partition_admission(target_partition):
                await self._ensure_no_embedder_swap(target_partition)
                await self._ensure_partition_exists(target_partition, user)
                await self._refresh_preset_config_if_stale()
                await self._pin_partition_embedder(target_partition)
                destination = self._copy_destination(target_partition)
                await copying.enter_async_context(self._copy_in_flight(target_partition))
            await self._dispatcher.copy_file(
                source_file_id,
                metadata,
                source_partition,
                user,
                deduplicate=self._deduplication_enabled(),
                quota_reservation_id=quota_reservation_id,
                **destination,
            )

    def _copy_in_flight(self, partition: str) -> AbstractAsyncContextManager[None]:
        copy_in_flight = getattr(self._partition_service, "copy_in_flight", None)
        return copy_in_flight(partition) if copy_in_flight is not None else nullcontext()

    def _copy_destination(self, partition: str) -> dict[str, Any]:
        """The vector field and embedder a copy into *partition* must use.

        Raises when they can't be resolved: vectors written to any other field
        would never be found by the partition's searches.
        """
        if self._config is None or self._embedder_factory is None:
            return {}
        partition_cfg = PartitionService.lookup_cached_config(self._partition_configs(), partition)
        endpoint = self._config.models.embedder.get(partition_cfg.embedder) if partition_cfg else None
        if endpoint is None or not endpoint.vector_field:
            raise ConfigError(
                f"Cannot resolve the embedder of partition '{partition}', so the copy has no vector field to go to.",
                code="EMBEDDER_ROUTING_UNRESOLVED",
            )
        return {
            "vector_field": endpoint.vector_field,
            "embedder": self._embedder_factory(partition_cfg.embedder),
            "embedder_reference": partition_cfg.embedder,
            # Of the config the embedder above was built from: the catalog write refuses a copy re-embedded
            # with an endpoint edited meanwhile.
            "embedder_fingerprint": embedder_fingerprint(endpoint.endpoint, endpoint.model_name, endpoint.extra),
        }

    # ------------------------------------------------------------------
    # Task state
    # ------------------------------------------------------------------

    async def get_task_state(self, task_id: str) -> str | None:
        return await self._dispatcher.get_task_state(task_id)

    async def get_task_error(self, task_id: str) -> str | None:
        return await self._dispatcher.get_task_error(task_id)

    async def get_task_error_reason(self, task_id: str) -> str | None:
        return await self._dispatcher.get_task_error_reason(task_id)

    async def cancel_task(self, task_id: str) -> bool:
        return await self._dispatcher.cancel_task(task_id)


__all__ = ["IndexingService"]
