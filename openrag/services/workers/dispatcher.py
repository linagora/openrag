from __future__ import annotations

import asyncio
import traceback
import uuid
from collections.abc import Awaitable, Mapping
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from core.indexing.dispatcher import IndexingDispatcher
from core.indexing.file_fences import FileFences, delete_in_progress, indexing_in_progress, target_exists
from core.models.catalog import (
    CONTENT_CLAIM_TOKEN_METADATA_KEY,
    COPY_CONTENT_CLAIM_TOKEN_PREFIX,
    INDEXING_CONTENT_CLAIM_TOKEN_PREFIX,
    TASK_CREATED_AT_METADATA_KEY,
    TASK_FINISHED_AT_METADATA_KEY,
    TERMINAL_TASK_STATES,
    DocumentStatus,
    FileFenceKind,
    IndexationJob,
    reconcile_task_state,
)
from core.utils import object_keys
from core.utils.cancellation import wait_out
from core.utils.consts import is_internal_metadata_key, metadata_kept_on_replace, strip_internal_metadata
from core.utils.error_summary import extract_task_error_reason, failure_reason_from_exception
from core.utils.exceptions import (
    CatalogWriteNotStartedError,
    ConflictError,
    DocumentNotFoundError,
    ObjectNotFoundError,
    PartitionNotFoundError,
    ServiceUnavailableError,
    mark_indexing_worker_may_be_running,
)
from core.utils.logging import get_logger
from core.vector_stores.vector_field import is_vector_field_key
from ray.exceptions import TaskCancelledError
from services.storage.originals import OriginalsCleaner
from services.workers.embedder_provenance import embedder_provenance
from services.workers.failure_reporting import submit_task_failure
from services.workers.ray_utils import (
    RemoteTimeoutError,
    call_ray_actor_with_timeout,
    retry_idempotent_ray_actor_method,
)
from services.workers.stages.store import INDEXING_TASK_ID_METADATA_KEY
from services.workers.task_cancellation import cancel_active_indexing_tasks

if TYPE_CHECKING:
    from core.ports.object_store import ObjectStore
    from core.ports.partition_repo import PartitionRepository
from services.workers.task_state import (
    QUEUE_REFUSED_CANCELLED,
    QUEUE_REFUSED_FILE_DELETING,
    QUEUE_REFUSED_FILE_INDEXING,
    QUEUE_REFUSED_INDEXING_CAPACITY,
    TASK_JOB_OUTCOME_PENDING_METADATA_KEY,
    read_ref_when_settled,
)

logger = get_logger()

DEFAULT_TIMEOUT = 60.0
_FILE_DELETE_FENCE_RENEW_INTERVAL_SECONDS = 30.0
_REQUIRE_EXISTING_PARTITION_KWARG = "require_existing_partition"


class WorkerDispatcher(IndexingDispatcher):
    """Dispatcher that routes new indexing jobs through ``IndexerPool``.

    File mutation paths use the storage ports directly so the API no longer
    depends on the legacy ``Indexer`` actor being present.
    """

    def __init__(
        self,
        *,
        pool: Any,
        task_state_manager: Any,
        completion_tracker: Any,
        vector_store: Any,
        document_repo: Any,
        workspace_repo: Any,
        collection: str,
        job_repo: Any = None,
        file_fence_repo: Any = None,
        originals_cleaner: OriginalsCleaner | None = None,
        upload_store: ObjectStore | None = None,
        partition_repo: PartitionRepository | None = None,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> None:
        self._pool = pool
        self._tsm = task_state_manager
        self._completion_tracker = completion_tracker
        self._vector_store = vector_store
        self._document_repo = document_repo
        self._workspace_repo = workspace_repo
        self._job_repo = job_repo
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
        # Tells a refused copy whose winning row went from a missing partition;
        # ``None`` (tests) rechecks the row instead, so reports every such
        # refusal as a missing partition.
        self._partition_repo = partition_repo

    async def _call(self, future: Any, task_description: str) -> Any:
        from services.workers.ray_utils import call_ray_actor_with_timeout

        return await call_ray_actor_with_timeout(
            future=future,
            timeout=self._timeout,
            task_description=task_description,
        )

    async def _call_method(self, submit: Any, task_description: str) -> Any:
        """Submit an actor call inside the availability boundary."""
        from services.workers.ray_utils import call_ray_actor_method_with_timeout

        return await call_ray_actor_method_with_timeout(
            submit=submit,
            timeout=self._timeout,
            task_description=task_description,
        )

    async def _set_queued_details(
        self,
        task_id: str,
        *,
        file_id: str | None,
        partition: str,
        metadata: dict[str, Any],
        user_id: int | None,
        reject_if_file_active: bool = False,
    ) -> dict[str, Any]:
        """Register the task as QUEUED and report whether the actor took it.

        Returns the ``{"accepted", "reason", "existing_task_id"}`` shape of
        ``set_queued_details_v2``. Against an actor left by an earlier release
        this degrades to the boolean method, which has no admission fence — the
        submission is then accepted exactly as it was before this fence existed,
        never refused on a guess.
        """
        remote_v2 = _remote_actor_method(self._tsm, "set_queued_details_v2")
        if remote_v2 is not None:
            outcome = await retry_idempotent_ray_actor_method(
                submit=lambda: remote_v2(
                    task_id,
                    file_id=file_id,
                    partition=partition,
                    metadata=metadata,
                    user_id=user_id,
                    reject_if_file_active=reject_if_file_active,
                ),
                recovery_timeout=self._timeout,
                task_description=f"set_queued_details_v2({task_id})",
            )
            if isinstance(outcome, dict):
                return outcome
            return _queue_admitted(outcome is not False)

        remote = _remote_actor_method(self._tsm, "set_queued_details")
        if remote is not None:
            if reject_if_file_active:
                logger.bind(task_id=task_id, file_id=file_id, partition=partition).warning(
                    "TaskStateManager predates the file admission fence; a duplicate upload cannot be refused"
                )
            accepted = await retry_idempotent_ray_actor_method(
                submit=lambda: remote(
                    task_id,
                    file_id=file_id,
                    partition=partition,
                    metadata=metadata,
                    user_id=user_id,
                ),
                recovery_timeout=self._timeout,
                task_description=f"set_queued_details({task_id})",
            )
            return _queue_admitted(accepted is not False)

        # Unreachable while bootstrap replaces any TaskStateManager without
        # set_queued_details_v2; kept for a handle that somehow predates both.
        logger.bind(task_id=task_id, file_id=file_id, partition=partition).warning(
            "TaskStateManager has no atomic queue registration; registering state and details separately, "
            "without the file admission fence"
        )
        await self._call_method(
            lambda: self._tsm.set_state.remote(task_id, "QUEUED"),
            task_description=f"set_state({task_id})",
        )
        await self._call_method(
            lambda: self._tsm.set_details.remote(
                task_id,
                file_id=file_id,
                partition=partition,
                metadata=metadata,
                user_id=user_id,
            ),
            task_description=f"set_details({task_id})",
        )
        return _queue_admitted(True)

    async def _active_content_claim_tokens(self, partition: str) -> set[str] | None:
        """Return task tokens whose content reservations must be preserved.

        ``None`` disables orphan recovery for an older TaskStateManager that
        cannot provide the active-task lookup.  That fallback keeps rolling
        deployments conservative.
        """
        remote = _remote_actor_method(self._tsm, "get_content_claim_task_ids")
        if remote is None:
            return None
        task_ids = await self._call_method(
            lambda: remote(partition=partition),
            task_description=f"get_active_content_claim_tokens({partition})",
        )
        if not isinstance(task_ids, (list, set, tuple)):
            raise RuntimeError("TaskStateManager returned invalid claim owners for content claim recovery")
        return {f"{INDEXING_CONTENT_CLAIM_TOKEN_PREFIX}{task_id}" for task_id in task_ids}

    async def _recover_inactive_content_claim(self, *, partition: str, content_sha256: str) -> bool:
        get_lease = getattr(self._document_repo, "get_recoverable_content_sha256_claim", None)
        release_lease = getattr(self._document_repo, "release_recoverable_content_sha256_claim", None)
        if not callable(get_lease) or not callable(release_lease):
            return False

        lease = await get_lease(partition=partition, content_sha256=content_sha256)
        if lease is None:
            return False
        active_claim_tokens = await self._active_content_claim_tokens(partition)
        if active_claim_tokens is None or lease.claim_token in active_claim_tokens:
            return False

        # The lease contains the expiry value observed before the fresh owner
        # lookup. A concurrent renewal changes that value, so the repository's
        # conditional delete fails instead of reclaiming a live reservation.
        return bool(await release_lease(lease))

    async def _active_indexing_task_for_file(self, *, partition: str, file_id: str) -> str | None:
        """Return the task indexing ``file_id`` right now, or ``None``.

        ``None`` also covers an older TaskStateManager without the lookup, and a
        lookup that failed: the caller then keeps the label it already had. The
        submission is refused either way, so an unavailable or slow actor must
        not turn that 409 into a 503 or a 500.
        """
        remote = _remote_actor_method(self._tsm, "get_active_indexing_task_for_file")
        if remote is None:
            return None
        try:
            task_id = await self._call_method(
                lambda: remote(partition=partition, file_id=file_id),
                task_description=f"get_active_indexing_task_for_file({partition}, {file_id})",
            )
        except Exception as exc:
            logger.bind(partition=partition, file_id=file_id).warning(
                "Could not look up the task indexing this file; keeping the content conflict",
                error=str(exc),
            )
            return None
        return task_id if isinstance(task_id, str) and task_id else None

    async def _begin_worker_submission(self, task_id: str) -> bool:
        remote = _remote_actor_method(self._tsm, "begin_worker_submission")
        if remote is None:
            # Older task-state actors do not recover claims early, so their
            # existing conservative behavior is safe during a rolling deploy.
            return True
        accepted = await retry_idempotent_ray_actor_method(
            lambda: remote(task_id),
            recovery_timeout=self._timeout,
            task_description=f"begin_worker_submission({task_id})",
        )
        return accepted is True

    async def _begin_file_delete_fence(self, *, file_id: str, partition: str, fence_id: str) -> None:
        remote = _remote_actor_method(self._tsm, "begin_file_delete")
        if remote is None:
            raise RuntimeError("TaskStateManager does not expose file delete fencing for delete cleanup")
        await retry_idempotent_ray_actor_method(
            lambda: remote(partition=partition, file_id=file_id, fence_id=fence_id),
            recovery_timeout=self._timeout,
            task_description=f"begin_file_delete({partition}, {file_id})",
        )

    async def _end_file_delete_fence(self, *, file_id: str, partition: str, fence_id: str) -> None:
        remote = _remote_actor_method(self._tsm, "end_file_delete")
        if remote is None:
            raise RuntimeError("TaskStateManager does not expose file delete fencing for delete cleanup")
        await retry_idempotent_ray_actor_method(
            lambda: remote(partition=partition, file_id=file_id, fence_id=fence_id),
            recovery_timeout=self._timeout,
            task_description=f"end_file_delete({partition}, {file_id})",
        )

    async def _renew_file_delete_fence(self, *, file_id: str, partition: str, fence_id: str) -> None:
        remote = _remote_actor_method(self._tsm, "renew_file_delete")
        if remote is None:
            raise RuntimeError("TaskStateManager does not expose renewable file delete fencing")
        while True:
            await asyncio.sleep(_FILE_DELETE_FENCE_RENEW_INTERVAL_SECONDS)
            renewed = await retry_idempotent_ray_actor_method(
                lambda: remote(partition=partition, file_id=file_id, fence_id=fence_id),
                recovery_timeout=self._timeout,
                task_description=f"renew_file_delete({partition}, {file_id})",
            )
            if renewed is not True:
                raise RuntimeError("File delete fence lease was lost during cleanup")

    async def _delete_with_renewable_fence(self, *, file_id: str, partition: str, fence_id: str) -> None:
        # The Postgres fence is renewed on its own (hold), so a slow
        # TaskStateManager renewal can't hold it past its deadline. hold also
        # releases it, except after a delete stopped midway, whose vector
        # delete may still land: that fence is left to expire.
        delete_task = asyncio.create_task(
            self._file_fences.hold(
                partition=partition,
                file_id=file_id,
                holder_id=fence_id,
                holder_kind=FileFenceKind.DELETE,
                work=lambda: self._delete_file_with_fence(file_id=file_id, partition=partition),
            )
        )
        renewal_task = asyncio.create_task(
            self._renew_file_delete_fence(file_id=file_id, partition=partition, fence_id=fence_id)
        )
        try:
            done, _ = await asyncio.wait({delete_task, renewal_task}, return_when=asyncio.FIRST_COMPLETED)
            if renewal_task in done:
                await renewal_task
            await delete_task
        finally:
            for task in (delete_task, renewal_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(delete_task, renewal_task, return_exceptions=True)

    async def _claim_content(
        self,
        *,
        partition: str,
        file_id: str,
        content_sha256: str | None,
        claim_token: str,
        replace: bool,
    ) -> bool:
        """Reserve the upload's content in the partition. Returns whether a claim was taken."""
        if not content_sha256:
            return False
        claim_kwargs = {
            "file_id": file_id,
            "partition": partition,
            "content_sha256": content_sha256,
            "claim_token": claim_token,
            "replace": replace,
        }
        conflicting_file_id = await self._document_repo.claim_content_sha256(**claim_kwargs)
        if conflicting_file_id is not None and await self._recover_inactive_content_claim(
            partition=partition,
            content_sha256=content_sha256,
        ):
            conflicting_file_id = await self._document_repo.claim_content_sha256(**claim_kwargs)
        if conflicting_file_id is not None:
            # A retry of an upload still being indexed sends the same bytes
            # under the same file_id, so it is the first task's own claim
            # that turns it away here, before the admission fence below
            # ever sees it. Name that task rather than pointing the client
            # at a file the catalog does not show yet. Only for a first-time
            # upload, the one the fence applies to: a replace keeps the
            # content conflict it always got.
            if conflicting_file_id == file_id and not replace:
                busy_task_id = await self._active_indexing_task_for_file(partition=partition, file_id=file_id)
                if busy_task_id is not None:
                    raise indexing_in_progress(file_id, partition, busy_task_id)
            raise ConflictError(
                f"This document already exists in partition '{partition}'.",
                code="DOCUMENT_CONTENT_EXISTS",
                existing_file_id=conflicting_file_id,
            )
        return True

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
        task_id = task_id or uuid.uuid4().hex
        file_id = str(metadata.get("file_id") or "")
        content_sha256 = metadata.get("content_sha256")
        content_claim_token = f"{INDEXING_CONTENT_CLAIM_TOKEN_PREFIX}{task_id}"
        claimed_content = False
        fenced = await self._file_fences.acquire_for_indexing(partition=partition, file_id=file_id, holder_id=task_id)

        async def release_fence() -> None:
            if fenced:
                await self._file_fences.release(partition=partition, file_id=file_id, holder_id=task_id)

        try:
            claimed_content = await self._claim_content(
                partition=partition,
                file_id=file_id,
                content_sha256=content_sha256,
                claim_token=content_claim_token,
                replace=replace,
            )
        except BaseException:
            await release_fence()
            raise

        user_metadata = {
            key: value
            for key, value in metadata.items()
            if key
            not in {
                "file_id",
                "source",
                "object_key",
                TASK_CREATED_AT_METADATA_KEY,
                TASK_FINISHED_AT_METADATA_KEY,
                TASK_JOB_OUTCOME_PENDING_METADATA_KEY,
            }
        }
        user_metadata[TASK_CREATED_AT_METADATA_KEY] = _utc_now_iso()
        task_details = {
            "file_id": file_id,
            "partition": partition,
            "metadata": user_metadata,
            "user_id": user.get("id") if user else None,
        }

        async def release_claim() -> None:
            await release_fence()
            if claimed_content:
                await self._document_repo.release_content_sha256_claim(
                    file_id=file_id,
                    partition=partition,
                    content_sha256=content_sha256,
                    claim_token=content_claim_token,
                )

        try:
            # A first-time upload is fenced against a task already indexing the
            # same file: the second one can only redo the first one's work and
            # then fail on the catalog insert, after a full parse and embed. A
            # replace is not fenced — re-indexing a file that already exists is
            # what it is for.
            admission = await self._set_queued_details(task_id, reject_if_file_active=not replace, **task_details)
        except BaseException:
            await release_claim()
            raise
        if not admission["accepted"]:
            await release_claim()
            busy_task_id = admission.get("existing_task_id")
            reason = admission.get("reason")
            if reason == QUEUE_REFUSED_FILE_INDEXING and busy_task_id:
                raise indexing_in_progress(file_id, partition, busy_task_id)
            if reason == QUEUE_REFUSED_FILE_DELETING:
                raise delete_in_progress(file_id, partition)
            if reason == QUEUE_REFUSED_CANCELLED:
                raise RuntimeError(f"Task {task_id} was cancelled before it queued")
            if reason == QUEUE_REFUSED_INDEXING_CAPACITY:
                raise ServiceUnavailableError(
                    "Indexing is temporarily paused because task capacity is full "
                    "(queued or running work and unsaved job outcomes). Please retry shortly.",
                    # Preserve this API code so existing clients keep retrying it.
                    code="INDEXING_OUTCOME_BACKLOG",
                )
            # Only an older TaskStateManager, whose boolean answer gives no reason.
            raise RuntimeError(f"Task {task_id} for file {file_id!r} in partition {partition!r} was refused")

        task: Any | None = None
        submission_started = False
        try:
            # Inside the try: _record_job swallows errors but not a cancellation,
            # which would otherwise leave the fence and the content claim held.
            await self._record_job(
                task_id,
                status=DocumentStatus.QUEUED,
                partition=partition,
                file_id=file_id,
                filename=task_details["metadata"].get("filename"),
                user_id=task_details["user_id"],
            )
            # A replace keeps what the caller gave the previous version. Read
            # only once the task is admitted, so no delete fits between the read
            # and the write: one that ended before leaves no row, or the
            # recreated one, to read; one that starts after sees the task and
            # stops it before its catalog write. Under the fence too: a metadata
            # update that ended before is kept, and with FILE_FENCES=postgres
            # none can start until the task settles; without fences, one made
            # meanwhile is still overwritten.
            kept_metadata = (
                metadata_kept_on_replace(await self._document_repo.get_file_metadata(file_id, partition))
                if replace
                else {}
            )
            # The request's keys win. The task's details above and the callback
            # keep only those: the callback echoes what the caller sent.
            worker_metadata = {**kept_metadata, **metadata}
            if claimed_content:
                worker_metadata[CONTENT_CLAIM_TOKEN_METADATA_KEY] = content_claim_token
            submit_kwargs: dict[str, Any] = {
                "task_id": task_id,
                "path": path,
                "metadata": worker_metadata,
                "partition": partition,
                "user": user,
                "workspace_ids": workspace_ids,
                "replace": replace,
                "indexation_config": indexation_config,
                "embedder_name": embedder_name,
                "callback_url": callback_url,
                "callback_token": callback_token,
            }
            if kept_metadata:
                submit_kwargs["callback_metadata"] = dict(metadata)
            if metadata.get("object_key"):
                # The worker reads, deletes and copies the upload by its key;
                # ``path``, its ``source``, is read only without one.
                submit_kwargs["object_key"] = metadata["object_key"]
            if require_existing_partition:
                submit_kwargs[_REQUIRE_EXISTING_PARTITION_KWARG] = True
            if fenced:
                # The worker's catalog write checks this holder, and the pool
                # renews the fence until the task settles.
                submit_kwargs["fence_holder_id"] = task_id
            if claimed_content:
                still_owned = await self._document_repo.renew_content_sha256_claim(
                    file_id=file_id,
                    partition=partition,
                    content_sha256=content_sha256,
                    claim_token=content_claim_token,
                )
                if not still_owned:
                    raise ConflictError(
                        "The content reservation expired before indexing started. Please retry the upload.",
                        code="DOCUMENT_CONTENT_CLAIM_LOST",
                    )
            if not await self._begin_worker_submission(task_id):
                raise RuntimeError(f"Task {task_id} was rejected before worker submission")
            submission_started = True
            task = await self._submit_indexing_task(
                task_id,
                submit_kwargs,
                allow_legacy_retry=allow_legacy_require_existing_partition_retry,
            )
            self._track_completion(task_id, task)
        except BaseException as exc:
            submission_outcome_unknown = submission_started and task is None
            mark_submit_failed = not submission_outcome_unknown
            # Whether no worker can still commit: never submitted, or cancelled
            # and settled. Only then is the fence released here; otherwise the
            # pool releases it when the task settles.
            worker_stopped = task is None and not submission_outcome_unknown
            try:
                if task is not None:
                    mark_submit_failed = await self._cancel_submitted_task(task_id, task)
                    worker_stopped = mark_submit_failed
                    if mark_submit_failed:
                        await self._cleanup_submitted_vectors(task_id, metadata=metadata, partition=partition)
                if not submission_outcome_unknown:
                    await self._record_finished_at(task_id, task_details)
                    if mark_submit_failed:
                        tb = traceback.format_exc()
                        error_reason = failure_reason_from_exception(exc)
                        await self._mark_submit_failed(task_id, tb, error_reason)
                        # The completion tracker never saw this task, so nothing
                        # else settles its row: it would stay QUEUED until a
                        # restart reconciled it, long after the actor forgot the
                        # failure.
                        await self._record_job(
                            task_id,
                            status=DocumentStatus.FAILED,
                            partition=partition,
                            file_id=file_id,
                            filename=task_details["metadata"].get("filename"),
                            user_id=task_details["user_id"],
                            error=tb,
                            error_reason=error_reason,
                            completed_at=datetime.now(UTC),
                        )
            except BaseException as cleanup_exc:
                # A cancel that failed or timed out never confirmed the worker
                # stopped, so its error must keep the upload and its slot too.
                if not worker_stopped:
                    mark_indexing_worker_may_be_running(cleanup_exc)
                raise
            finally:
                if worker_stopped:
                    await release_fence()
                if claimed_content and not submission_outcome_unknown and (task is None or mark_submit_failed):
                    await self._document_repo.release_content_sha256_claim(
                        file_id=file_id,
                        partition=partition,
                        content_sha256=content_sha256,
                        claim_token=content_claim_token,
                    )
            if submission_outcome_unknown:
                # The pool may have launched a worker that has not read the
                # uploaded file yet; tell the caller to keep it on disk.
                mark_indexing_worker_may_be_running(exc)
            raise
        return task_id

    def _track_completion(self, task_id: str, task: Any) -> None:
        self._completion_tracker.track.remote(task_id, {"ref": task})

    async def _record_finished_at(self, task_id: str, task_details: dict[str, Any]) -> None:
        metadata = dict(task_details["metadata"])
        metadata[TASK_FINISHED_AT_METADATA_KEY] = _utc_now_iso()
        try:
            await self._call_method(
                lambda: self._tsm.set_details.remote(task_id, **{**task_details, "metadata": metadata}),
                task_description=f"set_finished_at({task_id})",
            )
        except Exception as exc:
            logger.warning("Failed to record indexing task completion time", task_id=task_id, error=str(exc))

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

    async def _submit_indexing_task(
        self,
        task_id: str,
        submit_kwargs: dict[str, Any],
        *,
        allow_legacy_retry: bool,
    ) -> Any:
        try:
            return await self._submit_indexing_task_once(task_id, submit_kwargs)
        except Exception as exc:
            if not allow_legacy_retry or not _is_legacy_require_existing_partition_rejection(exc):
                raise
            logger.warning(
                "Indexer actor rejected require_existing_partition; retrying without it for rolling-deploy compatibility",
                task_id=task_id,
            )
            legacy_kwargs = dict(submit_kwargs)
            legacy_kwargs.pop(_REQUIRE_EXISTING_PARTITION_KWARG, None)
            return await self._submit_indexing_task_once(task_id, legacy_kwargs)

    async def _submit_indexing_task_once(self, task_id: str, submit_kwargs: dict[str, Any]) -> Any:
        # ``IndexerPool`` is a Ray actor; ``submit`` returns ``[worker_ref]``
        # (wrapped so Ray doesn't auto-dereference and block on the worker task).
        # Awaiting the submit call yields that list; element 0 is the worker ref
        # that ``cancel_task``/``ray.cancel`` must target.
        submitted = await self._call(
            self._pool.submit.remote(**submit_kwargs),
            task_description=f"submit({task_id})",
        )
        # Deserializing the ref made this process borrow it, and it is dropped
        # once handed to the completion tracker.
        read_ref_when_settled(submitted[0])
        return submitted[0]

    async def _mark_submit_failed(self, task_id: str, tb: str, error_reason: str) -> None:
        set_failed = getattr(self._tsm, "set_failed_if_not_cancelled", None)
        if set_failed is not None:
            await self._call_method(
                lambda: submit_task_failure(self._tsm, task_id, tb, error_reason),
                task_description=f"set_failed_if_not_cancelled({task_id})",
            )
            return
        await self._call_method(
            lambda: self._tsm.set_state.remote(task_id, "FAILED"),
            task_description=f"set_state({task_id}, FAILED)",
        )

    async def _cancel_submitted_task(self, task_id: str, task: Any) -> bool:
        import ray

        try:
            ray.cancel(task, recursive=True)
        except Exception as exc:
            logger.warning(
                "Failed to cancel submitted indexing task after dispatch failure",
                task_id=task_id,
                error=str(exc),
            )
            raise RuntimeError(f"Failed to cancel submitted indexing task {task_id}") from exc
        try:
            await call_ray_actor_with_timeout(
                future=task,
                timeout=self._timeout,
                task_description=f"cancel_submitted_task({task_id})",
            )
        except TaskCancelledError:
            return True
        except Exception as exc:
            # A RemoteTimeoutError is the task failing on a timeout of its own:
            # it has settled, so only our own wait running out is a timeout here.
            if isinstance(exc, TimeoutError) and not isinstance(exc, RemoteTimeoutError):
                logger.warning(
                    "Timed out waiting for submitted indexing task to settle after dispatch failure",
                    task_id=task_id,
                )
                raise TimeoutError(
                    f"Timed out waiting for submitted indexing task {task_id} to settle after dispatch failure"
                ) from exc
            logger.info(
                "Submitted indexing task settled after dispatch failure cancellation request",
                task_id=task_id,
                error=str(exc),
            )
            return False
        logger.info(
            "Submitted indexing task completed before dispatch failure cancellation took effect",
            task_id=task_id,
        )
        return False

    async def delete_file(self, file_id: str, partition: str) -> None:
        fence_id = uuid.uuid4().hex
        await self._begin_file_delete_fence(file_id=file_id, partition=partition, fence_id=fence_id)
        delete_failed = False
        try:
            # Taken over only once the TaskStateManager fence is held: a delete
            # that fails before that must not cost a running upload its fence.
            # One that fails after it still has: the upload's commit is refused,
            # and the client retries the delete.
            await self._file_fences.acquire_for_delete(partition=partition, file_id=file_id, holder_id=fence_id)
            await self._delete_with_renewable_fence(file_id=file_id, partition=partition, fence_id=fence_id)
        except Exception:
            delete_failed = True
            raise
        finally:
            try:
                await self._end_file_delete_fence(file_id=file_id, partition=partition, fence_id=fence_id)
            except Exception as exc:
                logger.warning(
                    "Failed to release file delete fence",
                    file_id=file_id,
                    partition=partition,
                    error=str(exc),
                )
                if not delete_failed:
                    raise

    async def _delete_file_with_fence(self, *, file_id: str, partition: str) -> None:
        cancelled = await cancel_active_indexing_tasks(
            self._tsm,
            partition=partition,
            file_id=file_id,
            timeout=self._timeout,
        )
        if cancelled:
            logger.info("Cancelled active indexing tasks before deleting file", file_id=file_id, partition=partition)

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
            return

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
        try:
            await self._upsert_entities(entities, protected_metadata=target_catalog_metadata)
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
            try:
                await self._upsert_entities(rows, protected_metadata=catalog_metadata)
            except Exception as exc:
                logger.bind(file_id=file_id, partition=partition).warning(
                    "Could not restore the chunks of a failed metadata change; sending the change again completes it",
                    error=str(exc),
                )
            raise

        await self._document_repo.update_file_metadata_in_db(file_id, partition, public_metadata)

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
        if content_sha256:
            conflicting_file_id = await self._document_repo.claim_content_sha256(
                file_id=target_file_id,
                partition=target_partition,
                content_sha256=content_sha256,
                claim_token=claim_token,
            )
            if conflicting_file_id is not None:
                raise ConflictError(
                    f"This document already exists in partition '{target_partition}'.",
                    code="DOCUMENT_CONTENT_EXISTS",
                    existing_file_id=conflicting_file_id,
                )
            claimed_content = True

        # The copy's own object of the original, once made, and whether its
        # catalog row may exist: until then, a failure deletes the object.
        own_object: str | None = None
        row_may_exist = False
        try:
            # Checked under the target's fence, which no upload can hold
            # meanwhile: the insert below would otherwise add these chunks to
            # the file already there, and its catalog write refuse the row.
            if await self._document_repo.file_exists_in_partition(file_id=target_file_id, partition=target_partition):
                raise target_exists(target_file_id, target_partition)
            # The source holds no fence, so copies of one file can run side by
            # side; it must be free before the read and unchanged after it.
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
            # Until a failure shows the row isn't in, the copy's original stays.
            row_may_exist = True
            try:
                await self._insert_entities(entities, protected_metadata=file_metadata)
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
                nothing_written = refused or isinstance(exc, CatalogWriteNotStartedError)

                async def settle() -> None:
                    nonlocal row_may_exist
                    if nothing_written or not await self._copy_committed(target_file_id, target_partition, indexed_at):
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
                await self._document_repo.release_content_sha256_claim(
                    file_id=target_file_id,
                    partition=target_partition,
                    content_sha256=content_sha256,
                    claim_token=claim_token,
                )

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

    async def _copy_committed(self, file_id: str, partition: str, indexed_at: datetime) -> bool:
        """Whether this copy's catalog row is in, told apart from any other by its ``indexed_at``.

        An answer the database can't give counts as committed: vectors left
        without a row are an orphan the reconciliation removes, while a row
        left without its vectors would show a file with nothing to search.
        """
        try:
            row = await self._document_repo.get_file_metadata(file_id, partition)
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

    async def _record_job(
        self,
        task_id: str,
        *,
        status: DocumentStatus,
        partition: str,
        file_id: str | None = None,
        filename: str | None = None,
        user_id: int | None = None,
        error: str | None = None,
        error_reason: str | None = None,
        started_at: datetime | None = None,
        completed_at: datetime | None = None,
    ) -> None:
        """Mirror a task transition to Postgres. History must never fail indexing."""
        if self._job_repo is None:
            return
        try:
            await self._job_repo.upsert_job(
                IndexationJob(
                    id=task_id,
                    status=status,
                    partition=partition,
                    file_id=file_id,
                    filename=filename,
                    user_id=user_id,
                    error=error,
                    error_reason=error_reason,
                    started_at=started_at,
                    completed_at=completed_at,
                )
            )
        except Exception as exc:
            logger.warning("Failed to record indexing job", task_id=task_id, error=str(exc))

    async def _durable_job(self, task_id: str) -> IndexationJob | None:
        """Read the durable row, or ``None`` if it cannot be read.

        Reads are best-effort for the same reason writes are: this is a
        fallback for tasks the actor has already forgotten, and a status route
        that 500s during a Postgres outage is worse than one that reports what
        the actor still knows.
        """
        if self._job_repo is None:
            return None
        try:
            return await self._job_repo.get_job(task_id)
        except Exception as exc:
            logger.warning("Failed to read durable job", task_id=task_id, error=str(exc))
            return None

    async def get_task_state(self, task_id: str) -> str | None:
        job = await self._durable_job(task_id)
        actor_state = None
        if job is None or job.status not in TERMINAL_TASK_STATES:
            try:
                actor_state = await self._call_method(
                    lambda: self._tsm.get_state.remote(task_id),
                    task_description=f"get_state({task_id})",
                )
            except Exception:
                if job is None:
                    raise
                logger.warning("Failed to read live task state", task_id=task_id)
        return reconcile_task_state(actor_state, job.status.value if job is not None else None)

    async def get_task_error(self, task_id: str) -> str | None:
        job = await self._durable_job(task_id)
        if job is not None and job.status in TERMINAL_TASK_STATES and job.error is not None:
            return job.error
        try:
            error = await self._call_method(
                lambda: self._tsm.get_error.remote(task_id),
                task_description=f"get_error({task_id})",
            )
        except Exception:
            if job is None:
                raise
            logger.warning("Failed to read live task error", task_id=task_id)
            error = None
        return error if error is not None else (job.error if job is not None else None)

    async def get_task_error_reason(self, task_id: str) -> str | None:
        job = await self._durable_job(task_id)
        if job is not None and job.status in TERMINAL_TASK_STATES and job.error_reason is not None:
            return job.error_reason
        method_names = getattr(self._tsm, "_ray_actor_method_names", None)
        supports_reason = isinstance(method_names, (frozenset, list, set, tuple)) and (
            "get_error_reason" in method_names
        )
        if supports_reason:
            try:
                reason = await self._call_method(
                    lambda: self._tsm.get_error_reason.remote(task_id),
                    task_description=f"get_error_reason({task_id})",
                )
            except Exception:
                if job is None:
                    raise
                logger.warning("Failed to read live task error reason", task_id=task_id)
                reason = None
            if reason is not None:
                return reason
        error = await self.get_task_error(task_id)
        return extract_task_error_reason(error) or (job.error_reason if job is not None else None)

    async def cancel_task(self, task_id: str) -> bool:
        import ray

        obj_ref = await self._call_method(
            lambda: self._tsm.get_object_ref.remote(task_id),
            task_description=f"get_object_ref({task_id})",
        )
        if obj_ref is None:
            return False
        # Fetching the ref made this process borrow it, and a task already
        # settled returns below without reading it.
        read_ref_when_settled(obj_ref)

        # Atomically claim the cancellation first: if ray.cancel() ran before
        # this and the RPC then failed, a killed worker could never report
        # back and the task would be stuck active forever (a zombie).
        # TaskStateManager keeps CANCELLED sticky, so a worker that starts in
        # this small window cannot report active/success after the cancel claim.
        cancelled = await self._call_method(
            lambda: self._tsm.set_cancelled_if_active.remote(task_id),
            task_description=f"set_cancelled_if_active({task_id})",
        )
        if not cancelled:
            state = await self._call_method(
                lambda: self._tsm.get_state.remote(task_id),
                task_description=f"get_state({task_id}) after cancellation claim",
            )
            if state is None:
                job = await self._durable_job(task_id)
                state = reconcile_task_state(None, job.status.value if job is not None else None)
            if state != "CANCELLED":
                return False

        ray.cancel(obj_ref["ref"], recursive=True)
        return True


def from_ray_namespace(
    namespace: str = "openrag",
    timeout: float = DEFAULT_TIMEOUT,
    *,
    vector_store: Any,
    document_repo: Any,
    workspace_repo: Any,
    collection: str,
    job_repo: Any = None,
    file_fence_repo: Any = None,
    originals_cleaner: OriginalsCleaner | None = None,
    upload_store: ObjectStore | None = None,
    partition_repo: PartitionRepository | None = None,
) -> WorkerDispatcher:
    import ray
    from services.workers.indexer_pool import build_indexer_pool

    return WorkerDispatcher(
        pool=build_indexer_pool(namespace=namespace),
        task_state_manager=ray.get_actor("TaskStateManager", namespace=namespace),
        completion_tracker=ray.get_actor("TaskCompletionTracker", namespace=namespace),
        vector_store=vector_store,
        document_repo=document_repo,
        workspace_repo=workspace_repo,
        collection=collection,
        job_repo=job_repo,
        file_fence_repo=file_fence_repo,
        originals_cleaner=originals_cleaner,
        upload_store=upload_store,
        partition_repo=partition_repo,
        timeout=timeout,
    )


def _is_legacy_require_existing_partition_rejection(exc: BaseException) -> bool:
    for current in _exception_chain(exc):
        message = f"{type(current).__name__}: {current}"
        if _REQUIRE_EXISTING_PARTITION_KWARG in message and "unexpected keyword" in message:
            return True
    return False


def _exception_chain(exc: BaseException):
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


def _queue_admitted(accepted: bool) -> dict[str, Any]:
    """Wrap a boolean queue registration in the v2 result shape."""
    return {"accepted": accepted, "reason": None, "existing_task_id": None}


def _remote_actor_method(actor: Any, name: str) -> Any | None:
    method_names = getattr(actor, "_ray_actor_method_names", None)
    if isinstance(method_names, (frozenset, list, set, tuple)) and name not in method_names:
        return None
    method = getattr(actor, name, None)
    return getattr(method, "remote", None)


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


__all__ = ["WorkerDispatcher", "from_ray_namespace"]
