"""Submit indexing to Postgres. The API never starts or contacts a worker here."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

from core.config.indexation_pipeline import IndexationPipelineConfig
from core.indexing.file_fences import indexing_in_progress
from core.models.catalog import (
    QUEUE_CONTENT_CLAIM_TOKEN_PREFIX,
    TERMINAL_TASK_STATES,
    DocumentStatus,
    FileFenceKind,
    IndexationJob,
)
from core.observability.ray_metrics import record_document_terminal
from core.ports.job_repo import JobRepository
from core.ports.partition_repo import PartitionRepository
from core.utils.cancellation import wait_out
from core.utils.error_summary import extract_task_error_reason
from core.utils.exceptions import (
    ConflictError,
    FileFenceUnavailableError,
    OpenRAGError,
    PostgresUnavailableError,
    mark_indexing_worker_may_be_running,
)
from core.utils.logging import get_logger
from services.workers.file_operations import FileOperations
from services.workers.parsers.routing import lane_for

logger = get_logger()

#: The wait for a delete that gave up to say so on its fence.
_ABANDON_TIMEOUT_SECONDS = 5.0


class QueueDispatcher(FileOperations):
    """Use the same file mutations as Ray, fenced exclusively by Postgres."""

    def __init__(
        self,
        *,
        job_repo: JobRepository,
        file_fence_repo: Any,
        settings: Any,
        vector_store: Any,
        document_repo: Any,
        workspace_repo: Any,
        collection: str,
        partition_repo: PartitionRepository,
        originals_cleaner: Any = None,
        upload_store: Any = None,
        timeout: float = 60.0,
    ) -> None:
        if file_fence_repo is None:
            raise ValueError("Queue dispatch requires PostgreSQL file fences")
        super().__init__(
            vector_store=vector_store,
            document_repo=document_repo,
            workspace_repo=workspace_repo,
            collection=collection,
            file_fence_repo=file_fence_repo,
            originals_cleaner=originals_cleaner,
            upload_store=upload_store,
            partition_repo=partition_repo,
            timeout=timeout,
        )
        self._fences = file_fence_repo
        self._jobs = job_repo
        self._settings = settings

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
        filename = metadata["filename"]
        config = IndexationPipelineConfig.model_validate(indexation_config) if indexation_config is not None else None
        job = IndexationJob(
            id=task_id or uuid.uuid4().hex,
            partition=partition,
            file_id=metadata["file_id"],
            filename=filename,
            user_id=user.get("id") if user else None,
            object_key=metadata.get("object_key"),
            lane=lane_for(filename, metadata.get("mimetype"), config, self._settings),
            payload={
                "metadata": {**metadata, "source": path},
                "workspace_ids": workspace_ids,
                "indexation_config": indexation_config,
                "embedder_name": embedder_name,
                "callback_url": callback_url,
                "require_existing_partition": require_existing_partition,
            },
        )
        # The route discards the upload and releases its slot on rejection.
        # A disconnect during COMMIT must not take them from an accepted job.
        admission = asyncio.create_task(self._admit(job, metadata.get("content_sha256"), replace, callback_token))
        cancelled = await wait_out(admission)
        try:
            accepted = admission.result()
        except (OpenRAGError, ValueError) as exc:
            if isinstance(exc, PostgresUnavailableError) or isinstance(exc.__cause__, OSError):
                # Raised while leaving the admission context (its commit may
                # already have landed): the same ambiguous outcome as a lost
                # connection, so the staged upload is preserved too.
                mark_indexing_worker_may_be_running(exc)
            raise
        except BaseException as exc:
            # A lost connection can leave the commit outcome unknown.
            mark_indexing_worker_may_be_running(exc)
            raise
        if cancelled is not None:
            mark_indexing_worker_may_be_running(cancelled)
            raise cancelled
        return accepted.id

    async def _admit(
        self, job: IndexationJob, digest: str | None, replace: bool, callback_token: str | None
    ) -> IndexationJob:
        async with self._jobs.queue_admission(job.id) as connection:
            return await self._admit_locked(job, digest, replace, callback_token, connection)

    async def _admit_locked(
        self, job: IndexationJob, digest: str | None, replace: bool, callback_token: str | None, connection: Any
    ) -> IndexationJob:
        claim = None
        # A retry must let enqueue compare the original submission, without
        # acquiring a second claim or releasing the first caller's claim.
        if digest and await self._jobs.get_job(job.id, _connection=connection) is None:
            args = {
                "file_id": job.file_id,
                "partition": job.partition,
                "content_sha256": digest,
                "claim_token": f"{QUEUE_CONTENT_CLAIM_TOKEN_PREFIX}{job.id}",
            }
            holder = await self._document_repo.claim_content_sha256(**args, replace=replace, _connection=connection)
            if holder is None:
                claim = args
            elif holder != job.file_id or not replace:
                if holder == job.file_id:
                    fence = await self._fences.get_live(
                        partition=job.partition, file_id=job.file_id, _connection=connection
                    )
                    if fence and fence.kind == FileFenceKind.INDEX and fence.holder_id != job.id:
                        raise indexing_in_progress(job.file_id, job.partition, fence.holder_id)
                raise ConflictError(
                    f"This document already exists in partition '{job.partition}'.",
                    code="DOCUMENT_CONTENT_EXISTS",
                    existing_file_id=holder,
                )
            # For a replace of the same file, enqueue can transfer a queued
            # predecessor's claim only if it actually supersedes that job.
        try:
            return await self._jobs.enqueue(
                job,
                default_quota=self._settings.rdb.default_file_quota,
                replace=replace,
                callback_token=callback_token,
                _connection=connection,
            )
        except BaseException:
            # The repository checks for a committed job under the enqueue lock.
            if claim:
                await self._document_repo.release_content_sha256_claim(**claim, _connection=connection)
            raise

    async def delete_file(self, file_id: str, partition: str) -> None:
        holder = uuid.uuid4().hex
        cancelled = await self._jobs.cancel_file_jobs(partition, file_id, delete_holder_id=holder)
        if cancelled is None:
            # The partition was absent when the transaction ran.
            return
        fence = await self._fences.get_live(partition=partition, file_id=file_id)
        if fence is None or fence.kind != FileFenceKind.DELETE or fence.holder_id != holder:
            raise FileFenceUnavailableError(file_id, partition)
        await self._file_fences.hold(
            partition=partition,
            file_id=file_id,
            holder_id=holder,
            holder_kind=FileFenceKind.DELETE,
            work=lambda: self._drain_and_delete(partition, file_id, holder),
        )

    async def _drain_and_delete(self, partition: str, file_id: str, holder: str) -> None:
        # Cancellation prevents a catalog commit but cannot recall a vector
        # batch already sent. Keep renewing the delete fence until settlement.
        try:
            async with asyncio.timeout(self._timeout):
                while await self._jobs.has_running_file_job(partition, file_id):
                    await asyncio.sleep(0.1)
        except asyncio.CancelledError:
            await self._abandon_delete(partition, file_id, holder)
            raise
        except TimeoutError as exc:
            # Keep the existing lease when the request stops waiting. A
            # competing metadata update must not start immediately.
            await self._abandon_delete(partition, file_id, holder)
            raise FileFenceUnavailableError(
                file_id, partition, message="Indexing is still stopping. Please retry deletion."
            ) from exc
        except Exception as exc:
            # A failed drain read means settlement is unconfirmed, exactly like
            # the timeout: keep the lease rather than release it while a
            # worker's vector batch can still apply.
            await self._abandon_delete(partition, file_id, holder)
            raise FileFenceUnavailableError(
                file_id, partition, message="Indexing is still stopping. Please retry deletion."
            ) from exc
        # A long drain can outlive the lease checked before we started waiting.
        # Confirm ownership again before touching the successor's storage.
        if not await self._file_fences.renew(partition=partition, file_id=file_id, holder_id=holder):
            raise FileFenceUnavailableError(file_id, partition)
        await self._delete_storage(file_id=file_id, partition=partition)

    async def _abandon_delete(self, partition: str, file_id: str, holder: str) -> None:
        """Let the client's retry take over the fence this delete leaves; a failure leaves it until the lease ends.

        Only before storage was touched: a deletion this request sent could
        otherwise land after the retry ended, on a new upload's chunks.
        """
        try:
            async with asyncio.timeout(_ABANDON_TIMEOUT_SECONDS):
                await self._jobs.abandon_file_delete(partition, file_id, delete_holder_id=holder)
        except Exception as exc:  # noqa: BLE001 - the refusal is what the client must hear
            logger.bind(partition=partition, file_id=file_id).warning(
                "Could not hand an unfinished delete's fence to its retry; it expires on its own",
                error=str(exc) or type(exc).__name__,
            )

    async def cancel_task(self, task_id: str) -> bool:
        outcome = await self._jobs.cancel_job(task_id)
        if outcome == "committed":
            raise ConflictError("Indexing has committed and cannot be cancelled.", code="INDEXING_ALREADY_COMMITTED")
        if outcome == "cancelled":
            # A queued job, ended here. A running one ("requested") is counted
            # by the worker that stops it.
            record_document_terminal(DocumentStatus.CANCELLED.value)
        return outcome in {"cancelled", "requested"}

    async def get_task_state(self, task_id: str) -> str | None:
        job = await self._jobs.get_job(task_id)
        return job.status.value if job else None

    async def get_task_error(self, task_id: str) -> str | None:
        job = await self._jobs.get_job(task_id)
        # A QUEUED job can carry a previous attempt's error while it waits to
        # retry: that's history, not a failure to report.
        if job is None or job.status not in TERMINAL_TASK_STATES:
            return None
        return job.error

    async def get_task_error_reason(self, task_id: str) -> str | None:
        job = await self._jobs.get_job(task_id)
        if job is None or job.status not in TERMINAL_TASK_STATES:
            return None
        return job.error_reason or extract_task_error_reason(job.error)
