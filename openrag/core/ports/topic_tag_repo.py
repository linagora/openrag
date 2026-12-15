"""Topic tag repository interface."""

from __future__ import annotations

from abc import ABC, abstractmethod


class TopicTagRepository(ABC):
    """CRUD operations for document topic tags."""

    @abstractmethod
    async def bulk_insert(self, tags: list[dict]) -> int: ...

    @abstractmethod
    async def get_by_document(self, document_id: str, partition: str) -> list[dict]: ...

    @abstractmethod
    async def delete_by_document(self, document_id: str, partition: str) -> int: ...

    @abstractmethod
    async def replace_for_queue_attempt(
        self,
        document_id: str,
        partition: str,
        tags: list[str],
        *,
        job_id: str,
        attempt: int,
        owner: str,
    ) -> bool:
        """Replace a document's tags with *tags*, only while the queue attempt holds its job.

        The attempt holds the job while its ``jobs`` row still carries the
        fencing token ``(attempt, owner)`` and is running. The check, the
        delete and the insert are one statement, so a successor that reclaims
        the job can't write its tags between them. Returns ``False``, having
        changed nothing, when the attempt no longer holds the job.
        """

    @abstractmethod
    async def search(self, partition: str, tag: str, top_k: int = 10) -> list[dict]: ...
