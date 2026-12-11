"""The queue's indexing worker: claim the jobs of its lanes, run them, settle them (IDX_03, "The worker").

One process is one worker, with one ``lease_owner`` made when it starts. Its
loop claims up to its free concurrency and runs each job through the shared
:class:`~services.workers.indexer_pool.IndexingRuntime`, reporting through
:class:`~services.workers.jobs_task_state.JobsTaskState`. A heartbeat renews
every lease it holds from a thread of its own, on a connection of its own, so
a stage that holds the event loop for minutes doesn't lose its lease.

- A job whose lease the heartbeat finds lost is stopped at once; its run
  removes its own attempt's chunks unless it committed.
- A job whose cancel is requested stops before its next pipeline stage and
  ends ``CANCELLED``.
- A heartbeat that fails for a full lease stops every job (self-fencing): the
  sweeper may already have handed them to another worker.
- On shutdown the worker stops claiming, gives its jobs the grace period to
  finish, then stops the rest and gives their leases back, uncharged.

A job ends with its writes, then the settle (which releases its fence, slot
and content claim under the attempt's token), then its callback, then its
upload's settlement: only once it is terminal, never on a retry.
"""

from __future__ import annotations

import asyncio
import os
import secrets
import socket
import threading
import time
import traceback
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any

from core.models.catalog import DocumentStatus, IndexationJob
from core.ports.job_repo import JobRepository
from core.ports.task_state import TaskRef
from core.utils.error_summary import failure_reason_from_exception
from core.utils.failure_kind import POISON, classify_failure
from core.utils.logging import get_logger
from services.workers.jobs_task_state import JobsTaskState
from services.workers.queue_sweeper import send_queue_callback
from services.workers.stages.store import remove_attempt_vectors, remove_earlier_attempt_vectors

logger = get_logger()

#: IDX_03B_SPEC section 7.
LEASE_SECONDS = 90
HEARTBEAT_SECONDS = 30.0
CLAIM_POLL_MIN_SECONDS = 0.5
CLAIM_POLL_MAX_SECONDS = 5.0
#: How long a stopped job's cleanup and give-back may take on shutdown.
GIVE_BACK_TIMEOUT_SECONDS = 10.0

_TERMINAL = frozenset({DocumentStatus.COMPLETED, DocumentStatus.FAILED, DocumentStatus.CANCELLED})

#: Opens a job repository on a connection of the caller's thread's event loop,
#: and returns it with the coroutine that closes it.
OpenRepository = Callable[[], Awaitable[tuple[JobRepository, Callable[[], Awaitable[None]]]]]


def new_lease_owner() -> str:
    """``<hostname>-<pid>-<8 random hex>``: unique per process start (IDX_03B_SPEC section 1)."""
    return f"{socket.gethostname()}-{os.getpid()}-{secrets.token_hex(4)}"


class Heartbeat:
    """Renews a worker's leases from its own thread, on its own connection.

    Every ``interval_seconds`` it renews the claims ``claims()`` lists, in one
    statement, and hands the sent claims and the answer to ``on_renewed``. A
    claim missing from the answer was not renewed; ``True`` means its cancel is
    requested. After ``self_fence_after_seconds`` without a successful renewal
    it calls ``on_self_fence``. Both callbacks run on the heartbeat's thread:
    the worker hands them over to its own loop.
    """

    def __init__(
        self,
        open_repository: OpenRepository,
        *,
        owner: str,
        claims: Callable[[], list[tuple[str, int]]],
        on_renewed: Callable[[list[tuple[str, int]], dict[str, bool]], None],
        on_self_fence: Callable[[], None],
        lease_seconds: int = LEASE_SECONDS,
        interval_seconds: float = HEARTBEAT_SECONDS,
        self_fence_after_seconds: float | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._open = open_repository
        self._owner = owner
        self._claims = claims
        self._on_renewed = on_renewed
        self._on_self_fence = on_self_fence
        self._lease_seconds = lease_seconds
        self._interval = interval_seconds
        self._self_fence_after = self_fence_after_seconds if self_fence_after_seconds is not None else lease_seconds
        self._monotonic = monotonic
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._open_error: BaseException | None = None
        self._thread: threading.Thread | None = None

    def start(self, timeout: float = 60.0) -> None:
        """Start the thread once its connection is open; raise if it can't open one."""
        self._thread = threading.Thread(target=self._run, name="queue-heartbeat", daemon=True)
        self._thread.start()
        if not self._ready.wait(timeout):
            self._stop.set()
            raise TimeoutError("The heartbeat could not open its database connection in time.")
        if self._open_error is not None:
            raise self._open_error

    def stop(self, timeout: float | None = None) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout if timeout is not None else self._interval + 5.0)

    def _run(self) -> None:
        asyncio.run(self._main())

    async def _main(self) -> None:
        try:
            repository, close = await self._open()
        except BaseException as exc:  # noqa: BLE001 - handed to start(), which raises it
            self._open_error = exc
            self._ready.set()
            return
        self._ready.set()
        try:
            last_ok = self._monotonic()
            # Blocking this thread's own loop is harmless: nothing else runs on it.
            while not self._stop.wait(self._interval):
                claims = self._claims()
                if not claims:
                    last_ok = self._monotonic()
                    continue
                try:
                    renewed = await repository.heartbeat_jobs(
                        claims=claims, owner=self._owner, lease_seconds=self._lease_seconds
                    )
                except Exception as exc:  # noqa: BLE001 - counted toward self-fencing
                    logger.warning("Queue heartbeat failed", error=str(exc), jobs=len(claims))
                    if self._monotonic() - last_ok >= self._self_fence_after:
                        logger.error("No heartbeat for a full lease; stopping every job of this worker")
                        self._on_self_fence()
                        last_ok = self._monotonic()
                    continue
                last_ok = self._monotonic()
                self._on_renewed(claims, renewed)
        finally:
            try:
                await close()
            except Exception as exc:  # noqa: BLE001 - shutting down
                logger.warning("Could not close the heartbeat's connection", error=str(exc))


@dataclass
class _Run:
    job: IndexationJob
    task: asyncio.Task[None] | None = None
    cancel_requested: bool = False
    #: Why the worker stopped the run: ``lost``, ``self_fenced`` or ``shutdown``.
    stopped_by: str | None = None


class QueueWorker:
    """Claims the jobs of ``lanes`` and runs up to ``concurrency`` of them at once."""

    def __init__(
        self,
        *,
        runtime: Any,
        job_repo: JobRepository,
        document_repo: Any,
        vector_store: Any,
        lanes: Sequence[str],
        concurrency: int,
        open_heartbeat_repository: OpenRepository,
        owner: str | None = None,
        lease_seconds: int = LEASE_SECONDS,
        heartbeat_seconds: float = HEARTBEAT_SECONDS,
        shutdown_grace_seconds: float = 25.0,
        poll_min_seconds: float = CLAIM_POLL_MIN_SECONDS,
        poll_max_seconds: float = CLAIM_POLL_MAX_SECONDS,
        callback_sender: Any = None,
    ) -> None:
        if not lanes:
            raise ValueError("A queue worker needs at least one lane.")
        if concurrency < 1:
            raise ValueError("A queue worker runs at least one job at a time.")
        self.owner = owner or new_lease_owner()
        self._runtime = runtime
        self._jobs = job_repo
        self._documents = document_repo
        self._vectors = vector_store
        self._lanes = list(lanes)
        self._concurrency = concurrency
        self._lease_seconds = lease_seconds
        self._grace = shutdown_grace_seconds
        self._poll_min = poll_min_seconds
        self._poll_max = poll_max_seconds
        self._callback_sender = callback_sender
        self._task_state = JobsTaskState(job_repo, lease_seconds=lease_seconds)
        self._worker = runtime.build_worker(self._task_state, max_active_tasks=concurrency)
        self._runs: dict[str, _Run] = {}
        # Read by the heartbeat's thread.
        self._claims: dict[str, int] = {}
        self._claims_lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._shutdown: asyncio.Event | None = None
        self._wake: asyncio.Event | None = None
        self._heartbeat = Heartbeat(
            open_heartbeat_repository,
            owner=self.owner,
            claims=self._claim_snapshot,
            on_renewed=lambda sent, renewed: self._call_soon(self._on_renewed, sent, renewed),
            on_self_fence=lambda: self._call_soon(self._on_self_fence),
            lease_seconds=lease_seconds,
            interval_seconds=heartbeat_seconds,
        )

    # --- Lifecycle -----------------------------------------------------------------

    def request_shutdown(self) -> None:
        """Stop claiming and drain; safe from a signal handler on the worker's loop."""
        if self._shutdown is not None:
            self._shutdown.set()

    async def run(self) -> None:
        """Claim and run jobs until :meth:`request_shutdown`, then drain."""
        self._loop = asyncio.get_running_loop()
        self._shutdown = asyncio.Event()
        self._wake = asyncio.Event()
        await asyncio.to_thread(self._heartbeat.start)
        log = logger.bind(owner=self.owner, lanes=self._lanes)
        log.info("Queue worker started", concurrency=self._concurrency)
        try:
            delay = self._poll_min
            while not self._shutdown.is_set():
                claimed = await self._claim()
                if claimed:
                    delay = self._poll_min
                    continue
                await self._wait(delay)
                delay = min(delay * 2, self._poll_max)
            await self._drain()
        finally:
            await asyncio.to_thread(self._heartbeat.stop)
            log.info("Queue worker stopped")

    async def _claim(self) -> list[IndexationJob]:
        free = self._concurrency - len(self._runs)
        if free <= 0:
            return []
        try:
            claimed = await self._jobs.claim_jobs(
                lanes=self._lanes, limit=free, owner=self.owner, lease_seconds=self._lease_seconds
            )
        except Exception as exc:  # noqa: BLE001 - the next poll retries
            logger.warning("Claiming queue jobs failed", error=str(exc))
            return []
        for job in claimed:
            self._start(job)
        return claimed

    async def _wait(self, delay: float) -> None:
        """Until ``delay`` passes, a run ends or a shutdown is asked."""
        assert self._wake is not None and self._shutdown is not None
        self._wake.clear()
        waiters = [asyncio.ensure_future(self._wake.wait()), asyncio.ensure_future(self._shutdown.wait())]
        try:
            await asyncio.wait(waiters, timeout=delay, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for waiter in waiters:
                waiter.cancel()

    async def _drain(self) -> None:
        """Give the running jobs the grace period, then stop the rest and give them back."""
        tasks = [run.task for run in self._runs.values() if run.task is not None]
        if not tasks:
            return
        logger.info("Queue worker draining", jobs=len(tasks), grace_seconds=self._grace)
        _, pending = await asyncio.wait(tasks, timeout=self._grace)
        for run in list(self._runs.values()):
            if run.task in pending:
                self._stop_run(run, "shutdown")
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    # --- Heartbeat results, on the worker's loop ------------------------------------

    def _call_soon(self, callback: Callable[..., Any], *args: Any) -> None:
        if self._loop is not None and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(callback, *args)

    def _claim_snapshot(self) -> list[tuple[str, int]]:
        with self._claims_lock:
            return list(self._claims.items())

    def _on_renewed(self, sent: list[tuple[str, int]], renewed: dict[str, bool]) -> None:
        for job_id, attempt in sent:
            run = self._runs.get(job_id)
            if run is None or run.job.attempt != attempt:
                continue
            if job_id not in renewed:
                asyncio.ensure_future(self._confirm_lost(run))
            elif renewed[job_id] and not run.cancel_requested:
                logger.bind(task_id=job_id).info("Cancel requested; the job stops before its next stage")
                run.cancel_requested = True

    async def _confirm_lost(self, run: _Run) -> None:
        """Stop a run whose lease wasn't renewed, unless its own settle is what ended the lease.

        The heartbeat can race the run's settle: a job this attempt just settled
        isn't renewed either, and stopping it would cut off its callback.
        """
        try:
            row = await self._jobs.get_job(run.job.id)
        except Exception:  # noqa: BLE001 - can't tell: the attempt is presumed lost
            row = None
        if row is not None and row.attempt == run.job.attempt and row.lease_owner == self.owner:
            if row.status != DocumentStatus.QUEUED:
                return  # still ours (a transient miss) or settled by this attempt
        logger.bind(task_id=run.job.id, attempt=run.job.attempt).warning("Lease lost; stopping the job")
        self._stop_run(run, "lost")

    def _on_self_fence(self) -> None:
        for run in list(self._runs.values()):
            self._stop_run(run, "self_fenced")

    def _stop_run(self, run: _Run, reason: str) -> None:
        if run.stopped_by is None and run.task is not None and not run.task.done():
            run.stopped_by = reason
            run.task.cancel()

    # --- One job --------------------------------------------------------------------

    def _start(self, job: IndexationJob) -> None:
        run = _Run(job=job)
        self._runs[job.id] = run
        with self._claims_lock:
            self._claims[job.id] = job.attempt
        run.task = asyncio.create_task(self._run_job(run), name=f"queue-job-{job.id}")
        run.task.add_done_callback(lambda _task, job_id=job.id: self._finished(job_id))

    def _finished(self, job_id: str) -> None:
        self._runs.pop(job_id, None)
        with self._claims_lock:
            self._claims.pop(job_id, None)
        if self._wake is not None:
            self._wake.set()

    async def _run_job(self, run: _Run) -> None:
        job = run.job
        payload = job.payload or {}
        metadata = dict(payload.get("metadata") or {})
        metadata.setdefault("file_id", job.file_id)
        path = str(metadata.get("source") or "")
        log = logger.bind(task_id=job.id, file_id=job.file_id, partition=job.partition, attempt=job.attempt)
        try:
            await self._run_attempt(run, payload, metadata, path, log)
        except asyncio.CancelledError:
            if run.stopped_by is None:
                raise
            asyncio.current_task().uncancel()
            await asyncio.shield(self._after_stop(run, log))
        except Exception as exc:  # noqa: BLE001 - the run was reported where it failed
            log.debug("Queue job run ended with an error", error=str(exc))
        finally:
            with self._claims_lock:
                self._claims.pop(job.id, None)
        await self._after_run(run, path, log)

    async def _run_attempt(
        self, run: _Run, payload: dict[str, Any], metadata: dict[str, Any], path: str, log: Any
    ) -> None:
        job = run.job
        task = TaskRef(
            task_id=job.id,
            partition=job.partition,
            file_id=job.file_id,
            user_id=job.user_id,
            attempt=job.attempt,
            lease_owner=self.owner,
        )
        workspace_ids = payload.get("workspace_ids") or None
        replace = bool(payload.get("replace"))
        indexation_config = payload.get("indexation_config")
        embedder_name = payload.get("embedder_name")

        async def attach_to_workspaces() -> None:
            await self._runtime.attach_to_workspaces(
                task_id=job.id,
                partition=job.partition,
                file_id=job.file_id,
                workspace_ids=workspace_ids,
                fence_holder_id=job.id,
            )

        attach = attach_to_workspaces if workspace_ids and not replace else None
        try:
            indexed_by_job = await self._documents.get_indexed_by_job(job.file_id, job.partition)
            if indexed_by_job == job.id:
                # R8: an earlier attempt committed and died before settling.
                log.info("The file was committed by an earlier attempt; finishing the job")
                if attach is not None:
                    await attach()
                await self._task_state.complete(task, list(job.degraded_stages or []))
                return
            if not await self._task_state.start(task):
                return
            if job.attempt > 1:
                await remove_earlier_attempt_vectors(
                    self._vectors,
                    partition=job.partition,
                    file_id=job.file_id,
                    job_id=job.id,
                    attempt=job.attempt,
                    indexed_by_job=indexed_by_job,
                )
            await self._runtime.check_dependencies(embedder_name=embedder_name)
            resolved_prompts = await self._runtime.prepare(
                path=path,
                metadata=metadata,
                partition=job.partition,
                indexation_config=indexation_config,
                embedder_name=embedder_name,
            )
        except Exception as exc:
            await self._report_failure(task, exc, log)
            return
        with self._runtime.indexation_config_active(indexation_config):
            # Reports its own outcome, failures included, through the task state.
            await self._worker.process_file(
                task_id=job.id,
                path=path,
                object_key=job.object_key,
                metadata=metadata,
                partition=job.partition,
                user={"id": job.user_id} if job.user_id is not None else None,
                workspace_ids=workspace_ids,
                replace=replace,
                indexation_config=indexation_config,
                embedder_name=embedder_name,
                require_existing_partition=bool(payload.get("require_existing_partition")),
                resolved_prompts=resolved_prompts,
                fence_holder_id=job.id,
                before_success=attach,
                attempt=job.attempt,
                lease_owner=self.owner,
                stop_requested=lambda: run.cancel_requested,
            )

    async def _report_failure(self, task: TaskRef, exc: Exception, log: Any) -> None:
        """A failure before the pipeline ran, reported as the pipeline's failures are."""
        try:
            await self._task_state.fail(
                task, classify_failure(exc), traceback.format_exc(), failure_reason_from_exception(exc)
            )
        except Exception as report_error:  # noqa: BLE001 - the sweeper settles it later
            log.opt(exception=exc).error(
                "Queue job failed before indexing; its outcome could not be recorded.",
                report_error=str(report_error),
            )

    async def _after_stop(self, run: _Run, log: Any) -> None:
        """Clean up a run the worker stopped: its own chunks, and on shutdown its lease."""
        job = run.job
        try:
            async with asyncio.timeout(GIVE_BACK_TIMEOUT_SECONDS):
                # A committed attempt's chunks are the file's vectors: they stay.
                if await self._documents.get_indexed_by_job(job.file_id, job.partition) != job.id:
                    await remove_attempt_vectors(
                        self._vectors,
                        partition=job.partition,
                        file_id=job.file_id,
                        job_id=job.id,
                        attempt=job.attempt,
                    )
                if run.stopped_by == "shutdown":
                    given_back = await self._jobs.give_back_job(job_id=job.id, attempt=job.attempt, owner=self.owner)
                    log.info("Job given back on shutdown", given_back=given_back)
        except Exception as exc:  # noqa: BLE001 - the next attempt and the sweeper finish it
            log.warning("Could not clean up a stopped queue job", stopped_by=run.stopped_by, error=str(exc))

    async def _after_run(self, run: _Run, path: str, log: Any) -> None:
        """Once the job is terminal by this attempt's hand: its callback, then its upload."""
        job = run.job
        try:
            row = await self._jobs.get_job(job.id)
        except Exception as exc:  # noqa: BLE001 - the sweeper clears an unsent callback
            log.warning("Could not read the job after its run", error=str(exc))
            return
        if row is None or row.status not in _TERMINAL:
            return
        if row.attempt != job.attempt or row.lease_owner != self.owner:
            return
        if row.status == DocumentStatus.FAILED and row.error_code == POISON:
            return  # the sweeper poisoned it, and sends its callback itself
        try:
            if row.status in (DocumentStatus.COMPLETED, DocumentStatus.FAILED):
                await send_queue_callback(self._jobs, job.id, self._sender())
            await self._runtime.settle_upload(job.object_key, path, succeeded=row.status == DocumentStatus.COMPLETED)
        except Exception as exc:  # noqa: BLE001 - the job's outcome is already recorded
            log.warning("Could not finish a settled queue job", error=str(exc))

    def _sender(self) -> Any:
        if self._callback_sender is not None:
            return self._callback_sender
        from services.workers.indexing_callback import send_indexing_callback

        return send_indexing_callback


__all__ = ["Heartbeat", "QueueWorker", "new_lease_owner"]
