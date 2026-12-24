"""The queue's indexing worker: claim the jobs of its lanes, run them, settle them.

One process is one worker, with one ``lease_owner`` made when it starts. It
first starts what its lanes parse with (a GPU lane's engine loads its models),
then its loop claims from all its lanes at once, up to each lane's free
concurrency, and runs each job through the shared
:class:`~services.workers.indexer_pool.IndexingRuntime`, reporting through
:class:`~services.workers.jobs_task_state.JobsTaskState`. A heartbeat renews
every lease it holds from a thread of its own, on a connection of its own, so
a stage that holds the event loop for minutes doesn't lose its lease.

- A job whose lease the heartbeat finds lost (renewed by no one, expired, or
  ended by the sweeper) is stopped at once; its run removes its own attempt's
  chunks unless it committed.
- A job whose cancel is requested stops before its next pipeline stage and
  ends ``CANCELLED``.
- A job whose file now parses with an engine this worker doesn't run, or on
  another of its own lanes (the PDF loader changed since it was queued), is
  given back on that lane before it runs, uncharged. One whose parser now
  needs no engine (the cpu lane's) runs here.
- A heartbeat that fails for a full lease stops every job (self-fencing), at
  that deadline: the sweeper may already have handed them to another worker.
  The worker then exits with an error, as when the heartbeat thread dies.
- On shutdown the worker stops claiming, gives its jobs the grace period to
  finish, then stops the rest and gives their leases back, uncharged. Then it
  closes its lanes' engines, which kills their child processes.

A job ends with its writes, then the settle (which releases its fence, slot
and content claim under the attempt's token), then its callback, then its
upload's settlement: only when this attempt's own report ended the job, never
on a retry, and never for a job the sweeper ended.
"""

from __future__ import annotations

import asyncio
import os
import secrets
import socket
import threading
import time
import traceback
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from core.models.catalog import DocumentStatus, IndexationJob
from core.observability.queue_metrics import record_queue_lease_lost
from core.observability.ray_metrics import (
    initialize_ingest_counters,
    initialize_stage_writer_counters,
    observe_queue_wait_from,
    record_document_terminal,
)
from core.ports.job_repo import JobRepository
from core.ports.task_state import TaskRef
from core.utils.consts import metadata_kept_on_replace
from core.utils.error_summary import failure_reason_from_exception
from core.utils.failure_kind import classify_failure
from core.utils.logging import get_logger
from services.workers.jobs_task_state import JobsTaskState
from services.workers.parsers.routing import backend_for_lane
from services.workers.queue_sweeper import send_queue_callback
from services.workers.stages.store import remove_attempt_vectors, remove_earlier_attempt_vectors

logger = get_logger()

#: The queue's timing: a lease lasts 90 s, and the heartbeat renews it every 30 s.
LEASE_SECONDS = 90
HEARTBEAT_SECONDS = 30.0
CLAIM_POLL_MIN_SECONDS = 0.5
CLAIM_POLL_MAX_SECONDS = 5.0
#: How long a stopped job's chunk removal may take, then its give-back on
#: shutdown: two budgets, so a vector store that hangs can't keep the lease
#: from going back. Compose's ``stop_grace_period`` covers both after the
#: shutdown grace and the wait for a vector write already sent, which a
#: stopped job lets finish (``vectordb.timeout``) so it can't land later.
CLEANUP_TIMEOUT_SECONDS = 10.0
GIVE_BACK_TIMEOUT_SECONDS = 10.0
#: On shutdown, how long past the grace a run reporting its outcome may take
#: to finish it (its settle, callback and upload settlement) before it is
#: stopped too. It runs alongside a stopped job's write, within Compose's
#: ``stop_grace_period``.
FINISH_TIMEOUT_SECONDS = 30.0
#: The longest the drain waits for a stopped run's vector write, whatever
#: ``VDB_TIMEOUT`` says: the compose stop budget sums this constant, so a larger
#: setting must not stretch the stop past it (the run is abandoned, and the
#: sweeper reclaims its job). The default of ``VectorDBConfig.timeout``.
MAX_VECTOR_WRITE_WAIT_SECONDS = 120.0
#: How long a settled job's callback may take, its token's clearing included,
#: before its upload is settled anyway. Within ``FINISH_TIMEOUT_SECONDS``.
CALLBACK_TIMEOUT_SECONDS = 15.0
#: How long the run waits for settlement (a pool connection,
#: then the object store): a run the drain already stopped can't be stopped
#: again, so an unbounded one would keep the worker from exiting.
SETTLE_UPLOAD_TIMEOUT_SECONDS = 15.0
#: How long the check of a lease the heartbeat didn't renew may wait (for a
#: pool connection, then the renewal) before the run is presumed lost.
LOST_CHECK_TIMEOUT_SECONDS = 10.0
#: On shutdown, how long the stage writer may take to write the stage history
#: the runs left buffered, before the catalog pool closes.
STAGE_WRITER_CLOSE_TIMEOUT_SECONDS = 10.0
#: The drain's last wait for the stopped runs to unwind. A run stuck on a
#: database call may never unwind (asyncpg's pool release waits for the
#: server's answer to its cancellation): past this bound it is abandoned, so
#: the worker's bounded teardown still runs. Its lease expires unreleased and
#: the sweeper reclaims the job, as when the entrypoint hard-exits.
DRAIN_ABANDON_TIMEOUT_SECONDS = (
    CLEANUP_TIMEOUT_SECONDS + GIVE_BACK_TIMEOUT_SECONDS + CALLBACK_TIMEOUT_SECONDS + SETTLE_UPLOAD_TIMEOUT_SECONDS
)

#: On shutdown, after the drain, how long an engine's chunks still running may
#: take before its children are killed. The drain has stopped every job, and
#: a stopped conversion kills its slot's child, so none should be left.
ENGINE_CLOSE_GRACE_SECONDS = 5.0
#: How long the worker waits for its engines' close, the kill of their
#: children included, before it stops without it: a child that won't die
#: (each slot's kill waits for it in turn) must not stretch the stop past
#: Compose's ``stop_grace_period``.
ENGINE_CLOSE_TIMEOUT_SECONDS = ENGINE_CLOSE_GRACE_SECONDS + 10.0

#: How long a job sent to another lane waits there before it can be claimed:
#: two workers whose settings disagree, in a rolling deploy, would otherwise
#: send it back and forth as fast as they claim (#1585).
REROUTE_DELAY_SECONDS = 5.0
#: How long a reroute waits after a give-back that failed, doubled each time
#: up to the longest. The run keeps
#: its claim meanwhile, so the heartbeat keeps the lease: left to expire, the
#: lease would come back through the sweeper, which can't tell an attempt that
#: never started: it sends a shared job back solo, and charges a solo job a
#: failure (#1750).
REROUTE_RETRY_FIRST_SECONDS = 1.0
REROUTE_RETRY_MAX_SECONDS = 30.0

#: Opens a job repository on a connection of the caller's thread's event loop,
#: and returns it with the coroutine that closes it.
OpenRepository = Callable[[], Awaitable[tuple[JobRepository, Callable[[], Awaitable[None]]]]]


def new_lease_owner() -> str:
    """``<hostname>-<pid>-<8 random hex>``: unique per process start."""
    return f"{socket.gethostname()}-{os.getpid()}-{secrets.token_hex(4)}"


class Heartbeat:
    """Renews a worker's leases from its own thread, on its own connection.

    Every ``interval_seconds`` it renews the claims ``claims()`` lists, in one
    statement, and hands the sent claims and the answer to ``on_renewed``. A
    claim missing from the answer was not renewed; ``True`` means its cancel is
    requested. ``self_fence_after_seconds`` after the last successful renewal
    was sent, and no later, it calls ``on_self_fence``: a failed renewal is
    tried again before that deadline, and one still pending at it is
    abandoned without waiting for it to unwind. An unexpected error that ends the thread calls ``on_failed``:
    nothing renews the leases after it. The callbacks run on the heartbeat's
    thread: the worker hands them over to its own loop.
    """

    def __init__(
        self,
        open_repository: OpenRepository,
        *,
        owner: str,
        claims: Callable[[], list[tuple[str, int]]],
        on_renewed: Callable[[list[tuple[str, int]], dict[str, bool]], None],
        on_self_fence: Callable[[], None],
        on_failed: Callable[[BaseException], None] | None = None,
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
        self._on_failed = on_failed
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
            await self._renew_until_stopped(repository)
        except Exception as exc:  # noqa: BLE001 - the thread ends: the worker must know
            logger.opt(exception=exc).error("The queue heartbeat stopped on an unexpected error")
            if self._on_failed is not None:
                self._on_failed(exc)
        finally:
            try:
                await close()
            except Exception as exc:  # noqa: BLE001 - shutting down
                logger.warning("Could not close the heartbeat's connection", error=str(exc))

    async def _renew_until_stopped(self, repository: JobRepository) -> None:
        # When the last successful renewal was sent: the lease it set runs
        # from no earlier than that, so the deadline is never past it.
        last_ok = self._monotonic()
        wait = self._interval
        # A renewal given up at the deadline, still unwinding (asyncpg rolls
        # back and releases the connection): the pool has that one connection,
        # so no other renewal is sent until it is done.
        abandoned: asyncio.Task[dict[str, bool]] | None = None
        # The wait runs off this loop, so an abandoned renewal unwinds meanwhile.
        while not await asyncio.to_thread(self._stop.wait, wait):
            wait = self._interval
            claims = self._claims()
            now = self._monotonic()
            if not claims:
                last_ok = now
                continue
            deadline = last_ok + self._self_fence_after
            if now >= deadline:
                logger.error("No heartbeat for a full lease; stopping every job of this worker")
                self._on_self_fence()
                last_ok = now
                continue
            if abandoned is not None and not abandoned.done():
                wait = min(self._interval, deadline - now)
                continue
            abandoned = None
            renewal = asyncio.ensure_future(
                repository.heartbeat_jobs(claims=claims, owner=self._owner, lease_seconds=self._lease_seconds)
            )
            # asyncio.wait, not wait_for: it doesn't wait for a cancelled call
            # to unwind, so the deadline holds however long that takes.
            done, _ = await asyncio.wait({renewal}, timeout=deadline - now)
            if not done:
                renewal.cancel()
                renewal.add_done_callback(_retrieve_exception)
                abandoned = renewal
                logger.warning("Queue heartbeat got no answer before the lease's deadline", jobs=len(claims))
                wait = 0.0  # fences at once: the deadline has passed
                continue
            try:
                renewed = renewal.result()
            except Exception as exc:  # noqa: BLE001 - counted toward self-fencing
                logger.warning("Queue heartbeat failed", error=str(exc) or type(exc).__name__, jobs=len(claims))
                # Again before the deadline, never after it.
                wait = min(self._interval, max(deadline - self._monotonic(), 0.0))
                continue
            last_ok = now
            self._on_renewed(claims, renewed)


def _retrieve_exception(task: asyncio.Task[Any]) -> None:
    """Mark an abandoned renewal's error as seen: it was already counted when the renewal was given up."""
    if not task.cancelled():
        task.exception()


@dataclass
class _Run:
    job: IndexationJob
    task: asyncio.Task[None] | None = None
    cancel_requested: bool = False
    #: Why the worker stopped the run: ``lost``, ``self_fenced`` or ``shutdown``.
    stopped_by: str | None = None
    #: The run reported its outcome (sent, or answered): it is ending, and a
    #: missed renewal no longer stops it.
    reporting: bool = False
    #: How this attempt's own report ended the job, if it did: its callback
    #: and its upload's settlement follow it, and nothing else's.
    ended: DocumentStatus | None = None
    #: The run reached its catalog write, after storing all its chunks. Until
    #: then its chunks can't be the file's, whatever the catalog says: every
    #: attempt of the job shares the job id the catalog records.
    catalog_write_started: bool = False
    #: The catalog write's outcome is unknown (still going after the stop's
    #: wait, or failed in a way that can follow the commit): it may have
    #: committed, so the run's chunks stay.
    catalog_write_unknown: bool = False
    #: A check of a lease the heartbeat didn't renew is under way: the next
    #: missed renewal doesn't start another.
    confirming: bool = False


class QueueWorker:
    """Claims the jobs of ``lanes`` and runs up to each lane's concurrency of them at once.

    A lane in ``lane_concurrency`` runs up to that many jobs (a GPU lane: its
    engine's slots, so the pod claims no more jobs than its engine can start
    while another pod is idle; the chunks of those jobs still share the
    slots); every other lane up to ``concurrency``.
    """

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
        lane_concurrency: Mapping[str, int] | None = None,
        owner: str | None = None,
        lease_seconds: int = LEASE_SECONDS,
        heartbeat_seconds: float = HEARTBEAT_SECONDS,
        shutdown_grace_seconds: float = 25.0,
        vector_write_timeout: float = 0.0,
        poll_min_seconds: float = CLAIM_POLL_MIN_SECONDS,
        poll_max_seconds: float = CLAIM_POLL_MAX_SECONDS,
        callback_sender: Any = None,
        start_timeout: float | None = None,
    ) -> None:
        if not lanes:
            raise ValueError("A queue worker needs at least one lane.")
        if concurrency < 1:
            raise ValueError("A queue worker runs at least one job at a time.")
        lane_concurrency = dict(lane_concurrency or {})
        unserved = sorted(set(lane_concurrency) - set(lanes))
        if unserved:
            raise ValueError(f"Concurrency given for lanes the worker doesn't serve: {unserved}")
        if any(limit < 1 for limit in lane_concurrency.values()):
            raise ValueError("A queue worker runs at least one job of each lane at a time.")
        self.owner = owner or new_lease_owner()
        self._runtime = runtime
        self._jobs = job_repo
        self._documents = document_repo
        self._vectors = vector_store
        self._lanes = list(lanes)
        self._lane_limits = {lane: lane_concurrency.get(lane, concurrency) for lane in self._lanes}
        # Whether the lanes have started and the loop claims (``ready``).
        self._ready = False
        self._lease_seconds = lease_seconds
        self._grace = shutdown_grace_seconds
        self._vector_write_timeout = vector_write_timeout
        self._start_timeout = start_timeout
        self._poll_min = poll_min_seconds
        self._poll_max = poll_max_seconds
        self._callback_sender = callback_sender
        self._task_state = JobsTaskState(
            job_repo, lease_seconds=lease_seconds, on_report=self._on_report, on_end=self._on_end
        )
        self._worker = runtime.build_worker(self._task_state, max_active_tasks=sum(self._lane_limits.values()))
        # By job and attempt: an attempt the sweeper requeued can still be
        # cleaning up here when this worker claims the job's next one.
        self._runs: dict[tuple[str, int], _Run] = {}
        # The attempt of each job to renew. Read by the heartbeat's thread.
        self._claims: dict[str, int] = {}
        self._claims_lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._shutdown: asyncio.Event | None = None
        self._wake: asyncio.Event | None = None
        self._heartbeat_error: BaseException | None = None
        # Tasks started for the heartbeat's results, held until they end: the
        # event loop keeps only a weak reference to a task.
        self._pending: set[asyncio.Task[Any]] = set()
        self._heartbeat = Heartbeat(
            open_heartbeat_repository,
            owner=self.owner,
            claims=self._claim_snapshot,
            on_renewed=lambda sent, renewed: self._call_soon(self._on_renewed, sent, renewed),
            on_self_fence=lambda: self._call_soon(self._on_self_fence),
            on_failed=lambda exc: self._call_soon(self._on_heartbeat_failed, exc),
            lease_seconds=lease_seconds,
            interval_seconds=heartbeat_seconds,
        )

    # --- Lifecycle -----------------------------------------------------------------

    @property
    def ready(self) -> bool:
        """True once the lanes have started and the loop claims, until shutdown is requested."""
        return self._ready and self._shutdown is not None and not self._shutdown.is_set()

    def request_shutdown(self) -> None:
        """Stop claiming and drain; safe from a signal handler on the worker's loop."""
        if self._shutdown is not None:
            self._shutdown.set()

    async def run(self) -> None:
        """Start the lanes, claim and run jobs until :meth:`request_shutdown`, then drain."""
        self._loop = asyncio.get_running_loop()
        self._shutdown = asyncio.Event()
        self._wake = asyncio.Event()
        # Before the lanes start: the series exist while the models load.
        initialize_ingest_counters()
        initialize_stage_writer_counters()
        log = logger.bind(owner=self.owner, lanes=self._lanes)
        if not await self._start_lanes(log):
            return
        try:
            await asyncio.to_thread(self._heartbeat.start)
        except BaseException:
            try:
                # Its thread may have started before the error or the cancel.
                await asyncio.to_thread(self._heartbeat.stop)
            finally:
                await self._close_engines()
            raise
        log.info("Queue worker started", concurrency=self._lane_limits)
        drained = False
        try:
            self._ready = True
            delay = self._poll_min
            while not self._shutdown.is_set():
                claimed = await self._claim()
                if claimed:
                    delay = self._poll_min
                    continue
                await self._wait(delay)
                delay = min(delay * 2, self._poll_max)
            self._ready = False
            await self._drain()
            drained = True
            await self._close_stage_writer()
            await self._finish_held()
        finally:
            self._ready = False
            try:
                if not drained:
                    # An error or a cancel: the jobs stop before their engines
                    # close, or a conversion cut short could pass for a file's
                    # own failure (an email's attachment, skipped).
                    await self._stop_runs()
            finally:
                try:
                    await self._close_engines()
                finally:
                    await asyncio.to_thread(self._heartbeat.stop)
                    log.info("Queue worker stopped")
        if self._heartbeat_error is not None:
            # Exit with an error: a worker that can't keep a lease must not run.
            raise RuntimeError("The queue heartbeat stopped or fenced: this worker can't keep its leases") from (
                self._heartbeat_error
            )

    async def _start_lanes(self, log: Any) -> bool:
        """Start what the lanes parse with, before the first claim; False when asked to stop first.

        A start that fails, or outlasts ``start_timeout`` (a model load that
        hangs), closes what it started and raises: the worker exits with an
        error, having claimed nothing, and its deployment restarts it. One
        stopped by a shutdown, or cancelled, closes what it started too.
        """
        assert self._shutdown is not None
        start = asyncio.ensure_future(self._runtime.start(self._lanes))
        stop = asyncio.ensure_future(self._shutdown.wait())
        try:
            await asyncio.wait({start, stop}, timeout=self._start_timeout, return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:
            # Cancelled from outside (the process is going): the start stops,
            # and what it started closes, before the cancel goes on.
            start.cancel()
            await asyncio.gather(start, return_exceptions=True)
            try:
                await self._close_engines()
            except Exception:
                # The cancel goes on, not this: the process is going anyway.
                log.exception("Queue worker could not close its lanes' engines while cancelled")
            raise
        finally:
            stop.cancel()
        if not start.done():
            stopping = self._shutdown.is_set()
            if stopping:
                log.info("Queue worker asked to stop while its lanes started")
            else:
                log.error("The queue worker's lanes did not start in time", timeout_seconds=self._start_timeout)
            start.cancel()
            await asyncio.gather(start, return_exceptions=True)
            await self._close_engines()
            if stopping:
                return False
            raise TimeoutError(f"The queue worker's lanes did not start within {self._start_timeout:g} s")
        try:
            start.result()
        except BaseException:
            log.exception("Starting the queue worker's lanes failed")
            await self._close_engines()
            raise
        return True

    async def _close_engines(self) -> None:
        """Close the lanes' engines, waiting at most ``ENGINE_CLOSE_TIMEOUT_SECONDS``.

        A close past that bound is left to go on, uncancelled, and the stop
        goes on without it, within Compose's ``stop_grace_period``; the
        children it still had to kill go with the container.
        """
        close = asyncio.ensure_future(self._runtime.close(ENGINE_CLOSE_GRACE_SECONDS))
        done, _ = await asyncio.wait({close}, timeout=ENGINE_CLOSE_TIMEOUT_SECONDS)
        if not done:
            logger.warning(
                "Closing the lanes' engines outlasted its bound; stopping without it",
                timeout_seconds=ENGINE_CLOSE_TIMEOUT_SECONDS,
            )
            self._hold(close)
            return
        close.result()

    async def _claim(self) -> list[IndexationJob]:
        """Claim from every lane at once, up to each lane's free concurrency.

        One claim, not one per lane: the repository then keeps a single order
        across the lanes, so a solo job next in one of them stops the refills
        of the others until this worker has drained for it. Claimed lane by
        lane, a busy lane listed first would keep the solo job of a later one
        waiting for as long as its own backlog lasted.
        """
        assert self._shutdown is not None
        free = {lane: max(self._lane_limits[lane] - self._running_in(lane), 0) for lane in self._lanes}
        total = sum(free.values())
        if total == 0 or self._shutdown.is_set():
            return []
        claim = asyncio.ensure_future(
            self._jobs.claim_jobs(
                lanes=list(self._lanes),
                limit=total,
                lane_limits=free,
                owner=self.owner,
                lease_seconds=self._lease_seconds,
            )
        )
        stop = asyncio.ensure_future(self._shutdown.wait())
        try:
            await asyncio.wait({claim, stop}, return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:
            # Cancelled from outside: the claim stops too, rolled back unless
            # it has committed. What it took by then goes straight back, as
            # none of it started; a commit the cancel cut off before its
            # answer leaves those leases to expire for the sweeper. The wait
            # for it is bounded, as the stop budget counts: a claim still
            # unwinding past it gives its jobs back if it ends before the
            # process does, or leaves their leases to expire.
            claim.cancel()
            try:
                await asyncio.wait({claim}, timeout=CLEANUP_TIMEOUT_SECONDS)
            except asyncio.CancelledError:
                # Cancelled again while it waits: the claim is held all the same.
                self._hold(asyncio.ensure_future(self._give_back_late_claim(claim)))
                raise
            if not claim.done():
                self._hold(asyncio.ensure_future(self._give_back_late_claim(claim)))
            elif not claim.cancelled() and claim.exception() is None:
                # Held, so a cancel during the give-back doesn't cut it off.
                give_back = asyncio.ensure_future(self._give_back_unstarted(claim.result()))
                self._hold(give_back)
                await asyncio.shield(give_back)
            raise
        finally:
            stop.cancel()
        if not claim.done():
            # Asked to stop while the claim waits (for a pool connection, say):
            # the drain starts now. What the claim takes once it ends is given
            # back, within the wait for the tasks left to finish; past that,
            # its leases expire and the sweeper recovers the jobs.
            self._hold(asyncio.ensure_future(self._give_back_late_claim(claim)))
            return []
        try:
            claimed = claim.result()
        except Exception as exc:  # noqa: BLE001 - the next poll retries
            logger.warning("Claiming queue jobs failed", error=str(exc))
            return []
        if self._shutdown.is_set():
            # Asked to stop while the claim ran: these never started, so they
            # go straight back; the drain is for the jobs already running.
            self._hold(asyncio.ensure_future(self._give_back_unstarted(claimed)))
            return []
        for job in claimed:
            if job.attempt == 1 and job.claimed_at is not None:
                # From the enqueue to the first claim, both stamped by the
                # database. A retry's wait is its backoff, not the queue's.
                observe_queue_wait_from(job.created_at.isoformat(), now=job.claimed_at)
            self._start(job)
        return claimed

    def _running_in(self, lane: str) -> int:
        # Not a run whose report has ended its job: its parse and its writes are
        # done, and only its callback and its upload's settlement are left.
        return sum(1 for run in self._runs.values() if run.job.lane == lane and run.ended is None)

    async def _give_back_late_claim(self, claim: asyncio.Future[list[IndexationJob]]) -> None:
        try:
            claimed = await claim
        except Exception as exc:  # noqa: BLE001 - nothing was claimed
            logger.warning("Claiming queue jobs failed", error=str(exc))
            return
        await self._give_back_unstarted(claimed)

    async def _give_back_unstarted(self, jobs: list[IndexationJob]) -> None:
        # One shutdown budget for the entire batch, even if Postgres stalls.
        async def give_back(job: IndexationJob) -> None:
            run = _Run(job=job)
            log = logger.bind(task_id=job.id, attempt=job.attempt)
            await self._return_lease(run, log)
            if run.ended is not None:
                metadata = (job.payload or {}).get("metadata") or {}
                await self._after_run(run, str(metadata.get("source") or ""), log)

        await asyncio.gather(*(give_back(job) for job in jobs))

    async def _finish_held(self) -> None:
        """Wait, at most ``CALLBACK_TIMEOUT_SECONDS``, for the tasks left to finish on their own.

        A callback past its deadline is left to finish while its upload is
        settled; the database pool closes once the worker stops, and a send
        cut off then is lost, its token cleared unsent. What is still going
        after the wait is cancelled, so it gives its connection back before
        the pool closes; the entrypoint bounds that close too.
        """
        if not self._pending:
            return
        _, late = await asyncio.wait(list(self._pending), timeout=CALLBACK_TIMEOUT_SECONDS)
        for task in late:
            task.cancel()
        if late:
            logger.warning("Callbacks still in flight at shutdown were cancelled", tasks=len(late))
            await asyncio.wait(late, timeout=1.0)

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
        """Give the running jobs the grace period, then stop the rest and give them back.

        A run already reporting its outcome is left to finish it, for at most
        ``FINISH_TIMEOUT_SECONDS`` more, then stopped too: its writes are
        token-guarded, and a stalled report must not use up the stop budget.
        """
        tasks = [run.task for run in self._runs.values() if run.task is not None]
        if not tasks:
            return
        logger.info("Queue worker draining", jobs=len(tasks), grace_seconds=self._grace)
        _, pending = await asyncio.wait(tasks, timeout=self._grace)
        write_deadline = time.monotonic() + self._vector_write_timeout
        finishing: list[_Run] = []
        for run in list(self._runs.values()):
            if run.task in pending:
                if self._is_reporting(run):
                    finishing.append(run)
                else:
                    self._stop_run(run, "shutdown")
        if finishing:
            _, late = await asyncio.wait([run.task for run in finishing], timeout=FINISH_TIMEOUT_SECONDS)
            for run in finishing:
                if run.task in late:
                    logger.bind(task_id=run.job.id).warning("A job's report outlasted the shutdown; stopping it")
                    self._stop_run(run, "shutdown")
        if pending:
            # A stopped run finishes its outstanding vector write before cleanup and lease return.
            write_remaining = max(0.0, write_deadline - time.monotonic())
            _, stuck = await asyncio.wait(pending, timeout=write_remaining + DRAIN_ABANDON_TIMEOUT_SECONDS)
            for task in stuck:
                logger.bind(task_id=task.get_name()).warning(
                    "A stopped job's unwind outlasted the drain; abandoning it, its lease expires"
                )
                self._abandon(task)

    async def _stop_runs(self) -> None:
        """Stop every run at once and wait for its unwind, bounded as the drain's stops are.

        The exit on an error or a cancel, which has no grace period: each
        stopped run gives its lease back, as on a shutdown.
        """
        pending = {run.task for run in self._runs.values() if run.task is not None and not run.task.done()}
        if not pending:
            return
        logger.warning("Queue worker stopping its jobs on its way out", jobs=len(pending))
        for run in list(self._runs.values()):
            self._stop_run(run, "shutdown")
        _, stuck = await asyncio.wait(pending, timeout=self._vector_write_timeout + DRAIN_ABANDON_TIMEOUT_SECONDS)
        for task in stuck:
            logger.bind(task_id=task.get_name()).warning(
                "A stopped job's unwind outlasted the stop; abandoning it, its lease expires"
            )
            self._abandon(task)

    async def _close_stage_writer(self) -> None:
        """Write the stage history the runs left buffered, before the catalog pool closes.

        The writer bounds its own drain; this bounds the wait for it too, and
        leaves it to the deadline after that.
        """
        close = asyncio.ensure_future(self._worker.close_stage_writer())
        done, _ = await asyncio.wait({close}, timeout=STAGE_WRITER_CLOSE_TIMEOUT_SECONDS)
        if not done:
            logger.warning("The stage history outlasted its drain on shutdown; leaving it")
            self._abandon(close)
        elif close.exception() is not None:
            logger.warning("Could not drain the stage history on shutdown", error=str(close.exception()))

    # --- Heartbeat results, on the worker's loop ------------------------------------

    def _call_soon(self, callback: Callable[..., Any], *args: Any) -> None:
        if self._loop is not None and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(callback, *args)

    def _claim_snapshot(self) -> list[tuple[str, int]]:
        with self._claims_lock:
            return list(self._claims.items())

    def _on_renewed(self, sent: list[tuple[str, int]], renewed: dict[str, bool]) -> None:
        for job_id, attempt in sent:
            run = self._runs.get((job_id, attempt))
            if run is None:
                continue
            if job_id not in renewed:
                if run.confirming:
                    continue  # one check at a time: the pool may be full
                run.confirming = True
                task = asyncio.ensure_future(self._confirm_lost(run))
                self._pending.add(task)
                task.add_done_callback(self._pending.discard)
            elif renewed[job_id]:
                self._cancel_requested(run)

    def _cancel_requested(self, run: _Run) -> None:
        if not run.cancel_requested:
            logger.bind(task_id=run.job.id).info("Cancel requested; the job stops before its next stage")
            run.cancel_requested = True

    async def _confirm_lost(self, run: _Run) -> None:
        """Stop a run whose lease wasn't renewed, unless the run is reporting its own outcome.

        The heartbeat can race the run's settle: a job this attempt is settling
        isn't renewed either, and stopping it would cut off its callback.
        Otherwise the lease is renewed once more from this loop, against the
        database's clock: a transient miss is renewed, while an expired lease,
        a row the sweeper ended or requeued, or another worker's attempt is not.
        That renewal waits at most ``LOST_CHECK_TIMEOUT_SECONDS``: with the
        pool full, the run is presumed lost rather than kept with its slot.
        """
        try:
            await self._check_lost(run)
        finally:
            run.confirming = False

    async def _check_lost(self, run: _Run) -> None:
        if run.reporting:
            return
        job = run.job
        # Its own task, waited for a bounded time: a renewal cancelled while it
        # holds a connection would still wait for its rollback and the
        # connection's return, so the decision can't wait for its unwinding.
        renewal = asyncio.ensure_future(
            self._jobs.heartbeat_jobs(
                claims=[(job.id, job.attempt)], owner=self.owner, lease_seconds=self._lease_seconds
            )
        )
        try:
            done, _ = await asyncio.wait({renewal}, timeout=LOST_CHECK_TIMEOUT_SECONDS)
        except asyncio.CancelledError:
            self._abandon(renewal)
            raise
        if not done:
            # Not in time: presumed lost now; the renewal is left to unwind.
            self._abandon(renewal)
            renewed: dict[str, bool] = {}
        elif renewal.exception() is not None:
            renewed = {}  # can't tell: the attempt is presumed lost
        else:
            renewed = renewal.result()
        if job.id in renewed:
            if renewed[job.id]:
                self._cancel_requested(run)
            return
        if run.reporting:
            return  # its report began while the renewal ran
        logger.bind(task_id=job.id, attempt=job.attempt).warning("Lease lost; stopping the job")
        self._stop_run(run, "lost")

    @staticmethod
    def _is_reporting(run: _Run) -> bool:
        """The run is reporting its outcome, or ended the job: it finishes, unstopped.

        Its settle may have committed before ``ended`` is set; stopped there,
        nothing would send its callback or settle its upload. Its writes are
        token-guarded, so a stale one is refused anyway.
        """
        return run.reporting or run.ended is not None

    def _on_self_fence(self) -> None:
        """No lease renewed for a full lease: stop every job, then the worker.

        The sweeper may already have handed the jobs to another worker. A
        worker that went on claiming would fence each new job a lease later,
        and the sweeper would end up poisoning healthy files; it exits with an
        error instead, so a restart starts over on a fresh connection.
        """
        for run in list(self._runs.values()):
            if not self._is_reporting(run):
                self._stop_run(run, "self_fenced")
        if self._heartbeat_error is None:
            self._heartbeat_error = RuntimeError("No lease was renewed for a full lease: the worker fenced itself")
        self.request_shutdown()

    def _on_heartbeat_failed(self, error: BaseException) -> None:
        """Nothing renews the leases any more: stop every job, then the worker."""
        self._heartbeat_error = error
        self._on_self_fence()

    # --- This attempt's reports, from its task state ----------------------------------

    def _on_report(self, task: TaskRef) -> None:
        run = self._runs.get((task.task_id, task.attempt or 0))
        if run is not None:
            run.reporting = True

    def _on_end(self, task: TaskRef, status: DocumentStatus) -> None:
        run = self._runs.get((task.task_id, task.attempt or 0))
        if run is not None:
            run.ended = status

    def _stop_run(self, run: _Run, reason: str) -> None:
        if run.stopped_by is None and run.task is not None and not run.task.done():
            run.stopped_by = reason
            run.task.cancel()
            if reason != "shutdown":
                record_queue_lease_lost(run.job.lane)

    # --- One job --------------------------------------------------------------------

    def _start(self, job: IndexationJob) -> None:
        for (job_id, attempt), older in list(self._runs.items()):
            if job_id == job.id and attempt < job.attempt:
                # The sweeper requeued it and this worker claimed it again: the
                # older attempt is lost, and must not unregister this one.
                self._stop_run(older, "lost")
        run = _Run(job=job)
        self._runs[(job.id, job.attempt)] = run
        with self._claims_lock:
            self._claims[job.id] = job.attempt
        run.task = asyncio.create_task(self._run_job(run), name=f"queue-job-{job.id}")
        run.task.add_done_callback(lambda _task, run=run: self._finished(run))

    def _release_claim(self, job: IndexationJob) -> None:
        """Stop renewing this attempt's lease, and only this attempt's."""
        with self._claims_lock:
            if self._claims.get(job.id) == job.attempt:
                del self._claims[job.id]

    def _finished(self, run: _Run) -> None:
        key = (run.job.id, run.job.attempt)
        if self._runs.get(key) is run:
            del self._runs[key]
        self._release_claim(run.job)
        if self._wake is not None:
            self._wake.set()

    async def _run_job(self, run: _Run) -> None:
        job = run.job
        payload = job.payload or {}
        metadata = dict(payload.get("metadata") or {})
        metadata["file_id"] = job.file_id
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
            self._release_claim(job)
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
                # Checked in each insert's transaction: an attempt that lost the
                # job meanwhile can't add back a membership removed since.
                queue_attempt=(job.attempt, self.owner),
            )

        attach = attach_to_workspaces if workspace_ids and not replace else None
        try:
            indexed_by_job = await self._documents.get_indexed_by_job(job.file_id, job.partition)
            if indexed_by_job == job.id:
                # An earlier attempt committed and died before settling. It
                # redoes the workspace attachment and settles with the degraded
                # stages its commit recorded on the job. The topic tags were
                # written with that commit. A replace's leftovers (the old
                # chunks and original) stay, for later cleanup.
                # A catalog lookup can outlast the lease. Verify ownership before
                # writing workspace membership. A late cancel cannot undo a commit.
                renewed = await self._jobs.heartbeat_jobs(
                    claims=[(job.id, job.attempt)], owner=self.owner, lease_seconds=self._lease_seconds
                )
                if job.id not in renewed:
                    return
                log.info("The file was committed by an earlier attempt; finishing the job")
                if attach is not None:
                    await attach()
                await self._task_state.complete(task, list(job.degraded_stages or []))
                return
            # The lane was chosen at the enqueue, from the PDF loader the API
            # had then; the parse resolves it again from this worker's. A job
            # queued before the loader changed would fail on the lane guard
            # (a PDF), or lose its PDF attachments (an email), when its parser
            # now needs an engine: it goes to that engine's lane instead,
            # unstarted and uncharged. A parser that needs none (the cpu lane's)
            # runs on any worker, so that job runs here: given back, it would
            # wait on a deployment that runs no cpu worker.
            # By the name the parse detects the type from, not the stored one:
            # sanitized, a name such as ``.pdf`` loses the extension the parse sees.
            parsed_name = metadata.get("original_filename") or job.filename
            if parsed_name is not None:
                lane = self._runtime.lane_for(parsed_name, metadata.get("mimetype"), indexation_config)
                if lane != job.lane and (lane in self._lanes or backend_for_lane(lane) is not None):
                    await self._reroute(run, lane, log)
                    return
            if not await self._task_state.start(task):
                return
            if replace:
                # What the caller gave the previous version, under this
                # request's own keys, as on the Ray path (#1425). Read by each
                # attempt, not at the enqueue: this job holds the file's fence
                # now, so a replace that ran before it has ended, and no
                # metadata update can start before it ends. A delete can: it
                # takes the fence, and this job's commit is then refused. The
                # callback reads the job's row, so it echoes the request alone.
                stored = await self._documents.get_file_metadata(job.file_id, job.partition)
                metadata = {**metadata_kept_on_replace(stored), **metadata}
            # The registry first: an endpoint registered since this worker
            # started is loaded here (reload on a miss), before the check
            # embeds through it. Nothing is parsed before the check.
            resolved_prompts = await self._runtime.prepare(
                path=path,
                metadata=metadata,
                partition=job.partition,
                indexation_config=indexation_config,
                embedder_name=embedder_name,
            )
            # Before the earlier attempts' cleanup too, which calls the vector
            # store: an outage fails every attempt alike, as a dependency.
            await self._runtime.check_dependencies(embedder_name=embedder_name)
            if job.attempt > 1:
                await self._remove_earlier_attempts(job, indexed_by_job, embedder_name)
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
                on_catalog_write=lambda started: self._on_catalog_write(run, started),
            )

    @staticmethod
    def _on_catalog_write(run: _Run, started: bool | None) -> None:
        if started is None:
            run.catalog_write_unknown = True
        else:
            run.catalog_write_started = started

    async def _remove_earlier_attempts(
        self, job: IndexationJob, indexed_by_job: str | None, embedder_name: str | None
    ) -> None:
        try:
            await remove_earlier_attempt_vectors(
                self._vectors,
                partition=job.partition,
                file_id=job.file_id,
                job_id=job.id,
                attempt=job.attempt,
                indexed_by_job=indexed_by_job,
            )
        except Exception:
            # A store that went down since the check: the outage's failure,
            # retried as one, rather than the file's. Up, the delete's own.
            await self._runtime.check_dependencies(embedder_name=embedder_name)
            raise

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
        """Clean up a run the worker stopped: its own chunks, then on shutdown its lease.

        Each in its own time budget, and the give-back whatever the cleanup
        did, since a lease not given back waits for its expiry. A cleanup that
        fails or times out is only logged: an attempt that starts later removes
        what earlier ones left before it writes, but one already running does
        not, so what this run wrote then stays until an orphan sweep removes it
        (#1651). Recording the removal on the job (``vector_removal_pending``)
        would hand the sweeper the job's chunks while another attempt of it
        writes them.
        """
        job = run.job
        try:
            async with asyncio.timeout(CLEANUP_TIMEOUT_SECONDS):
                # A committed attempt's chunks are the file's vectors: they stay.
                # The catalog names the job, not the attempt, so a run stopped
                # before its own catalog write removes its chunks whatever the
                # catalog says: a later attempt may have committed meanwhile,
                # and this run's write, landed late, must not stay beside it.
                # A write in flight at the stop was let finish, and one that
                # surely wrote nothing cleared the flag. One whose outcome is
                # unknown may still commit, or have committed: the catalog
                # can't tell yet, so its chunks stay, for the next attempt or
                # the orphan sweep (#1651).
                if run.catalog_write_unknown:
                    log.warning("A stopped queue job's catalog write has an unknown outcome; keeping its chunks")
                elif not run.catalog_write_started or (
                    await self._documents.get_indexed_by_job(job.file_id, job.partition) != job.id
                ):
                    await remove_attempt_vectors(
                        self._vectors,
                        partition=job.partition,
                        file_id=job.file_id,
                        job_id=job.id,
                        attempt=job.attempt,
                    )
        except Exception as exc:  # noqa: BLE001 - see the docstring: a later attempt or the orphan sweep (#1651)
            log.warning(
                "Could not remove a stopped queue job's chunks",
                stopped_by=run.stopped_by,
                error=str(exc) or type(exc).__name__,
            )
        if run.stopped_by == "shutdown":
            await self._return_lease(run, log)

    async def _reroute(self, run: _Run, lane: str, log: Any) -> None:
        """Give a claimed job back on the lane its file now parses on, before it ran.

        Two workers whose settings disagree (a rolling deploy of a loader
        change) would send it back and forth: each hop waits
        ``REROUTE_DELAY_SECONDS`` before the next claim, costs no attempt's
        failure and parses nothing, and the warning names both lanes. It ends
        once every worker runs the same settings.
        """
        log.warning("The job's file now parses on another lane; giving it back there", lane=run.job.lane, to_lane=lane)
        # Until it is given back, or the run is stopped (a lost lease, or the
        # drain, whose stop gives the job back on its old lane), for one lease
        # at most: a give-back that keeps failing while the heartbeat renews
        # would hold the old lane's slot for good. Past it the lease is left to
        # expire, and the sweeper recovers the job as a crash: it comes back
        # solo, on its old lane, and a solo job is charged (#1750).
        give_up_at = time.monotonic() + self._lease_seconds
        retry = REROUTE_RETRY_FIRST_SECONDS
        while not await self._return_lease(run, log, lane=lane):
            if time.monotonic() + retry > give_up_at:
                log.warning("Giving up giving the job back on its new lane; its lease will expire", to_lane=lane)
                return
            await asyncio.sleep(retry)
            retry = min(retry * 2, REROUTE_RETRY_MAX_SECONDS)

    async def _return_lease(self, run: _Run, log: Any, *, lane: str | None = None) -> bool:
        """False when the give-back failed, and the job is still this attempt's."""
        job = run.job
        try:
            async with asyncio.timeout(GIVE_BACK_TIMEOUT_SECONDS):
                if lane is None:
                    outcome = await self._jobs.give_back_job(job_id=job.id, attempt=job.attempt, owner=self.owner)
                else:
                    outcome = await self._jobs.give_back_job(
                        job_id=job.id,
                        attempt=job.attempt,
                        owner=self.owner,
                        lane=lane,
                        delay_seconds=REROUTE_DELAY_SECONDS,
                    )
        except Exception as exc:  # noqa: BLE001 - the sweeper reclaims it once its lease expires
            log.warning(
                "Could not give a stopped queue job back"
                if lane is None
                else "Could not give the job back on its new lane",
                error=str(exc) or type(exc).__name__,
            )
            return False
        log.info(
            "Job given back on shutdown" if lane is None else "Job given back on its new lane",
            outcome=outcome.value if outcome is not None else "stale",
        )
        if outcome == DocumentStatus.CANCELLED:
            # The give-back ended it (a cancel asked before its commit, or a
            # delete), under this attempt's token: its upload is this run's to
            # settle. Told by the give-back's own transaction, so a read that
            # fails afterwards can't lose it.
            run.ended = DocumentStatus.CANCELLED
            record_document_terminal(DocumentStatus.CANCELLED.value)
        return True

    async def _after_run(self, run: _Run, path: str, log: Any) -> None:
        """Once this attempt's own report ended the job: its callback, then its upload.

        Each tried whatever the other did. A job the sweeper ended (poisoned,
        cancelled, its partition gone) is not this run's: the sweeper sends
        that callback.
        """
        job = run.job
        if run.ended is None:
            return
        cancelled: asyncio.CancelledError | None = None
        if run.ended in (DocumentStatus.COMPLETED, DocumentStatus.FAILED):
            # Its own task, waited for a bounded time: a cancelled callback
            # still clears its token in a ``finally``, and a stalled database
            # call there must not keep the upload from being settled.
            callback = asyncio.ensure_future(send_queue_callback(self._jobs, job.id, self._sender()))
            try:
                await asyncio.wait_for(asyncio.shield(callback), CALLBACK_TIMEOUT_SECONDS)
            except asyncio.CancelledError as exc:
                # Stopped mid-callback (a report that outlasted the shutdown):
                # the upload is still settled, then the stop goes on.
                cancelled = exc
                self._abandon(callback)
            except TimeoutError:
                if callback.done():
                    # The callback's own timeout (its lookup or its token's
                    # clearing), not this deadline: it failed, and is over.
                    log.warning("Could not send a settled queue job's callback", error="TimeoutError")
                else:
                    # Still going (a slow lookup, a send in flight): left to
                    # finish on its own, each of its steps bounded, since a
                    # cancelled send clears its token and is never sent again.
                    log.warning("A settled queue job's callback outlasted its deadline; settling its upload meanwhile")
                    self._hold(callback)
            except Exception as exc:  # noqa: BLE001 - the sweeper clears a token left behind
                log.warning("Could not send a settled queue job's callback", error=str(exc) or type(exc).__name__)
        # Its own task too: a store that waits for its thread once cancelled
        # (the filesystem's delete) would hold this run past its budget.
        settle = asyncio.ensure_future(
            self._settle_upload(job, path, succeeded=run.ended == DocumentStatus.COMPLETED, log=log)
        )
        try:
            await asyncio.wait_for(asyncio.shield(settle), SETTLE_UPLOAD_TIMEOUT_SECONDS)
        except asyncio.CancelledError:
            self._abandon(settle)
            raise
        except TimeoutError:
            if settle.done():
                log.warning("Could not settle a settled queue job's upload", error="TimeoutError")
            else:
                log.warning("A settled queue job's upload settlement outlasted its deadline; leaving it")
                self._abandon(settle)
        except Exception as exc:  # noqa: BLE001 - the job's outcome is already recorded
            log.warning("Could not settle a settled queue job's upload", error=str(exc) or type(exc).__name__)
        if cancelled is not None:
            raise cancelled

    async def _settle_upload(self, job: IndexationJob, path: str, *, succeeded: bool, log: Any) -> None:
        """Settle the job's upload, unless another unfinished queue job still uses its key.

        A replacement can be admitted with the same key while this job runs:
        deleting the object now would leave it nothing to read, and no retry
        brings it back. The last job using the key deletes it. The key's lock
        is held through the deletion, so no enqueue adopts the key meanwhile.
        """
        async with self._jobs.upload_release(job_id=job.id, object_key=job.object_key) as sole:
            if not sole:
                log.info("Another queue job still uses this upload; leaving it to that job")
                return
            await self._runtime.settle_upload(job.object_key, path, succeeded=succeeded)

    def _abandon(self, task: asyncio.Task[Any]) -> None:
        """Cancel *task* without waiting for it to unwind; its outcome is read, so nothing is logged as lost."""
        task.cancel()
        self._hold(task)

    def _hold(self, task: asyncio.Task[Any]) -> None:
        """Keep *task* referenced until it ends, and read its outcome then."""
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)
        task.add_done_callback(_retrieve_exception)

    def _sender(self) -> Any:
        if self._callback_sender is not None:
            return self._callback_sender
        from services.workers.indexing_callback import send_indexing_callback

        return send_indexing_callback


__all__ = ["Heartbeat", "QueueWorker", "new_lease_owner"]
