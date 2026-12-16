from __future__ import annotations

import asyncio
import traceback
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from core.models.catalog import (
    FILE_FENCE_RENEW_INTERVAL_SECONDS,
    FILE_FENCE_TTL_SECONDS,
    FileFenceKind,
    normalize_degraded_stages,
)
from core.models.document import Document, DocumentType
from core.models.stage_progress import StageProgressWorkerSnapshot, StageTaskPhase
from core.observability.file_fence_metrics import record_file_fence_renewal_failure
from core.observability.ray_metrics import initialize_stage_writer_counters
from core.ports.task_state import TaskRef, TaskStatePort
from core.utils.error_summary import failure_reason_from_exception
from core.utils.exceptions import CatalogWriteNotStartedError, FileFenceLostError, NoIndexableContentError
from core.utils.failure_kind import classify_failure
from core.utils.logging import get_logger
from services.workers.failure_reporting import log_interrupted_failure, log_task_failure
from services.workers.indexing_callback import send_indexing_callback
from services.workers.pipeline_builder import (
    REPLACE_OLD_CHUNK_COLLECTION_ROW_KEY,
    REPLACE_OLD_CHUNK_IDS_ROW_KEY,
    IndexingPipeline,
)
from services.workers.stage_event_writer import StageEventWriter
from services.workers.stage_tracker import StageTracker
from services.workers.stages._common import run_with_optional_timeout
from services.workers.stages.store import INDEXING_TASK_ID_METADATA_KEY, remove_attempt_vectors

if TYPE_CHECKING:
    from core.ports.object_store import ObjectStore
    from services.storage.originals import OriginalsCleaner

logger = get_logger()


class _TaskCancelledBeforeStart(Exception):
    """Internal signal: the task state reported the task as already cancelled
    when the worker started it — not a failure, so it must skip failure-marking
    and the error callback entirely (distinct from the task state *raising*,
    which is a real outage and does need both)."""


class IndexerWorker:
    """Pure-Python core of the thin indexer actor.

    ``@ray.remote`` is not applied here so the class is directly
    instantiable in tests.  The production Ray actor wraps this class
    (or applies ``@ray.remote`` at startup).

    It reports the task's progress through *task_state* only
    (:class:`~core.ports.task_state.TaskStatePort`), never to what keeps the
    state. The transitions are compatible with the existing queue-monitoring
    states:

    ``SERIALIZING`` — processing has started (parse + chunk + embed + store)
    ``COMPLETED``   — pipeline finished successfully
    ``FAILED``      — pipeline raised, unless the task was cancelled

    Callers are responsible for setting ``QUEUED`` *before* dispatching
    the task. On the Ray path the caller also stores the object ref
    (``set_object_ref``), and passes a ``RayTaskState``.
    """

    def __init__(
        self,
        pipeline: IndexingPipeline,
        task_state: TaskStatePort,
        document_repo: Any = None,
        topic_tag_repo: Any = None,
        vector_store: Any = None,
        collection: str = "default",
        job_repo: Any = None,
        stage_snapshot_sink: Any = None,
        stage_writer_max_active_tasks: int = 1,
        file_fence_repo: Any = None,
        originals_cleaner: OriginalsCleaner | None = None,
        upload_store: ObjectStore | None = None,
    ) -> None:
        self._pipeline = pipeline
        self._task_state = task_state
        self._document_repo = document_repo
        self._topic_tag_repo = topic_tag_repo
        self._vector_store = vector_store
        self._collection = collection
        self._job_repo = job_repo
        self._file_fence_repo = file_fence_repo
        self._originals_cleaner = originals_cleaner
        # Where the upload is read from. Without one (tests), the task's path
        # is read where it is.
        self._upload_store = upload_store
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

    async def release_file_fence(self, *, partition: str, file_id: str, holder_id: str | None) -> None:
        """Free the file after its last write (#1430).

        On success that is before the outcome is reported, and after the
        workspace attachment when one follows, so a client that sees the task
        settle may replace the file at once. The pool's own release, when the
        task settles, is a backstop.
        """
        if self._file_fence_repo is None or not holder_id or not file_id:
            return
        try:
            await self._file_fence_repo.release(partition=partition, file_id=file_id, holder_id=holder_id)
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
                record_file_fence_renewal_failure(holder_kind=FileFenceKind.INDEX.value)
                logger.bind(file_id=file_id, partition=partition).warning(
                    "Failed to renew the file fence; retrying.", error=str(exc)
                )
                continue
            if not renewed:
                return

    async def close_stage_writer(self) -> None:
        if self._stage_writer is not None:
            await self._stage_writer.close()

    def get_stage_progress_snapshot(self, task_id: str) -> StageProgressWorkerSnapshot | None:
        if self._stage_writer is None:
            return None
        return self._stage_writer.snapshot_for_task(task_id)

    @asynccontextmanager
    async def _local_upload(self, object_key: str | None, source: str) -> AsyncIterator[tuple[str, str | None]]:
        """A path on this node holding the task's upload, and the key that names it.

        The store's local copy, valid until the context exits: on the
        filesystem, the stored file itself. A task without a key (one queued
        before keys were recorded) names it by its ``source``. One the store
        doesn't keep (a path outside ``data_dir``) is read where it is, as
        before the object store, and has no key.
        """
        store = self._upload_store
        key = store.key_of({"object_key": object_key, "source": source}) if store is not None else None
        if key is None:
            if store is not None:
                logger.warning(
                    f"The upload store doesn't keep {source}: reading it where it is. "
                    "Does this worker's DATA_DIR resolve to the API's?"
                )
            yield source, None
            return
        async with self._upload_store.local_copy(key) as local:
            yield str(local), key

    async def process_file(
        self,
        *,
        task_id: str,
        path: str,
        metadata: dict[str, Any],
        partition: str,
        object_key: str | None = None,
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
        attempt: int | None = None,
        lease_owner: str | None = None,
        stop_requested: Callable[[], bool] | None = None,
        on_catalog_write: Callable[[bool | None], None] | None = None,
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

        *attempt* and *lease_owner* are a queue attempt's fencing token, from
        its claim. The task state receives them, the chunks and the stage
        events carry the attempt, the catalog commit is refused unless the
        attempt still holds its job, and a failed run removes only this
        attempt's chunks. The worker doesn't release the file's fence itself
        then: every attempt of a job holds it under the job's id, so a stale
        attempt would release its successor's, and a retried job keeps it.
        Settling or failing the attempt releases it, under the token, in the
        same transaction, still before the callback.

        *stop_requested* is asked before each pipeline stage: once it answers
        True, the run fails with ``IndexingCancelledError``, the failure path
        removes what it stored, and the task state records the cancel.

        *on_catalog_write* is called with True right before the catalog write,
        after every chunk of the run was stored; with False if the write then
        surely wrote nothing (refused, or nothing to write); and with None if
        its outcome is unknown (it failed for another reason, which can come
        after the commit). A caller that stops the run can tell chunks that
        can't be the file's from ones that may be. A stop that lands while the
        write is in flight lets it finish first, for a bounded time
        (``CATALOG_WRITE_WAIT_SECONDS``), so the hook tells its outcome. A
        queue attempt whose write's outcome is unknown keeps its chunks when it
        fails: the next attempt keeps them if the catalog names the job, and
        removes them otherwise.
        """
        if attempt is not None or lease_owner is not None:
            if attempt is None or attempt < 1 or not lease_owner or not fence_holder_id or fence_holder_id != task_id:
                raise ValueError(
                    "A queue attempt needs a positive attempt, a lease owner and its job id as fence holder"
                )
        file_id = metadata.get("file_id", "")
        task = TaskRef(
            task_id=task_id,
            partition=partition,
            file_id=metadata.get("file_id"),
            user_id=(user or {}).get("id"),
            attempt=attempt,
            lease_owner=lease_owner,
        )
        log = logger.bind(file_id=file_id, partition=partition, task_id=task_id)
        row: dict[str, Any] | None = None
        catalog_written = False
        # A queue attempt's catalog write that raised for another reason than a
        # refusal: it may have committed (the connection lost after the
        # commit). Its chunks then stay; the next attempt keeps them if the
        # catalog names the job, and removes them otherwise.
        catalog_outcome_unknown = False
        # A Ray task's catalog write that raised for another reason than a
        # refusal: its failure path reads the row back, under the file's fence,
        # before it removes anything (#1638).
        catalog_write_raised = False
        stage_tracker: StageTracker | None = None
        stage_tracker_finalization_attempted = False
        # Holds the upload's local copy from the load to the end of the
        # pipeline run, which is all that reads it.
        local_upload = AsyncExitStack()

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
            # Inside the try so a task-state outage here still reaches the
            # except block below and sends the error callback.
            if not await self._task_state.start(task):
                raise _TaskCancelledBeforeStart
            stage_tracker = StageTracker(
                task_id,
                # Each run of a queue job writes its own stage history.
                attempt=attempt if attempt is not None else 1,
                deliver=self._stage_writer.publish if self._stage_writer is not None else None,
            )
            if self._stage_writer is not None:
                self._stage_writer.register_tracker(stage_tracker)
            local_path, upload_key = await local_upload.enter_async_context(self._local_upload(object_key, path))
            document = await _load_document(local_path, metadata, partition, object_key=upload_key)
            # One indexation timestamp for this file, shared by the Milvus chunks
            # (via the store stage) and the Postgres catalog row, so they agree.
            row: dict[str, Any] = {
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
            if attempt is not None:
                row["attempt"] = attempt
            # DB-resolved enrichment prompts (contextualizer/topic-tagger/caption)
            # for this partition; each stage prefers its row value over the
            # process-wide disk default. Absent keys leave the disk fallback.
            if resolved_prompts:
                row.update(resolved_prompts)
            if isinstance(self._pipeline, IndexingPipeline):
                row = await self._pipeline.run(row, stage_tracker=stage_tracker, stop_requested=stop_requested)
            else:
                row = await self._pipeline.run(row)
            await _release_local_upload(local_upload, log)
            _safe_stage_tracker_call(stage_tracker, "set_phase", StageTaskPhase.FINALIZING)
            stored_count = row.get("stored_count", 0)
            if stored_count == 0:
                raise NoIndexableContentError("No indexable content was extracted from this document.")
            indexed_at = row.get("indexed_at")
            catalog_config = _with_embedder_provenance(indexation_config, row.get("embedder_provenance"))
            degraded_stages = normalize_degraded_stages(row.get("degraded_stages"))

            if self._document_repo is not None:
                cleaner = self._originals_cleaner
                # Read under the fence, before the commit points the row elsewhere.
                replaced_original = (
                    await cleaner.original_of(file_id, partition) if replace and cleaner is not None else None
                )
                if on_catalog_write is not None:
                    on_catalog_write(True)
                try:
                    write = _write_catalog_record(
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
                        queue_attempt=attempt,
                        queue_owner=lease_owner,
                    )
                    wrote_catalog = await (
                        write if on_catalog_write is None else _catalog_write_outliving_a_stop(write, on_catalog_write)
                    )
                except (FileFenceLostError, CatalogWriteNotStartedError):
                    # Refused, or never begun (no connection, no transaction): nothing
                    # was written, so this run's chunks aren't the file's.
                    if on_catalog_write is not None:
                        on_catalog_write(False)
                    raise
                except Exception:
                    if attempt is not None:
                        catalog_outcome_unknown = True
                        if on_catalog_write is not None:
                            on_catalog_write(None)
                    else:
                        catalog_write_raised = True
                    raise
                if not wrote_catalog:
                    if on_catalog_write is not None:
                        on_catalog_write(False)
                    raise RuntimeError("Catalog row was not written after vector indexing")
                catalog_written = True
                await _delete_replaced_chunks_after_catalog(
                    vector_store=self._vector_store or getattr(self._pipeline, "vector_store", None),
                    row=row,
                    timeout=getattr(getattr(self._pipeline, "timeouts", None), "store", None),
                )
                if cleaner is not None and replaced_original is not None:
                    # Before the fence is released: once it is, another
                    # replace of this file can start.
                    await cleaner.delete_unreferenced([replaced_original])
            if self._topic_tag_repo is not None:
                await _replace_topic_tags_if_needed(
                    topic_tag_repo=self._topic_tag_repo,
                    row=row,
                    metadata=metadata,
                    partition=partition,
                    indexation_config=indexation_config,
                    queue_token=(task_id, attempt, lease_owner) if attempt is not None else None,
                )
            if before_success is not None:
                await before_success()
            if attempt is None:
                await self.release_file_fence(partition=partition, file_id=file_id, holder_id=fence_holder_id)
            finish_stage_tracker_once()
            completion_outcome = await self._task_state.complete(task, degraded_stages)
            if completion_outcome == "cancelled":
                log.info("Task was cancelled or lost its lease after the catalog commit; suppressing terminal callback")
                return {
                    "stored_count": row.get("stored_count", 0),
                    "stage": row.get("stage", ""),
                    "degraded_stages": degraded_stages,
                }
            elif completion_outcome != "completed":
                raise RuntimeError(f"Task state manager rejected completion for task {task_id}")
        except _TaskCancelledBeforeStart:
            # The task state already told us this task is cancelled — no need to
            # ask it again, and a cancellation must not fire an error callback.
            raise RuntimeError(f"Task {task_id} was cancelled before indexing started") from None
        except Exception as exc:
            error_reason = failure_reason_from_exception(exc)
            # Once, for the task state and the callback alike: they can't disagree.
            failure = classify_failure(exc)
            try:
                finish_stage_tracker_once()
                should_cleanup_vectors = row is not None and (
                    row.get("stored_count", 0) > 0 or row.get("stage") == "store_failed"
                )
                if catalog_write_raised and should_cleanup_vectors:
                    # It may have committed, the connection lost after: then
                    # these chunks are the file's. Removed only when the row
                    # shows the write didn't land.
                    committed = await _catalog_write_landed(
                        self._document_repo,
                        partition=partition,
                        file_id=file_id,
                        indexed_at=row.get("indexed_at") if row is not None else None,
                    )
                    if committed is not False:
                        log.warning(
                            "The catalog write raised but its row may have committed; keeping the file's chunks",
                            committed=committed,
                        )
                        should_cleanup_vectors = False
                if not catalog_written and not catalog_outcome_unknown and should_cleanup_vectors:
                    await _cleanup_indexed_vectors(
                        vector_store=self._vector_store or getattr(self._pipeline, "vector_store", None),
                        collection=self._collection,
                        metadata=metadata,
                        partition=partition,
                        task_id=task_id,
                        attempt=attempt,
                    )
                if attempt is None:
                    await self.release_file_fence(partition=partition, file_id=file_id, holder_id=fence_holder_id)
                tb = traceback.format_exc()
                if on_failure_report is not None:
                    on_failure_report()
                try:
                    was_failed = await self._task_state.fail(task, failure, tb, error_reason)
                except Exception as report_error:
                    # The outcome is unknown: whatever settles the task later
                    # tells the client. (The Ray adapter answers True itself
                    # when its actor is unreachable.)
                    log.opt(exception=exc).error(
                        "File indexing failed; its outcome could not be recorded.",
                        error_reason=error_reason,
                        report_error=str(report_error),
                    )
                    was_failed = False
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
                    callback_url,
                    partition,
                    file_id,
                    "error",
                    metadata,
                    callback_token=callback_token,
                    failure=failure,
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
            await _release_local_upload(local_upload, log)
        # The raw upload is purged (when configured) by the enclosing actor, not
        # here: cleanup must also cover failures that happen *before* this method
        # runs (catalog/registry init, the SERIALIZING state update). See
        # ``delete_uploaded_file`` and ``IndexerWorkerActor.process_file``.


async def _release_local_upload(local_upload: AsyncExitStack, log: Any) -> None:
    """Release the upload's local copy; again is a no-op. A failure is only logged."""
    try:
        await local_upload.aclose()
    except Exception as exc:  # noqa: BLE001 - a leftover local copy must not change the task's outcome
        log.warning(f"Could not release the local copy of the upload: {exc}")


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


#: How long a run stopped while its catalog write is in flight waits for that
#: write's outcome. Within the queue worker's stop budget: a stopped run waits
#: either for this or for a vector write in flight, never both.
CATALOG_WRITE_WAIT_SECONDS = 10.0

#: Catalog writes still running after a stop gave up waiting for them, held
#: until they end: the event loop keeps only a weak reference to a task.
_outliving_writes: set[asyncio.Future[Any]] = set()


def _read_outcome(task: asyncio.Future[Any]) -> None:
    if not task.cancelled():
        task.exception()


async def _catalog_write_outliving_a_stop(
    write: Awaitable[bool], on_catalog_write: Callable[[bool | None], None]
) -> bool:
    """Run the catalog *write*; stopped meanwhile, tell *on_catalog_write* whether it wrote, then stop.

    The write is one transaction under the attempt's token: it commits or it
    doesn't, whatever the stop. Cancelled along with the run, its outcome
    would be unknown, and the caller couldn't tell whether the run's chunks
    are the file's: another attempt of the job may have committed the file
    meanwhile, under the same job id. So a stop lets the write finish, for
    at most ``CATALOG_WRITE_WAIT_SECONDS``. One that surely wrote nothing
    (refused for a lost fence, never begun, or nothing to write) takes the announcement
    back (``False``). One whose outcome is unknown says so (``None``): still
    going after the wait, cancelled, or failed for another reason, which can
    come after the commit (a connection lost on its release). Its chunks
    then stay, since removing them could remove the file's.
    """
    task = asyncio.ensure_future(write)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        try:
            await asyncio.wait({task}, timeout=CATALOG_WRITE_WAIT_SECONDS)
        except asyncio.CancelledError:
            pass  # stopped again: decide on what is known now
        if not task.done():
            _outliving_writes.add(task)
            task.add_done_callback(_outliving_writes.discard)
            task.add_done_callback(_read_outcome)
            on_catalog_write(None)
        elif task.cancelled():
            on_catalog_write(None)
        elif isinstance(task.exception(), (FileFenceLostError, CatalogWriteNotStartedError)) or (
            task.exception() is None and not task.result()
        ):
            on_catalog_write(False)
        elif task.exception() is not None:
            # Lost the connection, say, possibly after the commit.
            on_catalog_write(None)
        raise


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
    queue_attempt: int | None = None,
    queue_owner: str | None = None,
) -> bool:
    """Record an indexed file in the catalog, which is what makes it visible.

    With ``embedder_fingerprint``, the repo first checks that the partition's
    embedder is still the config the vectors were built with, and refuses the
    file otherwise (#958); the caller's failure path then removes its vectors.

    A new file consumes the file slot reserved under ``task_id``: a
    quota-capped upload runs under its reservation's id (#664). Any other task
    holds no slot, and the insert counts the file instead.

    ``queue_attempt`` and ``queue_owner``, a queue attempt's fencing token:
    the commit is refused unless that attempt still holds its job, and it
    records the job as the file's ``indexed_by_job``.
    """
    file_id = metadata.get("file_id", "")
    file_metadata = {key: value for key, value in metadata.items() if key != "page"}
    file_metadata["degraded_stages"] = list(degraded_stages or [])
    config_kwargs = {"indexation_config": indexation_config} if indexation_config is not None else {}
    if embedder_fingerprint is not None:
        config_kwargs["embedder_fingerprint"] = embedder_fingerprint
    if fence_holder_id is not None:
        config_kwargs["fence_holder_id"] = fence_holder_id
    if queue_attempt is not None or queue_owner is not None:
        config_kwargs["queue_attempt"] = queue_attempt
        config_kwargs["queue_owner"] = queue_owner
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


async def _catalog_write_landed(
    doc_repo: Any, *, partition: str, file_id: str | None, indexed_at: datetime | None
) -> bool | None:
    """After a catalog write that raised: whether it committed, read back under the file's fence.

    A committed write stamped the row with this run's ``indexed_at``, which
    the chunks carry too; the fence keeps any other writer out meanwhile.
    ``True``: the row carries it, so the chunks are the file's. ``False``:
    no row, or one with another stamp, so nothing landed. ``None``: the read
    failed, or the run had no stamp to compare (the store stage always sets
    one), so the outcome is unknown.
    """
    if doc_repo is None or not file_id:
        return None
    try:
        recorded = await doc_repo.get_indexed_documents([(partition, file_id)])
    except Exception:  # noqa: BLE001 - unknown: the chunks stay
        return None
    stamped = recorded.get((partition, file_id))
    if stamped is None:
        return False
    if indexed_at is None:
        return None
    return stamped == indexed_at


async def _cleanup_indexed_vectors(
    *,
    vector_store: Any,
    collection: str,
    metadata: dict[str, Any],
    partition: str,
    task_id: str,
    attempt: int | None = None,
) -> None:
    """Remove the chunks this run stored; a queue attempt's only, never another attempt's."""
    file_id = metadata.get("file_id")
    if vector_store is None or not file_id or not task_id:
        return
    try:
        if await vector_store.collection_exists(collection):
            if attempt is not None:
                await remove_attempt_vectors(
                    vector_store, partition=partition, file_id=file_id, job_id=task_id, attempt=attempt
                )
            else:
                await vector_store.delete_by_filter(
                    {
                        "partition": partition,
                        "file_id": file_id,
                        INDEXING_TASK_ID_METADATA_KEY: str(task_id),
                    }
                )
    except Exception:
        # Preserve the original indexing failure. A later file delete still runs
        # the broader partition/file cleanup path if this best-effort sweep fails.
        return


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
    queue_token: tuple[str, int, str] | None = None,
) -> None:
    """Replace the document's topic tags with this run's.

    *queue_token* is a queue attempt's ``(job_id, attempt, owner)``: its tags
    are written only while it still holds its job, in the statement that
    writes them. A stale attempt, whose lease expired after its catalog
    commit, would otherwise overwrite the tags its successor wrote. It then
    writes nothing, and its completion is refused as stale.
    """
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
    if queue_token is not None:
        job_id, attempt, owner = queue_token
        if not await topic_tag_repo.replace_for_queue_attempt(
            file_id, partition, tags, job_id=job_id, attempt=attempt, owner=owner
        ):
            logger.bind(task_id=job_id, file_id=file_id, partition=partition).info(
                "The attempt no longer holds its job; leaving the topic tags to its successor"
            )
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
    *,
    object_key: str | None = None,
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
        # The upload's local copy (``IndexerWorker._local_upload``), valid for
        # the whole pipeline run: path-based parsers read it in place instead
        # of writing a temp file. A parser pool, which may run on another node,
        # is handed its key with it and reads the object where it runs.
        source_path=str(p),
        object_key=object_key,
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


async def delete_uploaded_file(store: ObjectStore, key: str, logger: Any) -> None:
    """Delete a task's upload, swallowing any cleanup error.

    Called from the actor boundary (``IndexerWorkerActor.process_file``) for an
    upload not kept after indexing, so a client that manages its own files
    never has a stored copy left behind — even when indexing fails before the
    pipeline runs. A failed delete must never turn indexing into a failure, so
    the error is logged and discarded.
    """
    try:
        await store.delete(key)
        logger.debug(f"Deleted input file: {key}")
    except Exception as cleanup_err:  # noqa: BLE001 - cleanup must not fail the task
        logger.warning(f"Failed to delete input file {key}: {cleanup_err}")


__all__ = ["IndexerWorker", "delete_uploaded_file"]
