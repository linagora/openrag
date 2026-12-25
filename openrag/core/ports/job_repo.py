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
#: finishes it. ``deleted``: a completion of a job whose file a delete holds or
#: removed after its commit; the job ended ``CANCELLED`` with ``deleted``,
#: and no success callback is due.
QueueSettleOutcome = Literal["settled", "stale", "committed", "deleted"]


#: What ``cancel_job`` did. ``cancelled``: the job was queued and is now
#: ``CANCELLED``. ``requested``: it is running, and stops at its next stage
#: boundary. ``committed``: its catalog commit already happened,
#: so the cancel is a no-op and the job completes. ``already_terminal``,
#: ``unknown``: nothing to cancel.
QueueCancelOutcome = Literal["cancelled", "requested", "committed", "already_terminal", "unknown"]


@dataclass(frozen=True)
class UnservedFailResult:
    """What one pass of failing the jobs a Ray backend will never run did.

    ``examined`` and ``last_id`` let the caller page through the candidates
    (``after=last_id``) without meeting the same skipped job again; a pass that
    examined fewer than its limit reached the end. ``lock_acquired`` is false
    when the sweeper's lock was busy: nothing was examined, so a zero is not an
    answer.
    """

    lock_acquired: bool = False
    failed: tuple[str, ...] = field(default_factory=tuple)
    examined: int = 0
    last_id: str | None = None


@dataclass(frozen=True)
class QueueLaneStats:
    """What one lane's queue looks like right now, for the metrics.

    ``queued`` counts every ``QUEUED`` job of the lane, including one waiting
    out a retry delay. ``oldest_waiting_seconds`` is the age, since its
    ``available_at``, of the oldest job a worker could claim now; ``None`` when
    none can be: a job in its backoff, one with a cancel requested, one whose
    partition was deleted, and a replace behind another job's fence are not
    waiting for a worker, so a dependency outage does not read as a lane that
    has stopped draining.

    The clock is ``available_at``, not the moment the job became claimable: a
    replace has its enqueue time there, so once the fence it waited behind is
    released it counts its whole fenced wait, until a worker claims it. The
    stored state has no release time to start from.
    """

    queued: int
    oldest_waiting_seconds: float | None


@dataclass(frozen=True)
class QueueLaneHealth:
    """What is going wrong in one lane right now, for the metrics.

    ``expired_leases``: running jobs whose lease ended and that no sweeper
    round has taken back yet. ``heartbeat_lag_seconds``: the longest time since
    a running job's last heartbeat. ``waiting_on_dependency``: queued jobs whose
    last run found a service they need down, the age being the longest time
    between a job's first such failure and its last. ``committed_unfinished``: jobs whose file is in the catalog
    but that haven't ended, the oldest counted from ``files.indexed_at``, set
    when the job began writing the file: such a job is retried with no limit,
    never failed, so nothing else would tell. Every age is ``0`` when nothing
    is counted.
    """

    expired_leases: int = 0
    heartbeat_lag_seconds: float = 0.0
    waiting_on_dependency: int = 0
    oldest_dependency_wait_seconds: float = 0.0
    committed_unfinished: int = 0
    oldest_committed_unfinished_seconds: float = 0.0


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
    """A settled job's callback, for whoever settled it to send once.

    A queue job's, or a Ray task's that no worker reported failed: a restart,
    a switch to the queue, or the task-state actor
    (``claim_ray_failure_callbacks``).
    """

    job_id: str
    callback_url: str
    partition: str
    file_id: str
    status: Literal["success", "error"]
    metadata: dict[str, Any]
    callback_token: str | None
    failure: Failure | None


@dataclass(frozen=True)
class RayCallbackClaim:
    """What one ``claim_ray_failure_callbacks`` call took.

    ``claimed`` counts every row the claim took, those it gave up on without
    a send included: a caller that reads a short batch as "nothing left" must
    count those, or a batch of skipped rows would stop it early.
    """

    claimed: int
    callbacks: list[QueueCallback]


class JobRepository(ABC):
    """Durable records for indexing tasks."""

    def queue_admission(self, job_id: str) -> AbstractAsyncContextManager[Any]:
        """Hold one session across the claim, enqueue, and any cleanup."""
        raise NotImplementedError

    @abstractmethod
    async def enqueue(
        self,
        job: IndexationJob,
        *,
        default_quota: int,
        max_unfinished_per_user: int | None = None,
        replace: bool = False,
        callback_token: str | None = None,
        _connection: Any | None = None,
    ) -> IndexationJob:
        """Create a job and reserve its quota and fence atomically.

        Count a replacement after removing the queued jobs it supersedes.
        If admission would exceed either unfinished job cap, the adapter
        rejects the whole operation with HTTP 429 (``INDEXING_QUEUE_LIMIT_REACHED``).
        ``extra.limit`` identifies the cap as ``partition`` or ``user``.
        """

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
        degraded_stages: Sequence[str] | None = None,
    ) -> QueueSettleOutcome:
        """End a live attempt ``COMPLETED`` (T4) or ``CANCELLED`` (T10's end).

        ``degraded_stages``: the enrichment stages that degraded, recorded on a
        completed job as the Ray path records them. A list, even an empty one,
        replaces what the job holds; ``None`` (omitted) keeps it, so the stages
        a catalog commit recorded on the job survive a completion that doesn't
        restate them.

        Guarded by the fencing token ``(job_id, attempt, owner)`` and
        ``SERIALIZING``; the same transaction releases the file's fence, the
        quota slot when the commit did not consume it, and the content claim.
        A cancel of a committed job returns ``committed`` and changes nothing
        (I6, I8), unless a delete holds the file's fence: the delete removes
        what the job wrote, so the job ends ``CANCELLED`` with ``deleted``.
        A completion ends that way too, returning ``deleted``, when a
        delete holds the fence, or when a stop was requested and no catalog
        row names the job any more: a commit is refused once a cancel is
        requested, so a request on a completing job came after its commit, and
        with the row the commit wrote gone, a delete removed the file. A stop
        request alone doesn't: while the catalog row still names the job, the
        completion settles ``settled``.

        A ``CANCELLED`` settle that ends the job also records its staged
        upload for cleanup in the same transaction, as a cancel of a queued
        job does, so an answer lost after the commit can't leave it behind.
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
    async def give_back_job(self, *, job_id: str, attempt: int, owner: str) -> DocumentStatus | None:
        """Return a live attempt to the queue on shutdown, uncharged, and say what it did.

        ``QUEUED``: requeued. ``CANCELLED``: ended instead, under this
        attempt's token, since nothing else would settle it: a cancel asked
        before the commit, or a committed file a delete holds. The caller then
        settles the job's upload. ``None``: the attempt is stale, and nothing
        changed. Told by the transaction that did it: a later read of the
        job's row can fail after the commit.
        """

    def vector_write_guard(
        self, *, partition: str, file_id: str, job_id: str, attempt: int, owner: str
    ) -> AbstractAsyncContextManager[None]:
        """Hold an attempt's vector write reservation independently of its lease."""
        raise NotImplementedError

    @abstractmethod
    async def cancel_job(self, job_id: str) -> QueueCancelOutcome:
        """Cancel one queue job, queued or held by a worker.

        A queued job ends ``CANCELLED`` at once, releasing its fence, slot and
        content claim, its upload handed to the staged-upload cleanup. A running
        one gets ``cancel_requested``. Either way, a job whose commit already
        happened is left to complete.
        """

    async def has_running_file_job(self, partition: str, file_id: str) -> bool:
        """Whether a queue attempt can still have vector writes in flight."""
        raise NotImplementedError

    async def count_unfinished_partition_jobs(self, partition: str) -> int:
        """How many queue jobs of *partition* are queued or running: Ray's active tasks, for the queue."""
        raise NotImplementedError

    @abstractmethod
    async def cancel_file_jobs(
        self,
        partition: str,
        file_id: str,
        *,
        reason: str = "deleted",
        delete_holder_id: str | None = None,
    ) -> int | None:
        """Cancel every unfinished queue job of a file, for its delete.

        Queued ones end ``CANCELLED`` with ``error_code = reason``, running ones
        get ``cancel_requested``, all in one transaction; with
        ``delete_holder_id`` the delete takes the file's fence over in that
        transaction too, so no job of the file can commit after it.
        Returns None if the partition was absent.
        Returns how many jobs this call cancelled or asked to stop: ``0``, with
        nothing changed, when the partition doesn't exist, as
        ``cancel_partition_jobs``. With ``delete_holder_id``, raises
        ``ConflictError`` (409), with nothing changed, when another delete or a
        metadata update holds the fence while its lease runs: a delete takes
        over indexing only, and a retry by the same delete holder takes its own
        fence again. Without it, the fence isn't checked.

        For a delete only, whose catalog row goes next, under the fence it took
        over: a committed job's requeued attempt ends ``CANCELLED`` here too,
        and the removal of its chunks waits until no catalog row names the job.
        The catalog's own deletes cancel in their transaction instead
        (``remove_file_from_partition``, ``delete_partition``).
        """

    @abstractmethod
    async def cancel_partition_jobs(self, partition: str, *, reason: str = "deleted") -> int:
        """``cancel_file_jobs`` for every file of a partition being deleted.

        One transaction with the partition's row locked, in a fixed number of
        statements whatever its size: the job rows are locked by those
        statements, and no advisory lock is taken per job or per upload key,
        so a large partition fits in Postgres's shared lock table. ``0``, with
        nothing changed, when the partition doesn't exist: an orphan job of a
        partition already gone is left to the sweeper.

        For a delete only, as ``cancel_file_jobs``. A partition delete does the
        same in its own transaction (``PgPartitionRepository.delete_partition``),
        so a deleted partition leaves no queued job behind (#1604).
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
    async def fail_abandoned_ray_jobs(self, *, error: str, before: datetime, limit: int = 100) -> int:
        """Fail the Ray tasks a switch to the queue left unfinished; returns how many.

        With ``INDEXING_BACKEND=queue`` no Ray tracker runs, so a Ray row
        (``lane IS NULL``) still unfinished and untouched since ``before`` has
        no one left to settle it (IDX_03, "Switching a deployment between
        backends"). Each ends ``FAILED`` and gives back its fence, quota slot and
        content claim (``task:<id>``).
        One whose worker still renews its file's fence is running, however old
        its row, and is left alone until that lease lapses.
        A task that died between its catalog commit and its report ends ``FAILED``
        too, with its file indexed: nothing records which Ray task wrote a file,
        and ``fail_orphaned_jobs`` ends it the same way on the Ray backend.
        One with a kept callback then owes it (``claim_ray_failure_callbacks``).
        """

    @abstractmethod
    async def record_ray_callback(
        self,
        job_id: str,
        *,
        callback_url: str,
        callback_token: str | None,
        metadata: dict[str, Any],
    ) -> bool:
        """Keep an unfinished Ray task's callback on its row; ``False`` when none was kept.

        On Ray the callback otherwise lives only in the task's arguments, which
        a restart loses with its worker: kept here, the task's failure can still
        reach its client (#1535). ``callback_token`` is encrypted with
        ``INDEXING_SECRETS_KEY``, as a queued upload's is; ``None`` keeps the URL
        alone. ``metadata`` is what the callback echoes. Nothing is written to a
        queue job, to a settled task, or to a row that doesn't exist. The write
        that settles the task with its worker's report drops all of it
        (``upsert_job``); a failure no worker reported marks it due instead
        (``claim_ray_failure_callbacks``).
        """

    @abstractmethod
    async def claim_ray_failure_callbacks(self, *, limit: int = 32) -> RayCallbackClaim:
        """Take up to ``limit`` rows owing a Ray task's failure callback, or keeping a stale one.

        Owed are those of tasks failed with no worker to tell the client:
        ``fail_orphaned_jobs``, ``fail_abandoned_ray_jobs`` and an
        ``upsert_job`` told so ended them with the callback ``record_ray_callback``
        kept. A task its own worker failed sends its callback itself and is
        never returned. The claim drops the URL and the token from the row in
        the same statement, so each callback is returned once, to one caller,
        whether or not its send then succeeds: at most once, as a queue job's.
        A token that can no longer be decrypted (its key is gone, or none is
        set in this process) comes back as ``None``.

        Some claimed rows are dropped without a send, and counted only in
        ``claimed``: one settled longer ago than the implementation's bound
        (a callback that late would only mislead; this is also how a URL and
        a token a settle left behind, such as an earlier release's, go), and
        one whose file a newer upload took over (its own task tells the client).
        """

    @abstractmethod
    async def drop_ray_callback(self, job_id: str) -> bool:
        """Drop a Ray task's kept callback, and any failure's claim on it, before its worker sends its own.

        Otherwise a restart between that send and the settle's write would
        fail the task and send a second callback. Best effort for the caller:
        a failure here costs at most that duplicate. ``False`` when the row
        kept nothing.
        """

    @abstractmethod
    async def drop_ray_callbacks_for(self, partition: str, file_id: str | None = None) -> int:
        """Drop the kept callbacks, owed or not, of a deleted file's Ray tasks (``file_id=None``: a partition's).

        A delete of the file (``DELETE`` of the file) or of its partition sends
        no callback, best effort. It runs this before and after cancelling the
        tasks, under the fence or the partition lock that refuses new ones:
        whatever a task's settle then records
        (``upsert_job(owes_failure_callback=True)``) finds no URL to owe,
        whichever way the delete reached the task. Callbacks already owed and
        not yet claimed go too. Queue jobs are left alone: their cancel already
        sends nothing. Returns how many rows kept one.
        """

    @abstractmethod
    async def count_unserved_queue_jobs(self) -> int:
        """Queue jobs waiting in a lane, which a Ray backend never claims.

        ``QUEUED`` ones, and running ones whose lease expired: their worker is
        gone, and the sweeper is about to queue them again.
        """

    @abstractmethod
    async def fail_unserved_queue_jobs(
        self, *, error: str, limit: int = 100, after: str | None = None
    ) -> UnservedFailResult:
        """Fail the ``QUEUED`` queue jobs, for a deployment that went back to Ray.

        Ends each ``FAILED`` with ``dependency_unavailable`` (a retryable code),
        releases its fence, slot and content claim, and records its upload for
        cleanup. Returns the ids failed, whose callbacks the caller sends.
        Looks at ``limit`` candidates after id ``after``. A job whose locks are
        busy, and one that already committed its file (I8: it never ends
        ``FAILED``), is left queued. Such a job keeps its file's fence, so the
        file refuses a replace, a metadata update and a copy into it until a
        queue worker finishes the job or the file is deleted, which cancels it.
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
    async def upsert_job(self, job: IndexationJob, *, owes_failure_callback: bool = False) -> IndexationJob:
        """Create the record, or advance it. Terminal states never regress.

        The write that settles a Ray task drops the callback ``record_ray_callback``
        kept: the task's worker sends its own. So does a late ``COMPLETED`` or
        ``CANCELLED`` report on a task already failed for want of a worker: the
        error callback it owed, if not sent yet, is not.

        ``owes_failure_callback`` is for a ``FAILED`` no worker reported (the
        task-state actor decided it, and nothing sent a callback): the settle
        then marks the kept callback due instead, with the ``error_code`` of
        ``fail_orphaned_jobs``. Only for those: a worker that sends its own
        may not have dropped the kept one first (an earlier release), and
        would then be notified twice.
        """

    @abstractmethod
    async def get_job(self, job_id: str, *, _connection: Any = None) -> IndexationJob | None: ...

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
    def upload_release(self, *, job_id: str, object_key: str | None) -> AbstractAsyncContextManager[bool]:
        """Whether a queue job that ended may delete its staged upload now, held until the context exits.

        ``False`` while another unfinished queue job uses the same key (a
        replacement admitted with it): that job reads it, and the last one
        using it deletes it. Holds the key's lock, which an enqueue of the key
        takes too, so no job can adopt the key between the check and the
        deletion done inside the context. The worker deadline limits the
        caller's wait. A filesystem delete still draining after cancellation
        keeps the lock and connection until it exits. ``True`` with no key.
        """

    @abstractmethod
    def task_list_snapshot(self) -> AbstractAsyncContextManager[JobListSnapshot]:
        """Open one repeatable-read snapshot for task-list metadata and page reads."""

    @abstractmethod
    async def count_jobs(self, *, exclude_ids: Sequence[str] = ()) -> dict[str, int]:
        """Return durable task counts grouped by status, without the ``exclude_ids`` rows."""

    @abstractmethod
    async def check_queue_readable(self) -> None:
        """Raise unless the queue's table can be read: readiness with the queue backend."""

    @abstractmethod
    async def queue_lane_stats(self) -> dict[str, QueueLaneStats]:
        """The queue's depth and oldest wait for each lane that has a ``QUEUED`` job.

        A lane with none is absent: the caller fills in the zeros.
        """

    @abstractmethod
    async def queue_lane_health(self) -> dict[str, QueueLaneHealth]:
        """The leases, outage waits and unfinished commits of each lane that has any.

        A lane with none is absent: the caller fills in the zeros.
        """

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
        """Fail unfinished Ray jobs no live actor task owns, e.g. after a restart.

        Each ends ``FAILED``: with ``interrupted`` when the restart found it
        still ``QUEUED`` (no worker had started it, as far as the row knows),
        else with ``unexpected``, as a dead worker's failure does: the file may
        be what killed the worker. One with a kept callback then owes it
        (``claim_ray_failure_callbacks``).
        """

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
