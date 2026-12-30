"""Transitional port for the indexing dispatch operations.

``IndexingService`` (Phase 8D.1) owns the business logic around file
ingestion — format/quota/existence checks, metadata assembly, workspace
validation — but the heavy lifting (serialize → chunk → embed → insert)
still runs inside the ``Indexer`` Ray actor, and task bookkeeping lives
in the ``TaskStateManager`` Ray actor. Phase 9 removes that Ray
indirection.

Defining the operations the service needs on a dedicated port keeps
``IndexingService`` Ray-free (8H: no Ray import / remote call under
``services/orchestrators/``). A small shim in ``services/storage/``
adapts the two Ray actors to this interface during the shim period;
Phase 9 swaps it for a direct pipeline call and deletes the shim.

No Ray / pymilvus / LangChain types leak across this boundary — only
plain dicts and strings.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping

    from core.embeddings.embedder import Embedder


class IndexingDispatcher(ABC):
    """Operations the indexing orchestrator needs from the worker layer."""

    @abstractmethod
    async def dispatch_indexing(
        self,
        *,
        path: str,
        metadata: dict,
        partition: str,
        user: dict | None,
        workspace_ids: list[str] | None,
        replace: bool,
        indexation_config: dict | None = None,
        embedder_name: str | None = None,
        callback_url: str | None = None,
        callback_token: str | None = None,
        require_existing_partition: bool = False,
        allow_legacy_require_existing_partition_retry: bool = False,
        task_id: str | None = None,
    ) -> str:
        """Queue an (re)indexing job, register its task state, return its id.

        ``task_id`` lets the caller name the task; a quota-capped upload passes
        the id of the file slot it reserved, which the worker's catalog insert
        then consumes (#664). ``None`` mints a fresh id.

        A ``replace`` indexes the previous version's metadata too
        (:func:`core.utils.consts.metadata_kept_on_replace`), under the keys of
        ``metadata``. It is read once the task is admitted (on the queue, by
        the worker, once the job holds the file), so a delete of the file
        either ends before the read or stops the task, and under the file's
        fence when there is one (``FILE_FENCES=postgres``). The task's
        details and the callback keep ``metadata`` alone: the callback echoes
        what the caller sent.
        """
        ...

    @abstractmethod
    async def delete_file(self, file_id: str, partition: str) -> None:
        """Delete a file's chunks via the worker layer."""
        ...

    @abstractmethod
    async def update_file_metadata(
        self,
        file_id: str,
        metadata: dict,
        partition: str,
        user: dict | None,
    ) -> None:
        """Upsert file metadata in place (no re-embedding)."""
        ...

    @abstractmethod
    async def copy_file(
        self,
        file_id: str,
        metadata: dict,
        partition: str,
        user: dict | None,
        *,
        vector_field: str | None = None,
        embedder: Embedder | None = None,
        embedder_reference: str | None = None,
        embedder_fingerprint: Mapping[str, str | None] | None = None,
        deduplicate: bool = False,
        quota_reservation_id: str | None = None,
    ) -> None:
        """Copy a file's chunks into another partition / file id.

        With ``deduplicate``, the source's content hash is read with its
        snapshot and claimed for the target, whatever ``metadata`` carries.

        ``quota_reservation_id`` names the file slot reserved for the copy; the
        catalog insert consumes it (#664).

        With ``vector_field``, the copy's vectors end up in that field only,
        re-embedded with ``embedder`` where the source has none there. A copy
        that re-embeds records ``embedder_reference`` as its embedder, and is
        refused if that endpoint no longer matches ``embedder_fingerprint``.
        """
        ...

    @abstractmethod
    async def get_task_state(self, task_id: str) -> str | None:
        """Current task state, or ``None`` if the task is unknown."""
        ...

    @abstractmethod
    async def get_task_error(self, task_id: str) -> str | None:
        """Stored traceback for a failed task, or ``None``."""
        ...

    @abstractmethod
    async def get_task_error_reason(self, task_id: str) -> str | None:
        """Canonical failure reason for a failed task, or ``None``."""
        ...

    @abstractmethod
    async def cancel_task(self, task_id: str) -> bool:
        """Cancel a running/queued task.

        Returns ``False`` when the task cannot be cancelled, ``True`` once
        the cancel signal has been sent.
        """
        ...
