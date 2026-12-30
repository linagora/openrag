"""Document repository interface."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from core.models.catalog import DocumentRecord


@dataclass(frozen=True, slots=True)
class ContentClaimLease:
    """Versioned content reservation eligible for orphan recovery."""

    file_id: str
    partition: str
    content_sha256: str
    claim_token: str
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class IndexedCorpusState:
    """Catalog identity and optional bounded IDs from one consistent snapshot."""

    count: int
    digest: str
    document_ids: tuple[str, ...] = ()
    document_ids_truncated: bool = False


@dataclass(frozen=True, slots=True)
class SweepFileState:
    """One file as the orphan sweep sees it, read in a single statement.

    ``indexed_at`` is the catalog row's, ``None`` when the file has no row.
    ``busy`` says something may still write the file's chunks or commit its
    row: an unfinished job of the file, of any backend, or a fence row,
    expired or not, since a catalog commit checks who holds the fence, not
    whether it has expired.

    ``stale_fence`` marks a file not busy only because a stale fence was
    counted as gone, which a read that removes nothing does. Its holder may be
    committing: the removal would wait for that commit and then see its row.
    Never set once the stale fences are removed.
    """

    indexed_at: datetime | None
    busy: bool
    stale_fence: bool = False


class DocumentRepository(ABC):
    """CRUD operations for documents."""

    async def catalog_write_landed(
        self, partition: str, file_id: str, holder_id: str | None, indexed_at: datetime | None
    ) -> bool | None:
        """Return a settled write outcome, or None when cleanup cannot be proven safe."""
        return None

    @abstractmethod
    async def get_indexed_documents(self, keys: Collection[tuple[str, str]]) -> dict[tuple[str, str], datetime]:
        """Return existing (partition, file_id) keys and their indexing times.

        Implementations must perform a fresh, batched lookup and propagate errors.
        """
        raise NotImplementedError

    @abstractmethod
    async def get_indexed_versions(
        self, keys: Collection[tuple[str, str]]
    ) -> dict[tuple[str, str], tuple[datetime, int | None]]:
        """Like ``get_indexed_documents``, with each file's ``chunk_count`` (None when unknown) from the same read."""
        raise NotImplementedError

    @abstractmethod
    async def list_indexed_documents(
        self, partition: str, *, before: datetime, after: str | None = None, limit: int = 500
    ) -> list[str]:
        """Keyset page of file IDs indexed before a cutoff, ordered by file ID."""
        raise NotImplementedError

    @abstractmethod
    async def get_sweep_states(
        self,
        keys: Collection[tuple[str, str]],
        *,
        stale_fence_seconds: float,
        drop_stale_fences: bool = False,
    ) -> dict[tuple[str, str], SweepFileState]:
        """Return the state of every requested (partition, file_id), for the orphan sweep.

        A fence expired more than ``stale_fence_seconds`` ago, on a file with
        no unfinished job, is stale: its holder stopped renewing long ago. With
        ``drop_stale_fences`` those rows are removed first, and their holders
        can no longer commit. Without it nothing is written, and a stale fence
        doesn't make its file busy but sets ``stale_fence``: the answer is what
        a removal would see, unless that fence's holder commits first.
        Every state is then read in one statement, so a job that commits and
        settles meanwhile is seen either running or committed, never finished
        without its row. A file not ``busy`` there, once its stale fences are
        removed, can't have its current chunks committed later by whoever
        wrote them.
        """
        raise NotImplementedError

    @abstractmethod
    async def get_indexed_corpus_state(
        self,
        partition: str,
        *,
        document_ids_limit: int = 0,
    ) -> IndexedCorpusState:
        """Return corpus identity and optional bounded IDs from one snapshot."""
        raise NotImplementedError

    @abstractmethod
    async def create_document(self, doc: DocumentRecord) -> DocumentRecord: ...

    @abstractmethod
    async def get_document(self, document_id: str) -> DocumentRecord | None: ...

    @abstractmethod
    async def list_documents(
        self,
        partition: str | list[str] | None = None,
        status: str | None = None,
        offset: int = 0,
        limit: int = 50,
    ) -> list[DocumentRecord]: ...

    @abstractmethod
    async def update_document(self, document_id: str, **fields: Any) -> DocumentRecord | None: ...

    @abstractmethod
    async def delete_document(self, document_id: str) -> bool:
        """Delete one file by ``file_id``, in whichever partition holds it first.

        Cancels no queue job of the file: a deployment with the queue deletes
        through ``remove_file_from_partition``, which cancels them in its
        transaction, so none is left to index the deleted file (#1604).
        """

    @abstractmethod
    async def delete_documents_by_partition(self, partition: str) -> int:
        """Delete every file of a partition, keeping the partition.

        Cancels no queue job, as ``delete_document``: the partition's delete
        (``PartitionRepository.delete_partition``) is the one that does.
        """

    @abstractmethod
    async def count_documents(self, partition: str | list[str] | None = None, status: str | None = None) -> int: ...

    @abstractmethod
    async def file_exists_in_partition(self, file_id: str, partition: str) -> bool: ...

    @abstractmethod
    async def get_indexed_by_job(self, file_id: str, partition: str) -> str | None:
        """The queue job whose commit wrote the file's catalog row, if one did.

        A queue attempt that finds its own job id here was preceded by one
        that committed and died before settling: it settles ``COMPLETED``
        without indexing again (IDX_03B_SPEC R8).
        """

    async def file_revision(self, file_id: str, partition: str) -> str | None:
        """Opaque catalog revision for detecting edits during a fenced copy."""
        return None

    @abstractmethod
    async def get_file_metadata(
        self, file_id: str, partition: str, *, wait_for_writer: bool = False, wait_for_insert: bool = False
    ) -> dict[str, Any] | None:
        """Return file metadata with authoritative partition and ISO indexed_at columns."""
        ...

    @abstractmethod
    async def referenced_object_keys(self, sources_by_key: Mapping[str, Sequence[str]]) -> set[str]:
        """The keys of ``sources_by_key`` that a catalog row still names.

        A row names a key by its ``object_key``; a row written before the key
        was recorded, by its ``source``, any of the values ``sources_by_key``
        maps the key to (``ObjectStore.sources_for``). A copy made before copies got their own object names its
        source's, so an uploaded original is only deleted once no row names it.
        """
        ...

    @abstractmethod
    async def list_partition_originals(self, partition: str) -> list[dict[str, str | None]]:
        """The distinct ``object_key`` and ``source`` pairs of a partition's files."""
        ...

    @abstractmethod
    async def list_file_locators(
        self, *, after: tuple[str, str] | None = None, limit: int = 1000
    ) -> list[dict[str, str | None]]:
        """One page of every file's ``file_id``, ``partition``, ``object_key`` and ``source``.

        Ordered by file id, then partition; ``after`` is the ``(file_id,
        partition)`` of the last row of the previous page. An empty page ends
        the listing.
        """
        ...

    @abstractmethod
    async def get_indexation_config(self, file_id: str, partition: str) -> dict[str, Any] | None:
        """Return the config snapshot, embedder included, one catalog row was indexed with."""
        ...

    @abstractmethod
    async def list_file_embedders(self, partition: str) -> list[dict]:
        """Where each file of *partition* was embedded, ordered by ``file_id``.

        ``[{"file_id", "embedder_model_name", "embedder_vector_field"}]``, read
        from the per-file ``indexation_config`` snapshot; either value is
        ``None`` when the file predates it being recorded.
        """
        ...

    @abstractmethod
    async def record_file_embedder(self, file_id: str, partition: str, provenance: dict) -> bool:
        """Merge *provenance* into the file's ``indexation_config`` snapshot.

        Only the embedder keys change; the rest of the snapshot describes how
        the file was parsed and chunked, which a re-embed does not redo.
        Returns ``False`` when the file no longer exists.
        """
        ...

    @abstractmethod
    async def mark_file_independently_indexed(
        self, file_id: str, partition: str, *, queue_attempt: tuple[str, int, str] | None = None
    ) -> bool:
        """Protect a file from workspace-owned cleanup.

        ``queue_attempt`` is ``(job_id, attempt, lease_owner)`` for a queue
        worker: refused with ``FileFenceLostError``, changing nothing, unless
        that attempt still holds the file's fence and the job.
        """
        ...

    @abstractmethod
    async def finalize_file_workspace_ownership(
        self,
        file_id: str,
        partition: str,
        workspace_ids: list[str],
        *,
        queue_attempt: tuple[str, int, str] | None = None,
    ) -> bool:
        """Transfer a new upload to its workspaces only if all attachments remain.

        ``queue_attempt``: as :meth:`mark_file_independently_indexed`.
        """
        ...

    @abstractmethod
    async def get_content_sha256(self, file_id: str, partition: str) -> str | None: ...

    @abstractmethod
    async def claim_content_sha256(
        self,
        *,
        file_id: str,
        partition: str,
        content_sha256: str,
        claim_token: str,
        replace: bool = False,
        _connection: Any | None = None,
    ) -> str | None:
        """Reserve content and return the conflicting file ID when occupied."""
        ...

    @abstractmethod
    async def get_recoverable_content_sha256_claim(
        self,
        *,
        partition: str,
        content_sha256: str,
    ) -> ContentClaimLease | None:
        """Return an aged indexing lease that may be orphaned."""
        ...

    @abstractmethod
    async def release_recoverable_content_sha256_claim(self, lease: ContentClaimLease) -> bool:
        """Release the lease only if its owner and version are unchanged."""
        ...

    @abstractmethod
    async def renew_content_sha256_claim(
        self,
        *,
        file_id: str,
        partition: str,
        content_sha256: str,
        claim_token: str,
    ) -> bool:
        """Extend an active content claim owned by this indexing attempt."""
        ...

    @abstractmethod
    async def release_content_sha256_claim(
        self,
        *,
        file_id: str,
        partition: str,
        content_sha256: str,
        claim_token: str,
        _connection: Any | None = None,
    ) -> None: ...

    @abstractmethod
    async def get_file_ids_by_relationship(self, partition: str, relationship_id: str) -> list[str]: ...

    @abstractmethod
    async def get_ancestor_file_ids(
        self, partition: str, file_id: str, max_ancestor_depth: int | None = None
    ) -> list[str]: ...
