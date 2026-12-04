"""File fence repository interface (#1430).

One fence per ``(partition, file_id)``, held by at most one operation at a
time: indexing (a new file or a replace) or a delete. Metadata updates and
copies don't take one yet. The fence lives in the catalog database, so it holds
for every process that shares it, whatever runs the operation.

The holder id is the fencing token. An indexing fence is held by its task id
and released by whichever process settles the task, so it is a row with an
expiry rather than a lock tied to one connection. The catalog write that makes
a file visible checks, in its own transaction, that it still holds the fence
(``DocumentRepository.add_file_to_partition`` and ``update_file_in_partition``
with ``fence_holder_id``), so an operation that lost its fence never commits.

Every time is the database's ``now()``, never the caller's clock.
"""

from __future__ import annotations

from abc import ABC, abstractmethod

from core.models.catalog import FileFence, FileFenceKind


class FileFenceRepository(ABC):
    @abstractmethod
    async def acquire(
        self,
        *,
        partition: str,
        file_id: str,
        kind: FileFenceKind,
        holder_id: str,
        ttl_seconds: float,
    ) -> FileFence:
        """Take the fence if it is free, and return whoever holds it now.

        The caller holds the fence when the returned ``holder_id`` is its own.
        A fence is free when nobody holds it, when its lease has expired and
        its holder is not an unfinished Postgres queue job, or when it is an
        ``INDEX`` fence whose task's ``jobs`` row is terminal. When the fence
        becomes free, a waiting Postgres queue job takes priority over
        new indexing and metadata operations. Acquiring again with the same
        ``holder_id`` renews the lease. The partition row must exist.
        """

    @abstractmethod
    async def take_over(
        self,
        *,
        partition: str,
        file_id: str,
        kind: FileFenceKind,
        holder_id: str,
        expected_holder_id: str,
        ttl_seconds: float,
    ) -> bool:
        """Replace the holder, only if it is still ``expected_holder_id``.

        For a delete, which wins over indexing: the indexing task's catalog
        write then finds it no longer holds the fence and writes nothing.
        Waits for a catalog write that holds the fence to commit first.
        """

    @abstractmethod
    async def renew(
        self,
        *,
        partition: str,
        file_id: str,
        holder_id: str,
        ttl_seconds: float,
        queue_attempt: int | None = None,
        queue_owner: str | None = None,
    ) -> bool:
        """Extend the lease; queue renewals also require the live attempt."""

    @abstractmethod
    async def renew_all(self, fences: list[tuple], *, ttl_seconds: float) -> int:
        """Extend held legacy or queue fences in one statement.

        Queue tuples also include ``(attempt, owner)``. Returns how many were
        renewed. A fence an attempt lost is skipped, as is one a catalog
        commit has locked right now.
        """

    @abstractmethod
    async def release(
        self,
        *,
        partition: str,
        file_id: str,
        holder_id: str,
        queue_attempt: int | None = None,
        queue_owner: str | None = None,
    ) -> bool:
        """Drop the fence if its holder is current; queue releases also require the live attempt."""

    @abstractmethod
    async def get(self, *, partition: str, file_id: str) -> FileFence | None:
        """The current fence, expired or not, or ``None``."""
