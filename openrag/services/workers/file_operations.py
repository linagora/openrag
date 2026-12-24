from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Mapping
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from core.indexing.dispatcher import IndexingDispatcher
from core.indexing.file_fences import FileFences, changed_during_copy, target_exists
from core.models.catalog import (
    COPY_CONTENT_CLAIM_TOKEN_PREFIX,
    INDEXING_TASK_ID_METADATA_KEY,
    FileFenceKind,
)
from core.models.chunk import chunk_generation, parse_indexed_at
from core.utils import object_keys
from core.utils.cancellation import wait_out
from core.utils.consts import is_internal_metadata_key, strip_internal_metadata
from core.utils.exceptions import (
    CatalogWriteNotStartedError,
    ConflictError,
    DocumentNotFoundError,
    ObjectNotFoundError,
    PartitionNotFoundError,
)
from core.utils.logging import get_logger
from core.vector_stores.vector_field import is_vector_field_key
from services.storage.originals import OriginalsCleaner
from services.workers.embedder_provenance import embedder_provenance

if TYPE_CHECKING:
    from core.ports.object_store import ObjectStore
    from core.ports.partition_repo import PartitionRepository

logger = get_logger()


class FileOperations(IndexingDispatcher):
    """Storage mutations shared by the Ray and Postgres dispatchers."""

    def __init__(
        self,
        *,
        vector_store: Any,
        document_repo: Any,
        workspace_repo: Any,
        collection: str,
        file_fence_repo: Any,
        originals_cleaner: OriginalsCleaner | None,
        upload_store: ObjectStore | None,
        partition_repo: PartitionRepository | None,
        timeout: float,
    ) -> None:
        self._vector_store = vector_store
        self._document_repo = document_repo
        self._workspace_repo = workspace_repo
        # A repository only with ``FILE_FENCES=postgres``; without one, the
        # TaskStateManager fences work alone.
        self._file_fences = FileFences(file_fence_repo, wait_timeout=timeout)
        self._collection = collection
        self._timeout = timeout
        # Deletes a deleted file's uploaded original; ``None`` keeps it.
        self._originals_cleaner = originals_cleaner
        # Where a copy gets its own object of the original; ``None`` (tests)
        # leaves the copy on its source's ``source``.
        self._upload_store = upload_store
        self._partition_repo = partition_repo

    async def _cleanup_submitted_vectors(self, task_id: str, *, metadata: dict, partition: str) -> None:
        file_id = metadata.get("file_id")
        if not file_id:
            return
        try:
            if await self._vector_store.collection_exists(self._collection):
                await self._vector_store.delete_by_filter(
                    {
                        "partition": partition,
                        "file_id": file_id,
                        INDEXING_TASK_ID_METADATA_KEY: str(task_id),
                    }
                )
        except Exception as exc:
            logger.warning(
                "Failed to clean task-marked vectors after indexing dispatch failure",
                task_id=task_id,
                file_id=file_id,
                partition=partition,
                error=str(exc),
            )

    async def _delete_storage(self, *, file_id: str, partition: str) -> None:
        cleaner = self._originals_cleaner
        original = await cleaner.original_of(file_id, partition) if cleaner is not None else None
        collection_exists = await self._vector_store.collection_exists(self._collection)
        if collection_exists:
            await self._vector_store.delete_by_filter({"partition": partition, "file_id": file_id})
        await self._workspace_repo.remove_file_from_all_workspaces(file_id, partition)
        await self._document_repo.remove_file_from_partition(file_id=file_id, partition=partition)
        if cleaner is not None and original is not None:
            # Right after the row: a failure of the leftover-vector cleanup below
            # fails the delete, and its retry no longer finds the row's original.
            await cleaner.delete_unreferenced([original])
        if collection_exists:
            try:
                await self._vector_store.delete_by_filter({"partition": partition, "file_id": file_id})
            except Exception as exc:
                logger.warning(
                    "Post-delete vector cleanup failed after file catalog removal",
                    file_id=file_id,
                    partition=partition,
                    error=str(exc),
                )
                raise

    async def update_file_metadata(
        self,
        file_id: str,
        metadata: dict,
        partition: str,
        user: dict | None,
    ) -> None:
        # A file that isn't there takes no fence.
        if await self._document_repo.get_file_metadata(file_id, partition) is None:
            return
        # Every chunk is read and written back by a Milvus upsert, which
        # re-inserts a row that is gone: without the fence, an update that
        # reads before a delete and writes after it brings the chunks back.
        holder_id = uuid.uuid4().hex
        await self._file_fences.acquire_for_metadata(partition=partition, file_id=file_id, holder_id=holder_id)
        await self._file_fences.hold(
            partition=partition,
            file_id=file_id,
            holder_id=holder_id,
            holder_kind=FileFenceKind.METADATA,
            work=lambda: self._update_file_metadata(file_id, metadata, partition),
        )

    async def _update_file_metadata(self, file_id: str, metadata: dict, partition: str) -> None:
        # Read under the fence: an update or a delete that ended before it was
        # taken changed the row, and the protected values must match the chunks.
        catalog_metadata = await self._document_repo.get_file_metadata(file_id, partition)
        if catalog_metadata is None:
            return
        rows = await self._vector_store.query_chunks_by_filter(
            self._collection,
            {"partition": partition, "file_id": file_id},
            # The whole row is written back, so "*" must include the vectors.
            output_fields=["*"],
        )
        if not rows:
            raise ConflictError("No indexed chunks remain for this file.", code="DOCUMENT_CHUNKS_MISSING")

        public_metadata = strip_internal_metadata(metadata)
        entities = []
        for row in rows:
            internal_metadata = {k: v for k, v in row.items() if is_internal_metadata_key(k)}
            entity = dict(row)
            entity.update(public_metadata)
            entity.update(internal_metadata)
            entities.append(entity)

        target_catalog_metadata = dict(catalog_metadata)
        target_catalog_metadata.update(public_metadata)
        writing_catalog = False
        try:
            await self._upsert_entities(entities, protected_metadata=target_catalog_metadata)
            writing_catalog = True
            if await self._document_repo.update_file_metadata_in_db(file_id, partition, public_metadata) is False:
                raise DocumentNotFoundError(f"File '{file_id}' no longer exists in partition '{partition}'.")
        except BaseException as error:
            # A large file is written in several requests: those before a failed
            # or cancelled one carry the new metadata while the catalog keeps the
            # old, and a metadata filter would find part of the file. Its rows go
            # back as they were read.
            if isinstance(error, asyncio.CancelledError) and self._file_fences.enabled:
                # Except when cancelled under a fence: that can be the fence's
                # own stop, one round before its lease ends, and rows written
                # back after it could land once a delete has taken the file,
                # bringing its chunks back. Sending the change again completes it.
                raise
            if writing_catalog:
                # A lost commit response must not undo a successful update.
                # Wait for the writer before deciding whether to compensate.
                try:
                    async with asyncio.timeout(self._timeout):
                        current = await self._document_repo.get_file_metadata(file_id, partition, wait_for_writer=True)
                except Exception as read_error:
                    raise error from read_error
                if current == target_catalog_metadata or current != catalog_metadata:
                    raise
            try:
                await self._upsert_entities(rows, protected_metadata=catalog_metadata)
            except Exception as exc:
                logger.bind(file_id=file_id, partition=partition).warning(
                    "Could not restore the chunks of a failed metadata change; sending the change again completes it",
                    error=str(exc),
                )
            raise

    async def copy_file(
        self,
        file_id: str,
        metadata: dict,
        partition: str,
        user: dict | None,
        *,
        vector_field: str | None = None,
        embedder: Any = None,
        embedder_reference: str | None = None,
        embedder_fingerprint: Mapping[str, str | None] | None = None,
        deduplicate: bool = False,
        quota_reservation_id: str | None = None,
    ) -> None:
        source_file_metadata = await self._document_repo.get_file_metadata(file_id, partition)
        if source_file_metadata is None:
            raise DocumentNotFoundError(f"File '{file_id}' not found in partition '{partition}'.")
        if deduplicate or metadata.get("content_sha256"):
            # Read after the snapshot: a hash the caller read before it can
            # belong to a revision a replace has since swapped out (or be None
            # while the replace adds one), which check_unchanged would not see.
            # A replace after the snapshot is refused by check_unchanged,
            # whichever hash this reads.
            metadata = {**metadata, "content_sha256": await self._document_repo.get_content_sha256(file_id, partition)}
        target_file_id = metadata.get("file_id", file_id)
        target_partition = metadata.get("partition", partition)
        # Also the holder of the target's fence: the copy is the one operation
        # writing the target, as an upload would be.
        claim_token = f"{COPY_CONTENT_CLAIM_TOKEN_PREFIX}{uuid.uuid4().hex}"
        fenced = await self._file_fences.acquire_for_indexing(
            partition=target_partition, file_id=target_file_id, holder_id=claim_token, operation="copy"
        )

        def run_copy() -> Awaitable[None]:
            return self._copy_file(
                file_id,
                metadata,
                partition,
                user,
                source_file_metadata=source_file_metadata,
                target_file_id=target_file_id,
                target_partition=target_partition,
                claim_token=claim_token,
                fenced=fenced,
                vector_field=vector_field,
                embedder=embedder,
                embedder_reference=embedder_reference,
                embedder_fingerprint=embedder_fingerprint,
                quota_reservation_id=quota_reservation_id,
            )

        if fenced:
            # Re-embedding into another vector field can outlast the lease.
            await self._file_fences.hold(
                partition=target_partition,
                file_id=target_file_id,
                holder_id=claim_token,
                holder_kind=FileFenceKind.INDEX,
                work=run_copy,
            )
        else:
            await run_copy()

    async def _copy_file(  # noqa: PLR0913 - the arguments of copy_file, resolved once
        self,
        file_id: str,
        metadata: dict,
        partition: str,
        user: dict | None,
        *,
        source_file_metadata: dict[str, Any],
        target_file_id: str,
        target_partition: str,
        claim_token: str,
        fenced: bool,
        vector_field: str | None,
        embedder: Any,
        embedder_reference: str | None,
        embedder_fingerprint: Mapping[str, str | None] | None,
        quota_reservation_id: str | None,
    ) -> None:
        content_sha256 = metadata.get("content_sha256")
        claimed_content = False
        # The copy's own object of the original, once made, and whether its
        # catalog row may exist: until then, a failure deletes the object.
        own_object: str | None = None
        row_may_exist = False
        try:
            if content_sha256:
                # Let the transaction finish before releasing this copy's unique
                # token, even when cancellation races its commit.
                claim = asyncio.create_task(
                    self._document_repo.claim_content_sha256(
                        file_id=target_file_id,
                        partition=target_partition,
                        content_sha256=content_sha256,
                        claim_token=claim_token,
                    )
                )
                claimed_content = True
                cancelled = await wait_out(claim)
                conflicting_file_id = claim.result()
                if conflicting_file_id is not None:
                    claimed_content = False
                    raise ConflictError(
                        f"This document already exists in partition '{target_partition}'.",
                        code="DOCUMENT_CONTENT_EXISTS",
                        existing_file_id=conflicting_file_id,
                    )
                if cancelled is not None:
                    raise cancelled
            # Checked under the target's fence, which no upload can hold
            # meanwhile: the insert below would otherwise add these chunks to
            # the file already there, and its catalog write refuse the row.
            if await self._document_repo.file_exists_in_partition(file_id=target_file_id, partition=target_partition):
                raise target_exists(target_file_id, target_partition)
            # The source holds no fence, so copies of one file can run side by
            # side; it must be free before the read and unchanged after it.
            revision = await self._document_repo.file_revision(file_id, partition) if fenced else None
            await self._file_fences.check_free(partition=partition, file_id=file_id, own_holder_id=claim_token)
            rows = await self._vector_store.query_chunks_by_filter(
                self._collection,
                {"partition": partition, "file_id": file_id},
                output_fields=["*"],
            )
            # The source's record, embedder included, still describes vectors copied
            # as they are. Read before the check below, so a replace finishing in
            # between is refused instead of lending its record to the old vectors.
            indexation_config = await self._document_repo.get_indexation_config(file_id, partition)
            await self._file_fences.check_unchanged(
                partition=partition,
                file_id=file_id,
                before=source_file_metadata,
                read_again=lambda: self._document_repo.get_file_metadata(file_id, partition),
                own_holder_id=claim_token,
            )
            if fenced and revision != await self._document_repo.file_revision(file_id, partition):
                raise changed_during_copy(file_id, partition)
            # A failed replacement can leave both generations in the vector store.
            source_stamp = parse_indexed_at(source_file_metadata.get("indexed_at"))
            if source_stamp is not None:
                current = [row for row in rows if parse_indexed_at(row.get("indexed_at")) == source_stamp]
                # An older file's unmarked chunks can all differ from a backfilled
                # catalog time, so then only marked chunks can be told to be stale.
                rows = current or [row for row in rows if chunk_generation(row) is None]
            if not rows:
                raise DocumentNotFoundError(f"No indexed chunks found for file '{file_id}' in partition '{partition}'.")

            public_metadata = strip_internal_metadata(metadata)
            indexed_at = datetime.now(UTC)
            file_metadata = dict(source_file_metadata)
            file_metadata.update(public_metadata)
            file_metadata["indexed_at"] = indexed_at.isoformat()
            own_object = await self._copy_original(
                source_file_metadata, (partition, file_id), target_partition, target_file_id
            )
            if own_object is not None:
                # So deleting either file never takes the other's original.
                file_metadata["object_key"] = own_object
                file_metadata["source"] = self._upload_store.source_for(own_object)
            entities = []
            for row in rows:
                entity = strip_internal_metadata(row)
                entity.pop("_id", None)
                entity.update(public_metadata)
                if own_object is not None:
                    entity["object_key"] = own_object
                    entity["source"] = file_metadata["source"]
                entity["indexed_at"] = indexed_at.isoformat()
                # Marks this copy's chunks, so a copy that fails removes exactly them.
                entity[INDEXING_TASK_ID_METADATA_KEY] = claim_token
                entities.append(entity)

            catalog_kwargs: dict[str, Any] = {}
            recorded_field = (indexation_config or {}).get("embedder_vector_field")
            if vector_field is not None and await self._move_to_vector_field(
                entities, vector_field, embedder, recorded_field
            ):
                indexation_config = {
                    **(indexation_config or {}),
                    **self._copy_provenance(entities, vector_field, embedder, embedder_reference),
                }
                if embedder_fingerprint is not None:
                    catalog_kwargs["embedder_fingerprint"] = embedder_fingerprint
            if indexation_config is not None:
                catalog_kwargs["indexation_config"] = indexation_config
            if fenced:
                catalog_kwargs["fence_holder_id"] = claim_token
            refused = False
            try:
                await self._insert_entities(entities, protected_metadata=file_metadata)
                row_may_exist = True
                inserted = await self._document_repo.add_file_to_partition(
                    file_id=target_file_id,
                    partition=target_partition,
                    file_metadata=file_metadata,
                    user_id=user.get("id") if user else None,
                    relationship_id=file_metadata.get("relationship_id"),
                    parent_id=file_metadata.get("parent_id"),
                    content_sha256=content_sha256,
                    indexed_at=indexed_at,
                    chunk_count=len(entities),
                    quota_reservation_id=quota_reservation_id,
                    # A copy holds its slot in the request, with no task to keep
                    # it live, so a long copy can outlast the sweep's grace.
                    recheck_quota_if_slot_gone=True,
                    # IndexingService.copy_file creates the target before the
                    # copy starts: a missing one here was deleted meanwhile.
                    require_existing_partition=True,
                    **catalog_kwargs,
                )
                # A refusal, not a success: the target appeared (without fences,
                # nothing kept it free since the check) or its partition went.
                # The row that won can be deleted before the recheck: a partition
                # still there means the refusal was that row's. A row implies its
                # partition (a foreign key), so the partition alone answers.
                if not inserted:
                    refused = True
                    if await self._target_is_there(target_file_id, target_partition):
                        raise target_exists(target_file_id, target_partition)
                    raise PartitionNotFoundError(f"Partition '{target_partition}' no longer exists.")
            except (Exception, asyncio.CancelledError) as exc:
                # A large file is inserted in several requests, so a failure or
                # a cancel can come part way through them. Also a copy stopped
                # because its target fence was lost: the vectors it inserted,
                # all marked with its token, go with it, and so does its own
                # original, unless its catalog row committed after all (a
                # failure at the commit itself), which must keep both. A refused
                # insert, or a catalog write that never began, is known not to
                # have committed: no lookup can say otherwise.
                # Shielded, as the cancel that stopped the copy would otherwise
                # stop this too: an anyio cancel scope (an MCP tool call)
                # cancels every await of the cancelled task.
                nothing_written = not row_may_exist or refused or isinstance(exc, CatalogWriteNotStartedError)

                async def settle() -> None:
                    nonlocal row_may_exist
                    if nothing_written or not await self._copy_committed(
                        target_file_id, target_partition, indexed_at, fenced=fenced
                    ):
                        row_may_exist = False
                        await self._cleanup_submitted_vectors(
                            claim_token, metadata={"file_id": target_file_id}, partition=target_partition
                        )

                settling = asyncio.ensure_future(settle())
                cancelled = await wait_out(settling)
                if (error := settling.exception()) is not None:
                    raise error from exc
                if cancelled is not None and not isinstance(exc, asyncio.CancelledError):
                    raise cancelled from exc
                raise
        except BaseException:
            if own_object is not None and not row_may_exist:
                await self._upload_store.discard(own_object)
            raise
        finally:
            if claimed_content:
                release = asyncio.create_task(
                    self._document_repo.release_content_sha256_claim(
                        file_id=target_file_id,
                        partition=target_partition,
                        content_sha256=content_sha256,
                        claim_token=claim_token,
                    )
                )
                cancelled = await wait_out(release)
                try:
                    release.result()
                except Exception as exc:
                    logger.warning("Copy claim release failed", file_id=target_file_id, error_type=type(exc).__name__)
                if cancelled is not None:
                    raise cancelled

    async def _target_is_there(self, file_id: str, partition: str) -> bool:
        if self._partition_repo is not None:
            return await self._partition_repo.partition_exists(partition)
        return await self._document_repo.file_exists_in_partition(file_id=file_id, partition=partition)

    async def _copy_original(
        self, source_row: Mapping[str, Any], source: tuple[str, str], partition: str, file_id: str
    ) -> str | None:
        """Copy the source file's original to the copy's own key, and return that key.

        ``None`` when there is nothing to copy: no store, a row naming no
        object the store keeps (a ``source`` from an older ``DATA_DIR``, an
        ``originals/`` key stored for another file than ``source``), an upload
        stored with ``SAVE_UPLOADED_FILES=false`` (deleted once indexed,
        gone or about to be), or an original already gone. The copy then keeps
        its source's ``object_key`` and ``source``, as copies always kept the
        ``source``.
        A target partition or file id too long for a key is refused (400)
        before anything is written.
        """
        store = self._upload_store
        if store is None:
            return None
        # Checked whatever the source holds, as at upload: an id too long for
        # a key is refused even when there is no original to copy.
        object_keys.original_key(partition, file_id, object_keys.new_upload_id())
        # An original stored for another file is never the source's to copy.
        source_key = store.key_of(source_row, partition=source[0], file_id=source[1])
        if source_key is None or object_keys.parse_key(source_key).prefix == object_keys.UPLOADS:
            return None
        key = object_keys.original_key(
            partition, file_id, object_keys.new_upload_id(), object_keys.suffix_of(source_key)
        )
        try:
            await store.copy(source_key, key)
        except ObjectNotFoundError:
            return None
        except BaseException:
            # A copy cancelled once its object is written (a filesystem copy
            # runs to its end in a thread) raises before copy_file learns the
            # key, so the object goes here.
            await store.discard(key)
            raise
        return key

    async def _copy_committed(self, file_id: str, partition: str, indexed_at: datetime, *, fenced: bool) -> bool:
        """Whether this copy's catalog row is in, told apart from any other by its ``indexed_at``.

        An answer the database can't give counts as committed: vectors left
        without a row are an orphan the reconciliation removes, while a row
        left without its vectors would show a file with nothing to search.
        """
        try:
            async with asyncio.timeout(self._timeout):
                if fenced:
                    row = await self._document_repo.get_file_metadata(file_id, partition, wait_for_writer=True)
                else:
                    row = await self._document_repo.get_file_metadata(file_id, partition, wait_for_insert=True)
        except Exception as exc:  # noqa: BLE001 - kept vectors are the recoverable side
            logger.warning(
                "Could not tell whether a failed copy committed; keeping its vectors",
                file_id=file_id,
                partition=partition,
                error=str(exc),
            )
            return True
        recorded = (row or {}).get("indexed_at")
        return recorded is not None and datetime.fromisoformat(recorded) == indexed_at

    async def _move_to_vector_field(
        self,
        entities: list[dict[str, Any]],
        vector_field: str,
        embedder: Any,
        recorded_field: str | None = None,
    ) -> bool:
        """Give copied chunks a vector in ``vector_field`` and in no other field.

        A partition only searches its embedder's field, so a chunk copied from a
        partition on another embedder is re-embedded from its stored text.
        Returns whether any chunk was.

        A vector already in ``vector_field`` is reused only when the source file
        is recorded there (``recorded_field``). An embedder swap leaves the old
        field's vectors behind: after one, the chunks hold vectors in both
        fields, and the old ones may come from a model the endpoint was since
        edited away from — while the file's record names the new field, so
        copying them under it would make a later swap skip a file with nothing
        in the field it searches. For a file recorded in no field — indexed
        before the record existed — whether a vector is there is all there is
        to go on.
        """
        reuse = recorded_field is None or recorded_field == vector_field
        missing = [entity for entity in entities if not reuse or entity.get(vector_field) is None]
        if missing:
            vectors = await embedder.embed([entity.get("text") or "" for entity in missing])
            await self._vector_store.ensure_vector_field(vector_field, len(vectors[0]))
            for entity, vector in zip(missing, vectors, strict=True):
                entity[vector_field] = vector
        for entity in entities:
            for key in [key for key in entity if is_vector_field_key(key) and key != vector_field]:
                del entity[key]
        return bool(missing)

    @staticmethod
    def _copy_provenance(
        entities: list[dict[str, Any]], vector_field: str, embedder: Any, embedder_reference: str | None
    ) -> dict[str, Any]:
        """The embedder record of a copy that was re-embedded: the target's, not the source's."""
        provenance = embedder_provenance(embedder, embedder_reference, vector_field)
        if provenance["embedder_dimension"] is None:
            # An embedder that does not report its width: the vectors it just made do.
            widths = {len(entity[vector_field]) for entity in entities}
            if len(widths) == 1:
                provenance["embedder_dimension"] = widths.pop()
        return provenance

    async def _upsert_entities(
        self,
        entities: list[dict[str, Any]],
        *,
        protected_metadata: Mapping[str, Any],
    ) -> None:
        upsert_entities = getattr(self._vector_store, "upsert_entities", None)
        if upsert_entities is None:
            raise TypeError("vector_store must expose upsert_entities for file metadata mutations")
        await upsert_entities(entities, self._collection, protected_metadata=protected_metadata)

    async def _insert_entities(
        self,
        entities: list[dict[str, Any]],
        *,
        protected_metadata: Mapping[str, Any],
    ) -> None:
        insert_entities = getattr(self._vector_store, "insert_entities", None)
        if insert_entities is None:
            raise TypeError("vector_store must expose insert_entities for file copy mutations")
        await insert_entities(entities, self._collection, protected_metadata=protected_metadata)
