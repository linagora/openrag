"""Periodic, cluster-elected recovery for durable indexing queue jobs."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any
from uuid import uuid4

from core.ports.job_repo import JobRepository, QueueSweepResult
from core.utils.logging import get_logger
from services.workers.indexing_callback import send_indexing_callback

logger = get_logger()


class QueueSweeper:
    """Run bounded queue recovery from any API or worker process.

    PostgreSQL's transaction advisory lock elects one process for each round.
    API processes keep recovery available when the worker pool is scaled to
    zero, while the detached task tracker runs the same sweeper on workers.
    """

    def __init__(
        self,
        job_repo: JobRepository,
        *,
        interval_seconds: float = 30.0,
        batch_size: int = 100,
        retention_seconds: int = 30 * 24 * 60 * 60,
        document_repo=None,
        vector_store=None,
        collection: str = "default",
        callback_retry_limit: int = 10,
        sleep: Callable[[float], object] = asyncio.sleep,
        originals_cleaner: Any = None,
    ) -> None:
        if (
            interval_seconds <= 0
            or batch_size < 1
            or retention_seconds < 0
            or not collection
            or callback_retry_limit < 1
        ):
            raise ValueError("Invalid queue sweeper interval, batch size, or retention window.")
        self._job_repo = job_repo
        self._document_repo = document_repo
        self._vector_store = vector_store
        self._collection = collection
        self._interval_seconds = interval_seconds
        self._batch_size = batch_size
        self._retention_seconds = retention_seconds
        self._callback_retry_limit = callback_retry_limit
        self._callback_owner = uuid4().hex
        self._sleep = sleep
        self._originals_cleaner = originals_cleaner
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="indexing-queue-sweeper")

    async def close(self) -> None:
        task, self._task = self._task, None
        if task is None:
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    async def run_once(self) -> QueueSweepResult:
        """Run one sweep round, usable by tests and worker health hooks."""
        result = await self._job_repo.sweep_queue_jobs(
            batch_size=self._batch_size,
            retention_seconds=self._retention_seconds,
        )
        await self._publish_committed_queue_revisions()
        await self._drain_vector_cleanups()
        await self._deliver_terminal_callbacks()
        await self._replay_external_cleanups()
        return result

    async def _publish_committed_queue_revisions(self) -> None:
        if self._document_repo is None or self._vector_store is None:
            return
        get_pending = getattr(self._document_repo, "get_pending_queue_catalog_publications_batch", None)
        publish_guarded = getattr(self._document_repo, "run_with_committed_queue_revision", None)
        publish = getattr(self._vector_store, "publish_staged_attempt", None)
        if not callable(get_pending) or not callable(publish_guarded) or not callable(publish):
            return

        revisions = await get_pending(limit=self._batch_size)
        for revision in revisions:
            try:
                if not await self._vector_store.collection_exists(self._collection):
                    continue

                async def publish_revision(revision=revision) -> int:
                    return await publish(
                        partition=revision["partition_name"],
                        file_id=revision["file_id"],
                        task_id=revision["job_id"],
                        attempt=int(revision["attempt"]),
                        collection=self._collection,
                    )

                result = await publish_guarded(
                    job_id=revision["job_id"],
                    partition=revision["partition_name"],
                    file_id=revision["file_id"],
                    attempt=int(revision["attempt"]),
                    operation=publish_revision,
                )
                if result is None:
                    continue
            except Exception as exc:  # noqa: BLE001 - retain pending publication for the next sweep
                logger.warning(
                    "Committed queue vectors remain unpublished after a failed recovery attempt",
                    task_id=revision.get("job_id"),
                    file_id=revision.get("file_id"),
                    error=str(exc),
                )

    async def _drain_vector_cleanups(self) -> None:
        if self._document_repo is None or self._vector_store is None:
            return
        cleanups = await self._document_repo.get_pending_queue_vector_cleanups_batch(limit=self._batch_size)
        for cleanup in cleanups:
            try:
                collection = cleanup["collection_name"]
                if await self._vector_store.collection_exists(collection):
                    await self._vector_store.delete(cleanup["chunk_ids"], collection)
                await self._document_repo.complete_queue_vector_cleanup(int(cleanup["id"]))
            except Exception as exc:  # noqa: BLE001 - retain journal rows until deletion succeeds
                logger.warning(
                    "Queue vector cleanup remains pending after a failed attempt",
                    cleanup_id=cleanup.get("id"),
                    job_id=cleanup.get("job_id"),
                    error=str(exc),
                )

    async def _deliver_terminal_callbacks(self) -> None:
        claim = getattr(self._job_repo, "claim_terminal_queue_callbacks", None)
        settle = getattr(self._job_repo, "settle_terminal_queue_callback", None)
        if claim is None or settle is None:
            return
        deliveries = await claim(owner=self._callback_owner, limit=self._batch_size)
        for delivery in deliveries:
            delivered = await send_indexing_callback(
                delivery.callback_url,
                delivery.partition,
                delivery.file_id,
                "error",
                delivery.metadata,
                callback_token=delivery.callback_token,
                idempotency_key=f"queue-job-terminal:{delivery.job_id}",
            )
            await settle(
                job_id=delivery.job_id,
                owner=self._callback_owner,
                delivered=delivered,
                max_attempts=self._callback_retry_limit,
            )

    async def _replay_external_cleanups(self) -> None:
        claim = getattr(self._job_repo, "claim_external_cleanups", None)
        complete = getattr(self._job_repo, "complete_external_cleanup", None)
        retry = getattr(self._job_repo, "retry_external_cleanup", None)
        if not callable(claim) or not callable(complete) or not callable(retry):
            return
        kinds = []
        if self._originals_cleaner is not None:
            kinds.append("uploaded_object")
        if self._vector_store is not None:
            kinds.append("staged_vectors")
        if not kinds:
            return
        owner = f"queue-sweeper:{uuid4().hex}"
        cleanups = await claim(owner=owner, limit=self._batch_size, kinds=kinds)
        for cleanup in cleanups:
            cleanup_id = cleanup["id"]
            try:
                kind = cleanup["kind"]
                target = cleanup["target"]
                if kind == "uploaded_object":
                    object_key = target.get("object_key")
                    if object_key:
                        await self._originals_cleaner.delete_unreferenced([object_key], strict=True, strict_delete=True)
                else:
                    collection = cleanup["collection_name"] or self._collection
                    if await self._vector_store.collection_exists(collection):
                        await self._vector_store.delete_by_filter(target)
                await complete(cleanup_id=cleanup_id, owner=owner)
            except asyncio.CancelledError:
                await retry(cleanup_id=cleanup_id, owner=owner)
                raise
            except Exception as exc:  # noqa: BLE001 - a later elected round retries the durable handoff
                await retry(cleanup_id=cleanup_id, owner=owner)
                logger.warning(
                    "Queue external cleanup failed; it will be replayed on a later round",
                    cleanup_id=cleanup_id,
                    kind=cleanup["kind"],
                    error=str(exc),
                )

    async def _run(self) -> None:
        while True:
            try:
                result = await self.run_once()
                if result.lock_acquired and any(
                    (result.requeued, result.poisoned, result.cancelled, result.released_slots, result.purged)
                ):
                    logger.info(
                        "Recovered indexing queue resources",
                        requeued=result.requeued,
                        poisoned=result.poisoned,
                        cancelled=result.cancelled,
                        released_slots=result.released_slots,
                        purged=result.purged,
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - recovery must not stop API readiness
                logger.warning("Indexing queue sweep failed; it will retry on the next round", error=str(exc))
            await self._sleep(self._interval_seconds)
