from __future__ import annotations

import asyncio
import traceback
import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from core.config.indexing_backend import indexing_secrets_keys
from core.indexing.file_fences import delete_in_progress, indexing_in_progress
from core.models.catalog import (
    CONTENT_CLAIM_TOKEN_METADATA_KEY,
    INDEXING_CONTENT_CLAIM_TOKEN_PREFIX,
    TASK_CREATED_AT_METADATA_KEY,
    TASK_FINISHED_AT_METADATA_KEY,
    TERMINAL_TASK_STATES,
    DocumentStatus,
    FileFenceKind,
    IndexationJob,
    reconcile_task_state,
)
from core.observability.ray_metrics import record_document_terminal
from core.utils.consts import UPLOAD_METADATA_SERVER_KEYS, metadata_kept_on_replace
from core.utils.error_summary import extract_task_error_reason, failure_reason_from_exception
from core.utils.exceptions import (
    ConfigError,
    ConflictError,
    ServiceUnavailableError,
    mark_indexing_worker_may_be_running,
)
from core.utils.logging import get_logger
from ray.exceptions import TaskCancelledError
from services.storage.originals import OriginalsCleaner
from services.workers.failure_reporting import submit_task_failure
from services.workers.file_operations import FileOperations
from services.workers.ray_utils import (
    RemoteTimeoutError,
    call_ray_actor_with_timeout,
    retry_idempotent_ray_actor_method,
)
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
# Once per process: every upload with a token would otherwise repeat it.
_warned_callback_token_without_key = False


def _indexing_secrets_key_set() -> bool:
    """Whether ``INDEXING_SECRETS_KEY`` holds valid keys, to encrypt a kept callback token with."""
    try:
        indexing_secrets_keys()
    except ConfigError:
        return False
    return True


class WorkerDispatcher(FileOperations):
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
        self._job_repo = job_repo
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
            if callback_url:
                await self._record_callback(
                    task_id, callback_url=callback_url, callback_token=callback_token, metadata=metadata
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
        # A file's delete sends no callback for its tasks (#1535), best
        # effort. Before the cancel too: it can
        # itself fail a stale ref-less task, whose settle would owe the kept
        # callback, and a sweeper could claim it before a drop after the cancel.
        await self._drop_ray_callbacks(partition=partition, file_id=file_id)
        cancelled = await cancel_active_indexing_tasks(
            self._tsm,
            partition=partition,
            file_id=file_id,
            timeout=self._timeout,
        )
        if cancelled:
            logger.info("Cancelled active indexing tasks before deleting file", file_id=file_id, partition=partition)
        # Again for one a dispatch admitted before the fence kept since: the
        # fence refuses any later one.
        await self._drop_ray_callbacks(partition=partition, file_id=file_id)

        await self._delete_storage(file_id=file_id, partition=partition)

    async def _drop_ray_callbacks(self, *, partition: str, file_id: str) -> None:
        """Drop the file's kept callbacks. Best-effort like ``_record_job``: history must never fail a delete."""
        if self._job_repo is None:
            return
        # On a pool connection of its own: neither fence holds one across the
        # delete (the Postgres fence is a leased row, the other the actor's).
        try:
            dropped = await self._job_repo.drop_ray_callbacks_for(partition, file_id)
        except Exception as exc:
            logger.warning(
                "Failed to drop a deleted file's kept indexing callbacks",
                file_id=file_id,
                partition=partition,
                error_type=type(exc).__name__,
            )
            return
        logger.debug(
            "Dropped a deleted file's kept indexing callbacks", file_id=file_id, partition=partition, count=dropped
        )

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

    async def _record_callback(
        self, task_id: str, *, callback_url: str, callback_token: str | None, metadata: dict
    ) -> None:
        """Keep the task's callback on its row, for a failure no worker is left to report (#1535).

        Otherwise it lives only in the task's arguments, and a restart takes it
        with the worker. Best-effort like ``_record_job``: without it, the task
        indexes as before and only its restart's callback is lost.
        """
        if self._job_repo is None:
            return
        global _warned_callback_token_without_key
        if callback_token is not None and not _indexing_secrets_key_set():
            # The token is stored only encrypted: without a key, the URL alone.
            if not _warned_callback_token_without_key:
                _warned_callback_token_without_key = True
                logger.warning(
                    "INDEXING_SECRETS_KEY is not set or is invalid: the callback of an indexing task a restart "
                    "interrupts is sent without its bearer token. Set it on the API and wherever the "
                    "completion tracker runs."
                )
            callback_token = None
        try:
            await self._job_repo.record_ray_callback(
                task_id,
                callback_url=callback_url,
                callback_token=callback_token,
                # What the worker's callback echoes, without the server's keys it
                # would strip anyway: the on-disk path need not sit in the row.
                metadata={key: value for key, value in metadata.items() if key not in UPLOAD_METADATA_SERVER_KEYS},
            )
        except Exception as exc:
            # Neither the URL nor the token: either may carry a credential.
            logger.warning("Failed to record indexing callback", task_id=task_id, error_type=type(exc).__name__)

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
            # A PostgreSQL queue job left over after rollback has no Ray ref.
            if self._job_repo is None:
                return False
            try:
                job = await self._job_repo.get_job(task_id)
            except Exception as exc:
                raise ServiceUnavailableError(
                    "Cannot check the indexing queue. Please retry cancellation.",
                    code="INDEXING_QUEUE_UNAVAILABLE",
                ) from exc
            if job is None or job.lane is None:
                return False
            outcome = await self._job_repo.cancel_job(task_id)
            if outcome == "committed":
                raise ConflictError(
                    "Indexing has committed and cannot be cancelled.", code="INDEXING_ALREADY_COMMITTED"
                )
            if outcome == "cancelled":
                # No task-state actor saw this one end; a running one is
                # counted by the worker that stops it.
                record_document_terminal(DocumentStatus.CANCELLED.value)
            return outcome in {"cancelled", "requested"}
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
