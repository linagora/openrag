from __future__ import annotations

import asyncio
import traceback
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from core.models.catalog import (
    FILE_FENCE_RENEW_INTERVAL_SECONDS,
    FILE_FENCE_TTL_SECONDS,
    DocumentStatus,
    IndexationJob,
    normalize_degraded_stages,
)
from core.models.document import Document, DocumentType
from core.models.stage_progress import StageProgressWorkerSnapshot, StageTaskPhase
from core.observability.ray_metrics import initialize_stage_writer_counters
from core.utils.error_summary import failure_reason_from_exception
from core.utils.exceptions import FileFenceLostError, NoIndexableContentError
from core.utils.logging import get_logger
from services.workers.failure_reporting import log_interrupted_failure, log_task_failure, submit_task_failure
from services.workers.indexing_callback import send_indexing_callback
from services.workers.pipeline_builder import (
    REPLACE_OLD_CHUNK_COLLECTION_ROW_KEY,
    REPLACE_OLD_CHUNK_IDS_ROW_KEY,
    IndexingPipeline,
)
from services.workers.ray_utils import retry_idempotent_ray_actor_method
from services.workers.stage_event_writer import StageEventWriter
from services.workers.stage_tracker import StageTracker
from services.workers.stages._common import run_with_optional_timeout
from services.workers.stages.store import INDEXING_ATTEMPT_METADATA_KEY, INDEXING_TASK_ID_METADATA_KEY

logger = get_logger()


class _TaskCancelledBeforeStart(Exception):
    """Internal signal: ``set_state(SERIALIZING)`` reported the task as already
    fenced (cancelled) — not a failure, so it must skip failure-marking and the
    error callback entirely (distinct from the TSM *raising*, which is a real
    outage and does need both)."""


class IndexerWorker:
    """Pure-Python core of the thin indexer actor.

    ``@ray.remote`` is not applied here so the class is directly
    instantiable in tests.  The production Ray actor wraps this class
    (or applies ``@ray.remote`` at startup).

    State transitions reported to *task_state_manager* are compatible
    with the existing queue-monitoring states:

    ``SERIALIZING`` — processing has started (parse + chunk + embed + store)
    ``COMPLETED``   — pipeline finished successfully
    ``FAILED``      — pipeline raised; set via ``set_failed_if_not_cancelled``

    Callers are responsible for setting ``QUEUED`` *before* dispatching
    the task, and for storing the object ref via ``set_object_ref``.
    """

    def __init__(
        self,
        pipeline: IndexingPipeline,
        task_state_manager: Any,
        document_repo: Any = None,
        topic_tag_repo: Any = None,
        vector_store: Any = None,
        collection: str = "default",
        job_repo: Any = None,
        stage_snapshot_sink: Any = None,
        stage_writer_max_active_tasks: int = 1,
        file_fence_repo: Any = None,
    ) -> None:
        self._pipeline = pipeline
        self._tsm = task_state_manager
        self._document_repo = document_repo
        self._topic_tag_repo = topic_tag_repo
        self._vector_store = vector_store
        self._collection = collection
        self._job_repo = job_repo
        self._file_fence_repo = file_fence_repo
        initialize_stage_writer_counters()
        self._stage_writer = (
            StageEventWriter(
                job_repo,
                live_sink=stage_snapshot_sink,
                max_active_tasks=stage_writer_max_active_tasks,
            )
            if job_repo is not None
            else None
        )

    async def release_file_fence(
        self,
        *,
        partition: str,
        file_id: str,
        holder_id: str | None,
        queue_attempt: int | None = None,
        queue_owner: str | None = None,
    ) -> None:
        """Free the file after its last write (#1430).

        On success that is before the outcome is reported, and after the
        workspace attachment when one follows, so a client that sees the task
        settle may replace the file at once. The pool's own release, when the
        task settles, is a backstop.
        """
        if self._file_fence_repo is None or not holder_id or not file_id:
            return
        try:
            release_kwargs = {"partition": partition, "file_id": file_id, "holder_id": holder_id}
            if queue_attempt is not None and queue_owner is not None:
                release_kwargs.update(queue_attempt=queue_attempt, queue_owner=queue_owner)
            await self._file_fence_repo.release(**release_kwargs)
        except Exception as exc:  # noqa: BLE001 - the pool releases it again, and the lease expires
            logger.bind(file_id=file_id, partition=partition).warning(
                "Failed to release the file fence", error=str(exc)
            )

    async def keep_file_fence_alive(self, *, partition: str, file_id: str, holder_id: str | None) -> None:
        """Renew this task's fence while the worker runs it (#1430).

        The pool renews it too, but only while the pool actor lives; this
        renewal runs where the work runs. It stops once the fence is no longer
        this task's: the catalog write refuses the task then anyway.
        """
        if self._file_fence_repo is None or not holder_id or not file_id:
            return
        while True:
            await asyncio.sleep(FILE_FENCE_RENEW_INTERVAL_SECONDS)
            try:
                renewed = await self._file_fence_repo.renew(
                    partition=partition, file_id=file_id, holder_id=holder_id, ttl_seconds=FILE_FENCE_TTL_SECONDS
                )
            except Exception as exc:  # noqa: BLE001 - the next round retries, and the lease outlasts three misses
                logger.bind(file_id=file_id, partition=partition).warning(
                    "Failed to renew the file fence; retrying.", error=str(exc)
                )
                continue
            if not renewed:
                return

    async def holds_file_fence(self, *, partition: str, file_id: str, holder_id: str | None) -> bool:
        """Whether this task still holds the file's fence; always True without fences."""
        if self._file_fence_repo is None or not holder_id or not file_id:
            return True
        fence = await self._file_fence_repo.get(partition=partition, file_id=file_id)
        return fence is not None and fence.holder_id == holder_id

    async def close_stage_writer(self) -> None:
        if self._stage_writer is not None:
            await self._stage_writer.close()

    def get_stage_progress_snapshot(self, task_id: str) -> StageProgressWorkerSnapshot | None:
        if self._stage_writer is None:
            return None
        return self._stage_writer.snapshot_for_task(task_id)

    async def _record_started(
        self,
        task_id: str,
        *,
        partition: str,
        metadata: dict[str, Any],
        user: dict[str, Any] | None,
    ) -> None:
        """Stamp the durable row with the moment the task left the queue.

        Best-effort like every other job write: history must never fail
        indexing. Written here because this is the only place that observes the
        queued-to-running transition, and ``started_at`` is what makes queue
        wait separable from service time.
        """
        if self._job_repo is None:
            return
        try:
            await self._job_repo.upsert_job(
                IndexationJob(
                    id=task_id,
                    status=DocumentStatus.SERIALIZING,
                    partition=partition,
                    file_id=metadata.get("file_id"),
                    user_id=(user or {}).get("id"),
                    stage_tracking_version=1,
                    started_at=datetime.now(UTC),
                )
            )
        except Exception as exc:
            logger.warning("Failed to record indexing job start", task_id=task_id, error=str(exc))

    async def _record_completed(
        self,
        task_id: str,
        *,
        partition: str,
        metadata: dict[str, Any],
        user: dict[str, Any] | None,
        degraded_stages: list[str],
    ) -> None:
        """Repair durable history when the in-memory task receipt was evicted."""
        if self._job_repo is None:
            return
        try:
            await self._job_repo.upsert_job(
                IndexationJob(
                    id=task_id,
                    status=DocumentStatus.COMPLETED,
                    partition=partition,
                    file_id=metadata.get("file_id"),
                    user_id=(user or {}).get("id"),
                    degraded_stages=degraded_stages,
                    stage_tracking_version=1,
                    completed_at=datetime.now(UTC),
                )
            )
        except Exception as exc:
            logger.warning("Failed to repair completed indexing job", task_id=task_id, error=str(exc))

    async def process_file(
        self,
        *,
        task_id: str,
        path: str,
        metadata: dict[str, Any],
        partition: str,
        user: dict[str, Any] | None = None,
        workspace_ids: list[str] | None = None,
        replace: bool = False,
        indexation_config: dict[str, Any] | None = None,
        embedder_name: str | None = None,
        callback_url: str | None = None,
        callback_token: str | None = None,
        require_existing_partition: bool = False,
        resolved_prompts: dict[str, str] | None = None,
        on_failure_report: Callable[[], None] | None = None,
        fence_holder_id: str | None = None,
        before_success: Callable[[], Awaitable[None]] | None = None,
    ) -> dict[str, Any]:
        """Run one file through the indexing pipeline.

        Returns a plain dict with the stored count, final stage and any degraded
        enrichment stage names. On failure, state is set to FAILED and the
        exception is re-raised so the Ray task is marked as errored.

        When *callback_url* is provided, a best-effort ``POST`` notification is
        sent to it once the task reaches a terminal state; never affects the
        indexing outcome.

        *on_failure_report* is called once the failed run is cleaned up, right
        before its failure is reported.

        With *fence_holder_id*, the catalog write is refused unless this task
        still holds the file's fence (#1430); the failure path then removes the
        vectors it stored. *before_success* runs the caller's own last writes
        (the workspace attachment) after the catalog write and while the fence
        is still held, so the fence is released, the task completed and the
        callback sent only once the file is fully written. If it raises, the
        run fails like any other.
        """
        file_id = metadata.get("file_id", "")
        log = logger.bind(file_id=file_id, partition=partition, task_id=task_id)
        row: dict[str, Any] | None = None
        catalog_written = False
        stage_tracker: StageTracker | None = None
        stage_tracker_finalization_attempted = False

        def finish_stage_tracker_once() -> None:
            nonlocal stage_tracker_finalization_attempted
            if stage_tracker is None or stage_tracker_finalization_attempted:
                return
            stage_tracker_finalization_attempted = True
            if self._stage_writer is not None:
                _finish_stage_tracker(self._stage_writer, stage_tracker)
            else:
                _safe_stage_tracker_call(stage_tracker, "finish_task")

        try:
            if self._stage_writer is not None:
                await self._stage_writer.wait_for_summary_capacity()
            # Inside the try so a TaskStateManager outage here still reaches
            # the except block below and sends the error callback.
            accepted = await retry_idempotent_ray_actor_method(
                lambda: self._tsm.set_state.remote(task_id, "SERIALIZING"),
                task_description=f"set_state({task_id}, SERIALIZING)",
            )
            if accepted is False:
                raise _TaskCancelledBeforeStart
            stage_tracker = StageTracker(
                task_id,
                attempt=int(metadata.get("attempt", 1)),
                worker_owner=metadata.get("lease_owner"),
                deliver=self._stage_writer.publish if self._stage_writer is not None else None,
            )
            if self._stage_writer is not None:
                self._stage_writer.register_tracker(stage_tracker)
            await self._record_started(task_id, partition=partition, metadata=metadata, user=user)
            queue_attempt = metadata.get("attempt")
            queue_owner = metadata.get("lease_owner")
            commit = None
            if queue_attempt is not None and queue_owner is not None and self._document_repo is not None:
                get_commit = getattr(self._document_repo, "get_queue_catalog_commit", None)
                if callable(get_commit):
                    commit = await get_commit(file_id, partition)

            if commit is not None and commit["indexed_by_job"] == task_id:
                if int(commit["indexed_by_attempt"]) > int(queue_attempt):
                    raise FileFenceLostError(task_id, "queue-attempt")
                # The prior attempt committed the catalog row before dying.
                # Reuse that revision instead of parsing and inserting vectors
                # again; the marker and revision data share the catalog commit.
                row = {
                    "task_id": task_id,
                    "stored_count": int(commit["chunk_count"] or 0),
                    "stage": "catalog_recovered",
                    "degraded_stages": (commit["file_metadata"] or {}).get("degraded_stages", []),
                    "topic_tags": commit.get("indexed_topic_tags") or [],
                }
                degraded_stages = normalize_degraded_stages(row["degraded_stages"])
                catalog_written = True
                await _cleanup_abandoned_queue_vectors(
                    vector_store=self._vector_store or getattr(self._pipeline, "vector_store", None),
                    collection=self._collection,
                    partition=partition,
                    file_id=file_id,
                    task_id=task_id,
                    before_attempt=int(queue_attempt),
                    keep_attempt=int(commit["indexed_by_attempt"]),
                )
            else:
                if queue_attempt is not None and queue_owner is not None:
                    await _cleanup_abandoned_queue_vectors(
                        vector_store=self._vector_store or getattr(self._pipeline, "vector_store", None),
                        collection=self._collection,
                        partition=partition,
                        file_id=file_id,
                        task_id=task_id,
                        before_attempt=int(queue_attempt),
                    )
                document = await _load_document(path, metadata, partition)
                # One indexation timestamp for this file, shared by the Milvus chunks
                # (via the store stage) and the Postgres catalog row, so they agree.
                row = {
                    "task_id": task_id,
                    "document": document,
                    "partition": partition,
                    "filename": document.filename,
                    # None lets the enrichment stages detect it (see resolve_language).
                    "language": metadata.get("language"),
                    "replace": replace,
                    "user": user,
                    "workspace_ids": workspace_ids,
                    "indexation_config": indexation_config,
                    "embedder_name": embedder_name,
                }
                if queue_attempt is not None:
                    row["attempt"] = int(queue_attempt)
                # DB-resolved enrichment prompts (contextualizer/topic-tagger/caption)
                # for this partition; each stage prefers its row value over the
                # process-wide disk default. Absent keys leave the disk fallback.
                if resolved_prompts:
                    row.update(resolved_prompts)
                if isinstance(self._pipeline, IndexingPipeline):
                    row = await self._pipeline.run(row, stage_tracker=stage_tracker)
                else:
                    row = await self._pipeline.run(row)
                stored_count = row.get("stored_count", 0)
                if stored_count == 0:
                    raise NoIndexableContentError("No indexable content was extracted from this document.")
                indexed_at = row.get("indexed_at")
                catalog_config = _with_embedder_provenance(indexation_config, row.get("embedder_provenance"))
                degraded_stages = normalize_degraded_stages(row.get("degraded_stages"))

                if self._document_repo is not None:
                    wrote_catalog = await _write_catalog_record(
                        doc_repo=self._document_repo,
                        task_id=task_id,
                        metadata=metadata,
                        partition=partition,
                        user=user,
                        replace=replace,
                        indexation_config=catalog_config,
                        indexed_at=indexed_at,
                        chunk_count=stored_count,
                        require_existing_partition=require_existing_partition,
                        workspace_ids=workspace_ids,
                        embedder_fingerprint=row.get("embedder_fingerprint"),
                        degraded_stages=degraded_stages,
                        fence_holder_id=fence_holder_id,
                        indexed_topic_tags=list(row.get("topic_tags") or []),
                    )
                    if not wrote_catalog:
                        raise RuntimeError("Catalog row was not written after vector indexing")
                    catalog_written = True
                    await _delete_replaced_chunks_after_catalog(
                        vector_store=self._vector_store or getattr(self._pipeline, "vector_store", None),
                        row=row,
                        timeout=getattr(getattr(self._pipeline, "timeouts", None), "store", None),
                    )
            _safe_stage_tracker_call(stage_tracker, "set_phase", StageTaskPhase.FINALIZING)
            if self._topic_tag_repo is not None:
                await _replace_topic_tags_if_needed(
                    topic_tag_repo=self._topic_tag_repo,
                    row=row,
                    metadata=metadata,
                    partition=partition,
                    indexation_config=indexation_config,
                    task_id=task_id,
                )
            if before_success is not None:
                await before_success()
            await self.release_file_fence(
                partition=partition,
                file_id=file_id,
                holder_id=fence_holder_id,
                queue_attempt=int(queue_attempt) if queue_attempt is not None and queue_owner is not None else None,
                queue_owner=str(queue_owner) if queue_attempt is not None and queue_owner is not None else None,
            )
            finish_stage_tracker_once()
            completion_outcome = await retry_idempotent_ray_actor_method(
                lambda: self._tsm.complete_with_degraded_stages.remote(task_id, degraded_stages),
                task_description=f"complete_with_degraded_stages({task_id})",
            )
            if completion_outcome == "missing":
                await self._record_completed(
                    task_id,
                    partition=partition,
                    metadata=metadata,
                    user=user,
                    degraded_stages=degraded_stages,
                )
                log.warning("Task receipt was missing after the catalog commit; durable history was repaired")
            elif completion_outcome == "cancelled":
                log.info("Task was cancelled after the catalog commit; suppressing terminal callback")
                return {
                    "stored_count": row.get("stored_count", 0),
                    "stage": row.get("stage", ""),
                    "degraded_stages": degraded_stages,
                }
            elif completion_outcome != "completed":
                raise RuntimeError(f"Task state manager rejected completion for task {task_id}")
        except _TaskCancelledBeforeStart:
            # The TSM already told us this task is fenced/cancelled — no need to
            # ask it again, and a cancellation must not fire an error callback.
            raise RuntimeError(f"Task {task_id} was cancelled before indexing started") from None
        except Exception as exc:
            error_reason = failure_reason_from_exception(exc)
            try:
                finish_stage_tracker_once()
                should_cleanup_vectors = row is not None and (
                    row.get("stored_count", 0) > 0 or row.get("stage") == "store_failed"
                )
                if not catalog_written and should_cleanup_vectors:
                    await _cleanup_indexed_vectors(
                        vector_store=self._vector_store or getattr(self._pipeline, "vector_store", None),
                        collection=self._collection,
                        metadata=metadata,
                        partition=partition,
                        task_id=task_id,
                    )
                await self.release_file_fence(
                    partition=partition,
                    file_id=file_id,
                    holder_id=fence_holder_id,
                    queue_attempt=(
                        int(metadata["attempt"])
                        if metadata.get("attempt") is not None and metadata.get("lease_owner") is not None
                        else None
                    ),
                    queue_owner=(
                        str(metadata["lease_owner"])
                        if metadata.get("attempt") is not None and metadata.get("lease_owner") is not None
                        else None
                    ),
                )
                tb = traceback.format_exc()
                if on_failure_report is not None:
                    on_failure_report()
                try:
                    was_failed = await retry_idempotent_ray_actor_method(
                        lambda: submit_task_failure(
                            self._tsm,
                            task_id,
                            tb,
                            error_reason,
                        ),
                        task_description=f"set_failed_if_not_cancelled({task_id})",
                    )
                except Exception:
                    # TSM still unreachable: treat as failed so the callback still fires.
                    was_failed = True
            except asyncio.CancelledError:
                log_interrupted_failure(log, exc, error_reason)
                raise
            except Exception:
                # The transition never ran: log here so a failing cleanup cannot
                # swallow the original failure.
                log_task_failure(log, exc, error_reason)
                raise
            if was_failed:
                # Only once accepted: cancel_task marks CANCELLED before ray.cancel,
                # so an error raised in between belongs to a cancelled task.
                log_task_failure(log, exc, error_reason)
                await send_indexing_callback(
                    callback_url, partition, file_id, "error", metadata, callback_token=callback_token
                )
            raise
        else:
            # else, not end-of-try: the file is already COMPLETED here, so any
            # error past this point must not be caught above and reported as
            # a failed run.
            log.info("File indexed successfully.")
            await send_indexing_callback(
                callback_url, partition, file_id, "success", metadata, callback_token=callback_token
            )
            return {
                "stored_count": row.get("stored_count", 0),
                "stage": row.get("stage", ""),
                "degraded_stages": degraded_stages,
            }
        finally:
            # Ray cancellation raises BaseException and bypasses the ordinary
            # failure handler. Close the observed sequence without inventing an
            # end transition for an invocation that was interrupted.
            finish_stage_tracker_once()
        # The raw upload is purged (when configured) by the enclosing actor, not
        # here: cleanup must also cover failures that happen *before* this method
        # runs (catalog/registry init, the SERIALIZING state update). See
        # ``delete_uploaded_file`` and ``IndexerWorkerActor.process_file``.


def _safe_stage_tracker_call(tracker: StageTracker, method: str, *args: Any, **kwargs: Any) -> None:
    try:
        getattr(tracker, method)(*args, **kwargs)
    except Exception:  # noqa: BLE001 - tracking must preserve the indexing outcome
        logger.warning("Indexing stage progress update failed", operation=method)


def _finish_stage_tracker(writer: StageEventWriter, tracker: StageTracker) -> None:
    try:
        writer.finish_task(tracker)
    except Exception:  # noqa: BLE001 - tracking must preserve the indexing outcome
        logger.warning("Could not finalize indexing stage progress")


def _with_embedder_provenance(
    indexation_config: dict[str, Any] | None,
    provenance: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Fold the run's embedder provenance into the stored config snapshot.

    Copies rather than mutates: the dispatched ``indexation_config`` is still
    read after this point (topic tags, the active-config contextvar) and must
    stay the config that was dispatched. A ``None`` config still gets a record.
    """
    if not provenance:
        return indexation_config
    return {**(indexation_config or {}), **provenance}


async def _write_catalog_record(
    *,
    doc_repo: Any,
    metadata: dict[str, Any],
    task_id: str | None = None,
    partition: str,
    user: dict[str, Any] | None,
    replace: bool,
    indexation_config: dict[str, Any] | None,
    indexed_at: datetime | None = None,
    chunk_count: int | None = None,
    require_existing_partition: bool = False,
    workspace_ids: list[str] | None = None,
    embedder_fingerprint: dict[str, str | None] | None = None,
    degraded_stages: list[str] | None = None,
    fence_holder_id: str | None = None,
    indexed_topic_tags: list[str] | None = None,
) -> bool:
    """Record an indexed file in the catalog, which is what makes it visible.

    With ``embedder_fingerprint``, the repo first checks that the partition's
    embedder is still the config the vectors were built with, and refuses the
    file otherwise (#958); the caller's failure path then removes its vectors.

    A new file consumes the file slot reserved under ``task_id``: a
    quota-capped upload runs under its reservation's id (#664). Any other task
    holds no slot, and the insert counts the file instead.
    """
    file_id = metadata.get("file_id", "")
    file_metadata = {key: value for key, value in metadata.items() if key != "page"}
    file_metadata["degraded_stages"] = list(degraded_stages or [])
    config_kwargs = {"indexation_config": indexation_config} if indexation_config is not None else {}
    if embedder_fingerprint is not None:
        config_kwargs["embedder_fingerprint"] = embedder_fingerprint
    if fence_holder_id is not None:
        config_kwargs["fence_holder_id"] = fence_holder_id
    if metadata.get("attempt") is not None and metadata.get("lease_owner") is not None:
        config_kwargs["queue_attempt"] = int(metadata["attempt"])
        config_kwargs["queue_owner"] = str(metadata["lease_owner"])
        config_kwargs["indexed_topic_tags"] = list(indexed_topic_tags or [])
    if replace:
        return await doc_repo.update_file_in_partition(
            file_id=file_id,
            partition=partition,
            file_metadata=file_metadata,
            relationship_id=metadata.get("relationship_id"),
            parent_id=metadata.get("parent_id"),
            indexed_at=indexed_at,
            chunk_count=chunk_count,
            content_sha256=metadata.get("content_sha256"),
            **config_kwargs,
        )

    return await doc_repo.add_file_to_partition(
        file_id=file_id,
        partition=partition,
        file_metadata=file_metadata,
        user_id=user.get("id") if user else None,
        relationship_id=metadata.get("relationship_id"),
        parent_id=metadata.get("parent_id"),
        indexed_at=indexed_at,
        chunk_count=chunk_count,
        require_existing_partition=require_existing_partition,
        # Stay protected until the outer worker has completed every attachment.
        independently_indexed=True,
        content_sha256=metadata.get("content_sha256"),
        quota_reservation_id=task_id,
        **config_kwargs,
    )


async def _cleanup_indexed_vectors(
    *,
    vector_store: Any,
    collection: str,
    metadata: dict[str, Any],
    partition: str,
    task_id: str,
) -> None:
    file_id = metadata.get("file_id")
    if vector_store is None or not file_id or not task_id:
        return
    try:
        if await vector_store.collection_exists(collection):
            filters = {
                "partition": partition,
                "file_id": file_id,
                INDEXING_TASK_ID_METADATA_KEY: str(task_id),
            }
            if metadata.get("attempt") is not None:
                filters[INDEXING_ATTEMPT_METADATA_KEY] = int(metadata["attempt"])
            await vector_store.delete_by_filter(filters)
    except Exception:
        # Preserve the original indexing failure. A later file delete still runs
        # the broader partition/file cleanup path if this best-effort sweep fails.
        return


async def _cleanup_abandoned_queue_vectors(
    *,
    vector_store: Any,
    collection: str,
    partition: str,
    file_id: str,
    task_id: str,
    before_attempt: int,
    keep_attempt: int | None = None,
) -> None:
    """Remove older uncommitted attempts, preserving the catalog revision."""
    if vector_store is None or not file_id or not task_id or before_attempt < 1:
        return
    try:
        if not await vector_store.collection_exists(collection):
            return
        attempt_key = INDEXING_ATTEMPT_METADATA_KEY
        expression = f"{attempt_key} < {before_attempt}"
        if keep_attempt is not None:
            expression += f" and {attempt_key} != {keep_attempt}"
        await vector_store.delete_by_filter(
            {
                "partition": partition,
                "file_id": file_id,
                INDEXING_TASK_ID_METADATA_KEY: str(task_id),
                "expr": expression,
            }
        )
    except Exception as exc:  # noqa: BLE001 - cleanup must be retried, not mask the outcome
        raise RuntimeError("Could not clean vectors from abandoned queue attempts") from exc


async def _delete_replaced_chunks_after_catalog(
    *,
    vector_store: Any,
    row: dict[str, Any],
    timeout: float | None,
) -> None:
    ids = row.get(REPLACE_OLD_CHUNK_IDS_ROW_KEY)
    if vector_store is None or not isinstance(ids, list) or not ids:
        return
    collection = row.get(REPLACE_OLD_CHUNK_COLLECTION_ROW_KEY) or "default"
    try:
        deleted = await run_with_optional_timeout(lambda: vector_store.delete(ids, collection), timeout)
        logger.bind(task_id=row.get("task_id")).debug(f"re-index: removed {deleted} stale chunk(s) after replace")
    except Exception as exc:  # noqa: BLE001 - cleanup is best-effort after catalog commit
        logger.bind(task_id=row.get("task_id")).error(
            f"re-index: catalog was updated but failed to delete {len(ids)} stale chunk(s); "
            f"duplicates remain until reconciliation: {exc}"
        )


async def _replace_topic_tags_if_needed(
    *,
    topic_tag_repo: Any,
    row: dict[str, Any],
    metadata: dict[str, Any],
    partition: str,
    indexation_config: dict[str, Any] | None,
    task_id: str,
) -> None:
    file_id = metadata.get("file_id", "")
    if not file_id:
        return

    has_topic_tags = "topic_tags" in row
    # Mirrors IndexationPipelineConfig.enable_topic_tagging: an absent key means
    # disabled, so a re-index under a preset that never enabled tagging still
    # clears tags left behind by an earlier run.
    topic_tagging_disabled = indexation_config is not None and not indexation_config.get("enable_topic_tagging", False)
    if not has_topic_tags and not topic_tagging_disabled:
        return

    raw_tags = row.get("topic_tags", [])
    if not isinstance(raw_tags, list):
        raise TypeError("topic_tags must be a list of strings")

    tags = [tag for tag in raw_tags if isinstance(tag, str) and tag.strip()]
    attempt = metadata.get("attempt")
    owner = metadata.get("lease_owner")
    replace_for_attempt = getattr(topic_tag_repo, "replace_for_queue_attempt", None)
    if attempt is not None and owner is not None:
        if not callable(replace_for_attempt):
            raise RuntimeError("Queue topic-tag writes require attempt-fenced persistence")
        replaced = await replace_for_attempt(
            document_id=file_id,
            partition=partition,
            tags=tags,
            job_id=task_id,
            attempt=int(attempt),
            owner=str(owner),
        )
        if not replaced:
            raise FileFenceLostError(task_id, "queue-attempt")
        return

    await topic_tag_repo.delete_by_document(file_id, partition=partition)
    if not tags:
        return
    await topic_tag_repo.bulk_insert(
        [
            {
                "document_id": file_id,
                "partition": partition,
                "tag": tag,
            }
            for tag in tags
        ]
    )


async def _load_document(
    path: str,
    metadata: dict[str, Any],
    partition: str,
) -> Document:
    p = Path(path)
    file_id = metadata.get("file_id")
    if not file_id:
        # file_id is a required route path param, force-set by
        # IndexingService._build_metadata. Missing here means a broken upstream
        # contract — fail loudly rather than silently persisting chunks under a
        # non-queryable id (e.g. the temp upload's basename).
        raise ValueError("_load_document requires metadata['file_id']")
    # ``Document.id`` is the file's identity, not a random uuid: parsers set
    # ``ProcessedDocument.document_id = document.id`` and the chunker uses that as
    # ``Chunk.document_id`` / ``file_id``. If this defaulted to uuid4, chunks would
    # persist under an id the ``/partition/{partition}/file/{file_id}`` lookup
    # never queries by (zero chunks found).
    #
    # Per-partition indexation_config reaches the pipeline via ``row["indexation_config"]``
    # (see IndexerWorker.process_file); it is intentionally not stamped into the
    # document metadata so it never leaks into chunk metadata.
    filename = _display_filename(path, metadata)
    content_type = Document.detect_content_type(filename, metadata.get("mimetype"))
    raw_bytes = (
        None
        if content_type in {DocumentType.CSV, DocumentType.XLS, DocumentType.XLSX}
        else await asyncio.to_thread(p.read_bytes)
    )
    return Document(
        id=file_id,
        filename=filename,
        raw_bytes=raw_bytes,
        # The file the caller supplied, so path-based parsers can hand it
        # across the actor boundary instead of writing a node-local temp
        # (#911). It outlives the pipeline: ``indexer_pool`` purges the upload
        # only after indexing settles, and only when ``save_uploaded_files``
        # is off.
        #
        # Placeable only when that file is on shared storage, which is a
        # property of the caller, not of this function. The upload routes and
        # ``MCPService.index_url`` save under ``config.paths.data_dir`` (Helm
        # RWX volume, Compose bind mount), so they are.
        source_path=str(p),
        content_type=content_type,
        partition=partition,
        metadata=dict(metadata),
    )


def _display_filename(path: str, metadata: dict[str, Any]) -> str:
    """Return the user-facing filename while falling back to the stored path."""

    filename = metadata.get("original_filename") or metadata.get("filename")
    if filename:
        return str(filename)
    return Path(path).name


async def delete_uploaded_file(path: str, logger: Any) -> None:
    """Remove the raw upload from disk, swallowing any cleanup error.

    Called from the actor boundary (``IndexerWorkerActor.process_file``) when
    ``save_uploaded_files`` is off, so a client that manages its own files never
    has a disk copy left behind — even when indexing fails before the pipeline
    runs. A failed delete must never turn indexing into a failure, so the error
    is logged and discarded.
    """
    try:
        await asyncio.to_thread(Path(path).unlink, missing_ok=True)
        logger.debug(f"Deleted input file: {path}")
    except Exception as cleanup_err:  # noqa: BLE001 - cleanup must not fail the task
        logger.warning(f"Failed to delete input file {path}: {cleanup_err}")


__all__ = ["IndexerWorker", "delete_uploaded_file"]
