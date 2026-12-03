"""Job repository interface."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from core.models.catalog import IndexationJob
from core.models.stage_progress import (
    DurableStageProgress,
    StageProgressEvent,
    StageProgressEventCursor,
    StageProgressEventPage,
    StageProgressSummary,
    StageProgressWriteResult,
)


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


@dataclass(frozen=True)
class QueueSweepResult:
    """Counts from one advisory-locked queue recovery pass."""

    lock_acquired: bool = False
    requeued: int = 0
    poisoned: int = 0
    cancelled: int = 0
    released_slots: int = 0
    purged: int = 0


@dataclass(frozen=True)
class QueueCallbackDelivery:
    """One terminal queue callback claimed for best-effort delivery."""

    job_id: str
    callback_url: str
    partition: str
    file_id: str
    metadata: dict[str, Any]
    callback_token: str | None
    attempts: int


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
        callback_url: str | None = None,
        callback_token: str | None = None,
        callback_metadata: Mapping[str, Any] | None = None,
    ) -> IndexationJob:
        """Create a job and reserve its quota and fence atomically."""

    @abstractmethod
    async def claim_jobs(
        self, *, lanes: Sequence[str], limit: int, owner: str, lease_seconds: int
    ) -> list[IndexationJob]:
        """Atomically claim due jobs, advancing each monotonic attempt ID."""

    @abstractmethod
    async def heartbeat_jobs(
        self, *, claims: Sequence[tuple[str, int]], owner: str, lease_seconds: int
    ) -> dict[str, bool]:
        """Renew matching live claims and return cancellation flags by job ID."""

    @abstractmethod
    async def settle_job(self, *, job_id: str, attempt: int, owner: str, status: str, error: str | None = None) -> bool:
        """Settle only the live claim matching its monotonic attempt and owner."""

    @abstractmethod
    async def sweep_queue_jobs(
        self, *, batch_size: int = 100, retention_seconds: int = 30 * 24 * 60 * 60
    ) -> QueueSweepResult:
        """Recover expired claims and clean terminal queue resources."""

    @abstractmethod
    @abstractmethod
    async def claim_terminal_queue_callbacks(
        self, *, owner: str, limit: int, lease_seconds: int = 60
    ) -> list[QueueCallbackDelivery]:
        """Claim due terminal callbacks without exposing callback data in job reads."""

    @abstractmethod
    async def settle_terminal_queue_callback(
        self, *, job_id: str, owner: str, delivered: bool, max_attempts: int = 10
    ) -> bool:
        """Record callback delivery or release the claim for a bounded retry."""

    @abstractmethod
    async def cancel_queue_job(self, job_id: str) -> str | None:
        """Cancel a queued job or request cancellation of its live attempt.

        Returns ``cancelled`` for an immediately settled queued job,
        ``requested`` for a live attempt, ``terminal`` for an already settled
        queue job, or ``None`` when the ID is not a queue job.
        """

    @abstractmethod
    async def cancel_file_queue_jobs(
        self, *, partition: str, file_id: str, delete_holder_id: str, ttl_seconds: float
    ) -> str:
        """Take over a file fence and cancel/request cancellation for its jobs.

        Returns ``acquired`` when the delete fence is held, ``busy`` when a
        different delete or metadata operation owns it, or ``missing`` when
        the partition no longer exists.
        """

    @abstractmethod
    async def cancel_partition_queue_jobs(self, connection: Any, partition: str) -> None:
        """Cancel queued queue jobs and flag running ones in a partition transaction."""

    @abstractmethod
    async def claim_external_cleanups(
        self, *, owner: str, limit: int, kinds: Sequence[str] | None = None, lease_seconds: int = 300
    ) -> list[dict[str, Any]]:
        """Lease exact external cleanup targets for replay by one process."""

    @abstractmethod
    async def complete_external_cleanup(self, *, cleanup_id: int, owner: str) -> bool:
        """Delete a cleanup handoff after its external effect succeeds."""

    @abstractmethod
    async def retry_external_cleanup(self, *, cleanup_id: int, owner: str) -> bool:
        """Make a failed cleanup handoff available for a later sweep."""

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
        worker_owners: Mapping[str, str] | None = None,
        worker_attempt_owners: Mapping[tuple[str, int], str] | None = None,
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
    async def purge_terminal_jobs(self, *, older_than: datetime) -> int:
        """Drop finished records past retention so the table stays bounded."""
