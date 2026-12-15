"""Job repository interface."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal, Protocol

from core.models.catalog import DocumentStatus, IndexationJob
from core.models.stage_progress import (
    DurableStageProgress,
    StageProgressEvent,
    StageProgressEventCursor,
    StageProgressEventPage,
    StageProgressSummary,
    StageProgressWriteResult,
)
from core.utils.failure_kind import Failure


class JobListSnapshot(Protocol):
    """Consistent durable reads used to build one paginated task-list response."""

    async def get_job_list_metadata_with_actor_rows(
        self,
        *,
        statuses: list[str] | None = None,
        user_id: int | None = None,
        actor_task_ids: list[str],
    ) -> tuple[int, dict[str, int], dict[str, tuple[str, str | None]]]: ...

    async def list_task_page_by_stage_order(
        self,
        *,
        statuses: list[str] | None = None,
        user_id: int | None = None,
        actor_overlays: list[tuple[str, str | None, datetime | None]],
        offset: int = 0,
        limit: int = 50,
    ) -> list[tuple[str, IndexationJob | None]]: ...


#: What ``fail_job`` did with a failed attempt (IDX_03B_SPEC sections 3 and 6).
#: ``requeued``: T6, the job waits in the queue. ``failed``: T5. ``poisoned``:
#: T5 because charged failures reached ``max_attempts``. ``budget_exhausted``:
#: T5 because a dependency stayed down past the retry budget. ``cancelled``:
#: a cancel was requested before the failure, so the job ends ``CANCELLED``.
#: ``stale``: the fencing token no longer matches, nothing changed.
QueueFailOutcome = Literal["requeued", "failed", "poisoned", "budget_exhausted", "cancelled", "stale"]

#: What ``settle_job`` did. ``settled``: the job ended as asked. ``stale``: the
#: fencing token no longer matches, nothing changed: the worker drops its
#: result. ``committed``: a cancel of a job whose catalog commit happened,
#: which only ends ``COMPLETED`` (I8): the worker still owns the job and
#: finishes it.
QueueSettleOutcome = Literal["settled", "stale", "committed"]


@dataclass(frozen=True)
class QueueSweepResult:
    """What one sweeper round did (IDX_03B_SPEC T8 and section 5).

    ``reclaimed``: expired solo runs charged and requeued with their backoff.
    ``sent_solo``: expired shared runs requeued uncharged, with ``run_alone``.
    ``committed``: expired runs of committed jobs, requeued uncharged (I8).
    ``poisoned``: ids of the jobs the round failed as poison, whose callback
    the sweeper sends after the round's transaction, outside its lock.
    """

    lock_acquired: bool = False
    reclaimed: int = 0
    sent_solo: int = 0
    poisoned: tuple[str, ...] = field(default_factory=tuple)
    cancelled: int = 0
    committed: int = 0
    released_slots: int = 0
    released_fences: int = 0
    released_claims: int = 0
    tokens_cleared: int = 0
    purged: int = 0


@dataclass(frozen=True)
class QueueCallback:
    """A settled queue job's callback, for whoever settled it to send once."""

    job_id: str
    callback_url: str
    partition: str
    file_id: str
    status: Literal["success", "error"]
    metadata: dict[str, Any]
    callback_token: str | None
    failure: Failure | None


class JobRepository(ABC):
    """Durable records for indexing tasks."""

    @abstractmethod
    async def enqueue(
        self,
        job: IndexationJob,
        *,
        default_quota: int,
        max_unfinished_per_user: int | None = None,
        replace: bool = False,
        callback_token: str | None = None,
    ) -> IndexationJob:
        """Create a job and reserve its quota and fence atomically."""

    @abstractmethod
    async def claim_jobs(
        self, *, lanes: Sequence[str], limit: int, owner: str, lease_seconds: int
    ) -> list[IndexationJob]:
        """Atomically claim due jobs from any supported lane."""

    @abstractmethod
    async def heartbeat_jobs(
        self, *, claims: Sequence[tuple[str, int]], owner: str, lease_seconds: int
    ) -> dict[str, bool]:
        """Renew matching live ``(job_id, attempt)`` claims and return cancellation flags.

        The result contains only claims that were renewed. ``False`` means the
        claim was renewed without a cancellation request; ``True`` means it
        was renewed with cancellation requested. A missing job ID means the
        claim was not renewed.
        """

    @abstractmethod
    async def settle_job(
        self,
        *,
        job_id: str,
        attempt: int,
        owner: str,
        status: Literal[DocumentStatus.COMPLETED, DocumentStatus.CANCELLED],
        degraded_stages: Sequence[str] = (),
    ) -> QueueSettleOutcome:
        """End a live attempt ``COMPLETED`` (T4) or ``CANCELLED`` (T10's end).

        ``degraded_stages``: the enrichment stages that degraded, recorded on a
        completed job as the Ray path records them.

        Guarded by the fencing token ``(job_id, attempt, owner)`` and
        ``SERIALIZING``; the same transaction releases the file's fence, the
        quota slot when the commit did not consume it, and the content claim.
        A cancel of a committed job returns ``committed`` and changes nothing
        (I6, I8), unless a delete holds the file's fence: the delete removes
        what the job wrote, so the job ends ``CANCELLED`` with ``deleted``
        (D20).
        """

    @abstractmethod
    async def fail_job(
        self,
        *,
        job_id: str,
        attempt: int,
        owner: str,
        error: str,
        error_reason: str,
        failure: Failure,
    ) -> QueueFailOutcome:
        """Apply IDX_03B_SPEC section 6's rule for ``failure.kind`` (T5, T6).

        ``error`` is the full text (a traceback) and ``error_reason`` the short
        ``"ExceptionType: message"`` admins read; ``failure`` is
        ``classify_failure``'s result. A requeued job keeps its holds; a failed
        one releases them in the same transaction, and keeps its callback token
        for the caller to send (``get_queue_callback``) and then clear. A
        committed job is never failed (I8): any failure after its commit is
        requeued, uncharged, with the dependency delay and no budget, unless
        a delete holds the file's fence: then it ends ``CANCELLED`` with
        ``deleted`` (``cancelled``, D20).
        """

    @abstractmethod
    async def give_back_job(self, *, job_id: str, attempt: int, owner: str) -> bool:
        """Return a live attempt to the queue on shutdown, uncharged (T7).

        A job with a cancel requested ends ``CANCELLED`` instead, since nothing
        else would settle it; so does a committed job whose file a delete holds
        (D20). ``False``: the attempt is stale.
        """

    @abstractmethod
    async def sweep_queue(self, *, batch_size: int = 100, retention_days: int = 30) -> QueueSweepResult:
        """Run one sweeper round under the cluster-wide advisory lock.

        Reclaims expired leases (T8), repairs what a dead process left on
        terminal jobs (fence, slot, content claim: I5), clears callback tokens
        left on rows settled over an hour ago, and purges settled queue rows
        past retention. Skips, with ``lock_acquired=False``, when another
        process holds the lock.
        """

    @abstractmethod
    async def pending_vector_removals(self, *, limit: int = 100) -> list[tuple[str, str, str]]:
        """``(job_id, partition, file_id)`` of ended jobs whose chunks are still to remove (section 4)."""

    @abstractmethod
    async def complete_vector_removal(self, job_id: str) -> bool:
        """Clear the record once every chunk of the job is removed."""

    @abstractmethod
    async def get_queue_callback(self, job_id: str) -> QueueCallback | None:
        """The callback a settled queue job still owes, or ``None``.

        ``None`` for a job with no callback URL, one not ``COMPLETED`` or
        ``FAILED``, or one whose token was already cleared by its sender.
        """

    @abstractmethod
    async def clear_queue_callback_token(self, job_id: str) -> bool:
        """Drop a settled job's encrypted callback token after its send."""

    @abstractmethod
    async def upsert_job(self, job: IndexationJob) -> IndexationJob:
        """Create the record, or advance it. Terminal states never regress."""

    @abstractmethod
    async def get_job(self, job_id: str) -> IndexationJob | None: ...

    @abstractmethod
    async def count_unsettled_jobs(self, *, created_before: datetime) -> int:
        """How many jobs created before ``created_before`` are neither completed, failed nor cancelled."""

    @abstractmethod
    async def get_jobs(self, job_ids: list[str]) -> list[IndexationJob]:
        """Return durable rows for the supplied task IDs."""

    @abstractmethod
    async def list_jobs(
        self,
        *,
        statuses: list[str] | None = None,
        user_id: int | None = None,
        offset: int = 0,
        limit: int | None = 50,
    ) -> list[IndexationJob]: ...

    @abstractmethod
    async def list_jobs_by_stage_order(
        self,
        *,
        statuses: list[str] | None = None,
        user_id: int | None = None,
        exclude_task_ids: list[str] | None = None,
        offset: int = 0,
        limit: int = 50,
    ) -> list[IndexationJob]:
        """Return one globally stage-ordered task page without loading history."""

    @abstractmethod
    async def list_task_page_by_stage_order(
        self,
        *,
        statuses: list[str] | None = None,
        user_id: int | None = None,
        actor_overlays: list[tuple[str, str | None, datetime | None]],
        offset: int = 0,
        limit: int = 50,
    ) -> list[tuple[str, IndexationJob | None]]:
        """Return a globally ordered page, merging actor-only/newer states in SQL."""

    @abstractmethod
    async def get_job_list_metadata(
        self,
        *,
        statuses: list[str] | None = None,
        user_id: int | None = None,
    ) -> tuple[int, dict[str, int]]:
        """Return the matching durable count and per-partition counts."""

    @abstractmethod
    async def get_job_list_metadata_with_actor_rows(
        self,
        *,
        statuses: list[str] | None = None,
        user_id: int | None = None,
        actor_task_ids: list[str],
    ) -> tuple[int, dict[str, int], dict[str, tuple[str, str | None]]]:
        """Read list counts and matching actor task states in one snapshot."""

    @abstractmethod
    def task_list_snapshot(self) -> AbstractAsyncContextManager[JobListSnapshot]:
        """Open one repeatable-read snapshot for task-list metadata and page reads."""

    @abstractmethod
    async def count_jobs(self) -> dict[str, int]:
        """Return durable task counts grouped by status."""

    @abstractmethod
    async def get_job_states(
        self,
        *,
        statuses: list[str] | None = None,
        job_ids: list[str] | None = None,
    ) -> dict[str, str]:
        """Return ``{task_id: status}`` for rows matching every given filter.

        At least one filter is required: an unfiltered read would scan the
        whole retention window, which is what this narrow read exists to avoid.
        """

    @abstractmethod
    async def write_stage_progress(
        self,
        *,
        events: Sequence[StageProgressEvent],
        summaries: Sequence[StageProgressSummary],
    ) -> StageProgressWriteResult:
        """Persist bounded, idempotent stage observations and their summary."""

    @abstractmethod
    async def get_stage_progress_summaries(self, task_ids: list[str]) -> dict[str, DurableStageProgress]:
        """Bulk-read compact stage summaries without loading event histories."""

    @abstractmethod
    async def mark_stage_progress_interrupted(self, task_id: str) -> bool:
        """Record confirmed settlement and mark an open stage now or when its snapshot arrives."""

    @abstractmethod
    async def get_latest_stage_ids(self, task_ids: list[str]) -> dict[str, str]:
        """Return the stage ID from the newest persisted event for each task."""

    @abstractmethod
    async def get_stage_progress_events(
        self,
        task_id: str,
        *,
        before: StageProgressEventCursor | None = None,
        limit: int = 100,
    ) -> StageProgressEventPage:
        """Read a bounded page of one task's history in execution order."""

    @abstractmethod
    async def fail_orphaned_jobs(self, *, active_ids: list[str], error: str, before: datetime) -> int:
        """Fail unfinished Ray jobs no live actor task owns, e.g. after a restart."""

    @abstractmethod
    async def claim_superseded_uploads(self, *, limit: int, source_prefix: str) -> list[tuple[str, str, datetime]]:
        """Lease staged uploads that are due for cleanup and that nothing still uses.

        ``source_prefix`` is what a row's ``source`` puts before a key: the
        resolved upload directory with a trailing ``/`` on the filesystem,
        nothing on S3. A catalog row whose ``source`` is an ``originals/`` or
        ``uploads/`` key under it still references that key's object.
        """

    @abstractmethod
    async def complete_superseded_upload(self, *, job_id: str, lease: datetime) -> None:
        """Acknowledge deletion only while the matching cleanup lease is current."""

    @abstractmethod
    async def purge_terminal_jobs(self, *, older_than: datetime) -> int:
        """Drop finished records past retention so the table stays bounded."""

    @abstractmethod
    async def list_deleted_partitions(self, *, after: str | None = None, limit: int = 1000) -> list[str]:
        """The partitions job rows still name that no longer exist, ordered by name.

        Job rows outlive their partition until retention drops them, so these
        are the deleted partitions whose chunks a delete may have left behind:
        the orphan sweep visits them as well as the live ones. A keyset page:
        ``after`` is the last name of the previous one.
        """
