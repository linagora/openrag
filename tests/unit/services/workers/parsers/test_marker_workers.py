from __future__ import annotations

import asyncio
import concurrent.futures
import itertools
import multiprocessing
import os
import signal
import sys
import threading
import time
from types import SimpleNamespace

import pytest
from core.utils import process_limits
from services.workers.parsers import marker_runtime, marker_workers, pdf_runtime
from services.workers.parsers.fair_slots import FairSlotQueue


def _config(marker_num_gpus: float = 0.25):
    """Build the minimal config shape consumed by Marker GPU selection."""
    return SimpleNamespace(loader=SimpleNamespace(marker_num_gpus=marker_num_gpus))


def test_marker_num_gpus_uses_ray_cluster_resources_when_cuda_is_hidden(monkeypatch):
    """Marker should request GPUs from Ray even when local CUDA is hidden."""
    monkeypatch.setattr(marker_workers.torch.cuda, "is_available", lambda: False)
    monkeypatch.setattr(marker_workers.ray, "cluster_resources", lambda: {"GPU": 1.0})

    assert marker_workers._marker_num_gpus(_config()) == 0.25


# ---------------------------------------------------------------------------
# force_kill_executor — reclaiming a wedged Marker worker (#659)
# ---------------------------------------------------------------------------


_fake_pids = itertools.count(1_000_000)
_fake_procs: dict[int, _FakeProc] = {}


class _FakeProc:
    def __init__(self, kill_error: Exception | None = None) -> None:
        self.pid = next(_fake_pids)
        _fake_procs[self.pid] = self
        self.kill_error = kill_error
        self.exitcode: int | None = None
        self.killed = False
        self.joined = False

    def kill(self) -> None:
        if self.kill_error is not None:
            raise self.kill_error
        self.killed = True

    def join(self, timeout: float | None = None) -> None:
        self.joined = True


class _FakeExecutor:
    def __init__(self, procs: list[_FakeProc]) -> None:
        self._processes = dict(enumerate(procs))
        self.shutdown_kwargs: dict | None = None

    def shutdown(self, wait: bool = True, cancel_futures: bool = False) -> None:
        self.shutdown_kwargs = {"wait": wait, "cancel_futures": cancel_futures}


class _NullLogger:
    def warning(self, *args, **kwargs) -> None:
        pass

    def info(self, *args, **kwargs) -> None:
        pass

    def debug(self, *args, **kwargs) -> None:
        pass

    def exception(self, *args, **kwargs) -> None:
        pass


@pytest.fixture(autouse=True)
def _kill_fakes_by_pid(monkeypatch):
    """force_kill_executor kills by pid; route that to the fake with the pid."""
    real_kill = pdf_runtime.kill_process_group

    def kill(pid: int) -> None:
        if pid in _fake_procs:
            _fake_procs[pid].kill()
        else:
            real_kill(pid)

    monkeypatch.setattr(pdf_runtime, "kill_process_group", kill)


def test_force_kill_executor_kills_every_worker_then_shuts_down():
    procs = [_FakeProc(), _FakeProc(), _FakeProc()]
    executor = _FakeExecutor(procs)

    pdf_runtime.force_kill_executor(executor, _NullLogger())

    # Every worker is SIGKILLed (reclaims the wedged one) and joined...
    assert all(p.killed for p in procs)
    assert all(p.joined for p in procs)
    # ...and the executor is torn down without blocking on the wedged task.
    assert executor.shutdown_kwargs == {"wait": False, "cancel_futures": True}


def test_force_kill_executor_is_noop_for_none():
    # Must not raise when there is no executor yet (e.g. first init).
    pdf_runtime.force_kill_executor(None, _NullLogger())


def test_force_kill_executor_survives_a_kill_error():
    # One unkillable worker must not prevent killing the others or the shutdown.
    boom = _FakeProc(kill_error=OSError("no such process"))
    ok = _FakeProc()
    executor = _FakeExecutor([boom, ok])

    pdf_runtime.force_kill_executor(executor, _NullLogger())

    assert ok.killed
    assert executor.shutdown_kwargs == {"wait": False, "cancel_futures": True}


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="process groups as on the workers")
def test_force_kill_executor_treats_a_crashed_child_as_gone(monkeypatch):
    """A broken pool keeps its crashed child after reaping it, so its pid is
    free: killing it as a live child could hit an unrelated process."""
    killed: list[int] = []
    monkeypatch.setattr(pdf_runtime, "kill_process_group", killed.append)
    executor = concurrent.futures.ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context("fork"))
    with pytest.raises(concurrent.futures.process.BrokenProcessPool):
        executor.submit(os._exit, 9).result(timeout=60)
    crashed = next(iter(executor._processes.values()))
    assert crashed.exitcode == 9

    pdf_runtime.force_kill_executor(executor, _NullLogger())

    assert killed == []


# Kept alive in a pool child, so the processes it started keep running.
_grandchild_pool: concurrent.futures.ProcessPoolExecutor | None = None


def _start_grandchildren(count: int) -> list[int]:
    """Start a pool inside the slot's child, as a library used in a parse could."""
    global _grandchild_pool
    _grandchild_pool = concurrent.futures.ProcessPoolExecutor(
        max_workers=count, mp_context=multiprocessing.get_context("spawn")
    )
    for _ in range(count):
        _grandchild_pool.submit(time.sleep, 600)
    deadline = time.monotonic() + 60
    while len(_grandchild_pool._processes) < count and time.monotonic() < deadline:
        time.sleep(0.05)
    return list(_grandchild_pool._processes)


def _process_group() -> int:
    return os.getpgid(0)


def _running(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as stat:
            return stat.read().rsplit(")", 1)[1].split()[0] != "Z"
    except (FileNotFoundError, ProcessLookupError):
        # Gone before the open, or between the open and the read.
        return False


def _real_slot_executor() -> concurrent.futures.ProcessPoolExecutor:
    """A slot executor with Marker's initializer, minus the models."""
    return concurrent.futures.ProcessPoolExecutor(
        max_workers=1,
        mp_context=multiprocessing.get_context("fork"),
        initializer=marker_workers.MarkerWorker._worker_init,
        initargs=({}, 0, os.getpid()),
    )


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="process groups and /proc as on the workers")
def test_a_slot_child_leads_its_own_process_group():
    executor = _real_slot_executor()
    try:
        child_group = executor.submit(_process_group).result(timeout=60)

        assert child_group == next(iter(executor._processes)) != os.getpgid(0)
    finally:
        executor.shutdown(wait=True)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="process groups and /proc as on the workers")
def test_recycling_a_slot_kills_what_its_child_started():
    """A recycle used to kill the slot's child alone, leaving what it had
    started running inside nothing (#1167)."""
    executor = _real_slot_executor()
    grandchildren = executor.submit(_start_grandchildren, 2).result(timeout=120)
    child = next(iter(executor._processes))
    try:
        pdf_runtime.force_kill_executor(executor, _NullLogger())

        deadline = time.monotonic() + 5
        while any(_running(pid) for pid in [child, *grandchildren]) and time.monotonic() < deadline:
            time.sleep(0.1)
        assert not any(_running(pid) for pid in [child, *grandchildren])
    finally:
        for pid in grandchildren:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


def _initialized_marker_worker(monkeypatch, pdftext_workers: int, log_format: str = "text"):
    """A MarkerWorker through its real __init__, minus the models and pools."""
    import core.config
    import core.utils.logging

    log = _RecordingLogger()
    config = SimpleNamespace(
        loader=SimpleNamespace(marker_max_processes=1, marker_pdftext_workers=pdftext_workers),
        verbose=SimpleNamespace(format=log_format),
    )
    monkeypatch.setattr(core.config, "load_config", lambda: config)
    monkeypatch.setattr(core.utils.logging, "get_logger", lambda: log)
    monkeypatch.setenv("RAY_ADDRESS", "")
    actor_class = marker_workers.MarkerWorker.__ray_metadata__.modified_class
    monkeypatch.setattr(actor_class, "init_resources", lambda self: None)
    worker = actor_class.__new__(actor_class)
    worker.__init__()
    return worker, log


@pytest.mark.parametrize("configured", [1, 4])
def test_marker_runs_pdftext_with_one_worker_whatever_is_configured(monkeypatch, configured):
    """More workers would make pdftext start processes that outlive the slot
    child and each get a full memory ceiling (#1167)."""
    worker, log = _initialized_marker_worker(monkeypatch, configured)

    assert worker.converter_config["pdftext_workers"] == 1
    assert [record for record in log.records if "MARKER_PDFTEXT_WORKERS" in record[1]] == (
        []
        if configured == 1
        else [
            ("warning", "MARKER_PDFTEXT_WORKERS=4 is ignored: Marker runs pdftext with one worker. Remove the setting.")
        ]
    )


@pytest.mark.parametrize(("env", "disabled"), [(None, False), ("", False), ("1", True), ("0", True)])
def test_marker_bars_follow_tqdm_disable(monkeypatch, env, disabled):
    """Surya passes disable= explicitly, which beats TQDM_DISABLE, so the actor
    maps it to Marker's own switch with tqdm's reading: non-empty = off (#1297)."""
    if env is None:
        monkeypatch.delenv("TQDM_DISABLE", raising=False)
    else:
        monkeypatch.setenv("TQDM_DISABLE", env)
    worker, _ = _initialized_marker_worker(monkeypatch, 1)

    assert worker.converter_config["disable_tqdm"] is disabled


def test_marker_bars_are_off_with_json_logs_without_tqdm_disable(monkeypatch):
    """A deployment that sets LOG_FORMAT=json itself, without TQDM_DISABLE,
    still keeps Marker's bars out of the JSON stream (#1297)."""
    monkeypatch.delenv("TQDM_DISABLE", raising=False)
    worker, _ = _initialized_marker_worker(monkeypatch, 1, log_format="json")

    assert worker.converter_config["disable_tqdm"] is True


def test_pdftext_with_one_worker_starts_no_process(monkeypatch, tmp_path):
    """The pin relies on pdftext extracting in-process with one worker, even
    over the 20 pages from which it otherwise starts a pool; a pdftext release
    that changes this fails here."""
    import pdftext.extraction
    import pypdfium2

    built: list[dict] = []

    class _Recording(pdftext.extraction.ProcessPoolExecutor):
        def __init__(self, *args, **kwargs):
            built.append(kwargs)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(pdftext.extraction, "ProcessPoolExecutor", _Recording)
    pdf = pypdfium2.PdfDocument.new()
    for _ in range(40):
        pdf.new_page(200, 200)
    path = tmp_path / "blank.pdf"
    pdf.save(path)
    pdf.close()

    one = pdftext.extraction.dictionary_output(str(path), workers=1)
    assert (len(one), built) == (40, [])
    # The recorder sees a pool when pdftext does build one.
    pdftext.extraction.dictionary_output(str(path), workers=2)
    assert len(built) == 1


# ---------------------------------------------------------------------------
# MarkerWorker.setup_mp(slot, old_executor=...) — per-slot executors (#674, #723)
# ---------------------------------------------------------------------------


def _bare_marker_worker(slots: int = 1):
    """A MarkerWorker instance with __init__ skipped (no real models/pool)."""
    actor_class = marker_workers.MarkerWorker.__ray_metadata__.modified_class
    worker = actor_class.__new__(actor_class)
    worker.logger = _NullLogger()
    worker._workers = slots
    worker.executors = [None] * slots
    worker._executor_locks = [threading.Lock() for _ in range(slots)]
    worker.model_dict = {}
    worker.converter_config = {}
    worker.config = SimpleNamespace(
        loader=SimpleNamespace(
            marker_max_tasks_per_child=1,
            marker_child_timeout=1,
            marker_parse_memory_limit_mb=0,
            marker_max_page_megapixels=0,
        )
    )
    return worker


def _patch_executor_factory(monkeypatch, new_executors: list):
    """Make setup_mp build the given fakes (in order) instead of real pools."""
    monkeypatch.setattr("torch.multiprocessing.get_start_method", lambda allow_none=False: "spawn")
    built_kwargs = []

    def factory(*args, **kwargs):
        built_kwargs.append(kwargs)
        return new_executors.pop(0)

    monkeypatch.setattr("concurrent.futures.ProcessPoolExecutor", factory)
    return built_kwargs


def test_setup_mp_skips_rebuild_when_slot_already_recycled(monkeypatch):
    """If another handler already recycled the slot, a second handler racing on
    the same stale executor must not force-kill the fresh one."""
    worker = _bare_marker_worker()
    stale_executor = _FakeExecutor([_FakeProc()])
    fresh_executor = _FakeExecutor([_FakeProc()])
    worker.executors[0] = fresh_executor  # already rebuilt by the "winning" handler
    built = _patch_executor_factory(monkeypatch, [])

    worker.setup_mp(0, old_executor=stale_executor)

    assert worker.executors[0] is fresh_executor  # left untouched
    assert fresh_executor.shutdown_kwargs is None  # never force-killed
    assert not built  # no executor was rebuilt


def test_setup_mp_rebuilds_when_old_executor_is_still_current(monkeypatch):
    """A timeout handler racing against nothing else must still reclaim the
    wedged worker: kill the slot's executor and build a fresh one."""
    worker = _bare_marker_worker()
    current_executor = _FakeExecutor([_FakeProc()])
    worker.executors[0] = current_executor
    new_executor = _FakeExecutor([])
    _patch_executor_factory(monkeypatch, [new_executor])

    worker.setup_mp(0, old_executor=current_executor)

    assert current_executor.shutdown_kwargs == {"wait": False, "cancel_futures": True}
    assert worker.executors[0] is new_executor


def test_setup_mp_always_rebuilds_when_old_executor_is_none(monkeypatch):
    """Explicit resets (init, MarkerPool recycle/health-check) always rebuild,
    regardless of what's currently installed."""
    worker = _bare_marker_worker()
    current_executor = _FakeExecutor([_FakeProc()])
    worker.executors[0] = current_executor
    new_executor = _FakeExecutor([])
    _patch_executor_factory(monkeypatch, [new_executor])

    worker.setup_mp(0)

    assert current_executor.shutdown_kwargs == {"wait": False, "cancel_futures": True}
    assert worker.executors[0] is new_executor


def test_setup_mp_resets_only_its_own_slot(monkeypatch):
    """Recycling one slot must not kill the child parsing in another slot of
    the same actor — that was the collateral kill of a shared executor."""
    worker = _bare_marker_worker(slots=3)
    slot_procs = [_FakeProc(), _FakeProc(), _FakeProc()]
    slot_executors = [_FakeExecutor([proc]) for proc in slot_procs]
    worker.executors = list(slot_executors)
    new_executor = _FakeExecutor([])
    built = _patch_executor_factory(monkeypatch, [new_executor])

    worker.setup_mp(1)

    assert slot_procs[1].killed
    assert worker.executors[1] is new_executor
    assert not slot_procs[0].killed and not slot_procs[2].killed
    assert worker.executors[0] is slot_executors[0] and worker.executors[2] is slot_executors[2]
    assert built == [
        {
            "max_workers": 1,
            "initializer": worker._worker_init,
            "initargs": ({}, 0, os.getpid()),  # (model_dict, marker_parse_memory_limit_mb, parent_pid)
            "mp_context": built[0]["mp_context"],
            "max_tasks_per_child": 1,
        }
    ]


def test_is_pool_broken_checks_only_the_given_slot():
    worker = _bare_marker_worker(slots=2)
    healthy = _FakeExecutor([])
    broken = _FakeExecutor([])
    broken._broken = "A child process terminated abruptly"
    worker.executors = [healthy, broken]

    assert worker.is_pool_broken(0) is False
    assert worker.is_pool_broken(1) is True


class _TimedOutFuture:
    def result(self, timeout=None):
        from concurrent.futures import TimeoutError as FuturesTimeoutError

        raise FuturesTimeoutError()


class _SubmitExecutor(_FakeExecutor):
    def __init__(self, procs, future) -> None:
        super().__init__(procs)
        self.future = future
        self.submitted = 0

    def submit(self, fn, *args, **kwargs):
        self.submitted += 1
        return self.future


async def test_child_timeout_recycles_only_the_timed_out_slot(monkeypatch):
    """A wedged child (#659) is reclaimed by recycling its own slot; a parse
    running in another slot of the same actor keeps going."""
    worker = _bare_marker_worker(slots=2)
    other_proc, wedged_proc = _FakeProc(), _FakeProc()
    other_executor = _SubmitExecutor([other_proc], future=None)
    wedged_executor = _SubmitExecutor([wedged_proc], future=_TimedOutFuture())
    worker.executors = [other_executor, wedged_executor]
    new_executor = _FakeExecutor([])
    _patch_executor_factory(monkeypatch, [new_executor])

    from concurrent.futures import TimeoutError as FuturesTimeoutError

    try:
        await worker.process_pdf("f.pdf", page_range=[0, 1], slot=1)
    except FuturesTimeoutError:
        pass
    else:
        raise AssertionError("child timeout must propagate")

    assert wedged_executor.submitted == 1 and other_executor.submitted == 0
    assert wedged_proc.killed and worker.executors[1] is new_executor
    assert not other_proc.killed and worker.executors[0] is other_executor


# ---------------------------------------------------------------------------
# MarkerPool._process_chunk — don't release a slot the child still owns (#723)
# ---------------------------------------------------------------------------


def _bare_marker_pool():
    """A MarkerPool instance with __init__ skipped (no real Ray actors)."""
    pool_class = marker_workers.MarkerPool.__ray_metadata__.modified_class
    pool = pool_class.__new__(pool_class)
    pool.logger = _NullLogger()
    pool.config = SimpleNamespace(
        loader=SimpleNamespace(
            marker_max_task_retry=0, marker_retry_base_delay=0.01, marker_max_image_mb_per_document=0
        )
    )
    pool._queue = FairSlotQueue()
    pool._queue.put_nowait("worker-1")
    return pool


class _RecordingActorMethod:
    def __init__(self, calls: list, name: str) -> None:
        self.calls = calls
        self.name = name

    def remote(self, *args, **kwargs):
        self.calls.append((self.name, args, kwargs))
        return f"ref-{self.name}"


def _recording_actor(calls: list):
    return SimpleNamespace(
        is_pool_broken=_RecordingActorMethod(calls, "is_pool_broken"),
        setup_mp=_RecordingActorMethod(calls, "setup_mp"),
        process_pdf=_RecordingActorMethod(calls, "process_pdf"),
    )


async def test_pool_helpers_address_the_slot_not_the_whole_actor(monkeypatch):
    """Every call MarkerPool makes on behalf of a slot must name that slot, so
    a recycle or health check can't reach another slot's executor."""
    pool = _bare_marker_pool()
    pool.config.loader.marker_timeout = 5
    calls = []
    worker = (_recording_actor(calls), 2)

    async def fake_call(future, timeout, task_description="Ray task"):
        return future

    monkeypatch.setattr(marker_workers, "call_ray_actor_with_timeout", fake_call)

    await pool._check_pool_broken(worker)
    await pool._reset_worker_pool(worker)
    await pool._run_chunk(worker, "f.pdf", [0, 1], "[p0-1]")

    assert calls == [
        ("is_pool_broken", (2,), {}),
        ("setup_mp", (2,), {}),
        ("process_pdf", ("f.pdf",), {"page_range": [0, 1], "slot": 2, "extract_images": True}),
    ]


async def test_process_chunk_returns_worker_to_queue_on_success(monkeypatch):
    pool = _bare_marker_pool()
    monkeypatch.setattr(pool, "ensure_worker_pool_healthy", lambda worker: _noop())
    monkeypatch.setattr(
        pool, "_run_chunk", lambda worker, file_path, page_range, label, *, extract_images=True: _return("ok")
    )

    result = await pool._process_chunk("f.pdf", None, "(all pages)")

    assert result == "ok"
    assert pool._queue.qsize() == 1
    assert pool._queue.get_nowait() == "worker-1"


async def test_process_chunk_recycles_before_releasing_on_cancellation(monkeypatch):
    """A cancelled/timed-out chunk must not free its slot until the worker's
    pool has been recycled — otherwise a still-busy worker re-enters rotation."""
    pool = _bare_marker_pool()
    reset_calls = []

    async def fake_reset(worker):
        reset_calls.append(worker)

    async def fake_run_chunk(worker, file_path, page_range, label, *, extract_images=True):
        raise asyncio.CancelledError()

    monkeypatch.setattr(pool, "ensure_worker_pool_healthy", lambda worker: _noop())
    monkeypatch.setattr(pool, "_run_chunk", fake_run_chunk)
    monkeypatch.setattr(pool, "_reset_worker_pool", fake_reset)

    try:
        await pool._process_chunk("f.pdf", None, "(all pages)")
    except asyncio.CancelledError:
        pass

    # The slot is not returned inline...
    assert pool._queue.qsize() == 0

    # ...it only reappears after the background recycle has run.
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    assert reset_calls == ["worker-1"]
    assert pool._queue.qsize() == 1
    assert pool._queue.get_nowait() == "worker-1"


async def test_process_chunk_never_returns_worker_when_recycle_keeps_failing(monkeypatch):
    """If recycling can't be confirmed, the slot must stay dropped rather than
    hand back a worker that might still be running the previous parse."""
    pool = _bare_marker_pool()

    async def fake_run_chunk(worker, file_path, page_range, label, *, extract_images=True):
        raise TimeoutError("parse timed out")

    async def failing_reset(worker):
        raise RuntimeError("actor unavailable")

    monkeypatch.setattr(pool, "ensure_worker_pool_healthy", lambda worker: _noop())
    monkeypatch.setattr(pool, "_run_chunk", fake_run_chunk)
    monkeypatch.setattr(pool, "_reset_worker_pool", failing_reset)

    try:
        await pool._process_chunk("f.pdf", None, "(all pages)")
    except Exception:
        pass

    for _ in range(5):
        await asyncio.sleep(0)

    assert pool._queue.qsize() == 0


@pytest.mark.parametrize("reset_error", [RuntimeError("actor unavailable"), asyncio.CancelledError()])
async def test_recycle_and_release_discards_the_slot_when_recycle_keeps_failing(monkeypatch, reset_error):
    """A dropped slot is discarded, not just forgotten: otherwise its file
    stays charged for it and its next chunks wait behind every other file."""
    pool = _bare_marker_pool()
    owner = object()
    worker = await pool._queue.get(owner)
    discarded = []

    async def failing_reset(worker):
        raise reset_error

    monkeypatch.setattr(pool, "_reset_worker_pool", failing_reset)
    monkeypatch.setattr(marker_workers, "_RECYCLE_CANCEL_RETRY_DELAY", 0)
    monkeypatch.setattr(pool._queue, "discard", discarded.append)

    await pool._recycle_and_release(worker, "(all pages)")

    assert discarded == [worker]
    assert pool._queue.qsize() == 0


async def test_process_chunk_returns_worker_without_recycling_on_ordinary_exception(monkeypatch):
    """A parse error (not a cancel/timeout) means the child already stopped on
    its own, so the slot must go back directly instead of recycling the whole
    actor's pool and killing sibling chunks."""
    pool = _bare_marker_pool()
    reset_calls = []

    async def fake_reset(worker):
        reset_calls.append(worker)

    async def fake_run_chunk(worker, file_path, page_range, label, *, extract_images=True):
        raise RuntimeError("parse error")

    monkeypatch.setattr(pool, "ensure_worker_pool_healthy", lambda worker: _noop())
    monkeypatch.setattr(pool, "_run_chunk", fake_run_chunk)
    monkeypatch.setattr(pool, "_reset_worker_pool", fake_reset)

    try:
        await pool._process_chunk("f.pdf", None, "(all pages)")
    except RuntimeError:
        pass

    assert reset_calls == []
    assert pool._queue.qsize() == 1
    assert pool._queue.get_nowait() == "worker-1"


async def test_recycle_and_release_retries_across_cancellation(monkeypatch):
    """A cancel delivered to the reset call itself (e.g. the same delete that
    is tearing down the chunk) must be retried, not treated as a failed
    recycle that permanently drops the slot."""
    pool = _bare_marker_pool()
    pool._queue = FairSlotQueue()
    monkeypatch.setattr(marker_workers, "_RECYCLE_CANCEL_RETRY_DELAY", 0)
    attempts = []

    async def flaky_reset(worker):
        attempts.append(worker)
        if len(attempts) == 1:
            raise asyncio.CancelledError()

    monkeypatch.setattr(pool, "_reset_worker_pool", flaky_reset)

    await pool._recycle_and_release("worker-1", "(all pages)")

    assert len(attempts) == 2
    assert pool._queue.qsize() == 1
    assert pool._queue.get_nowait() == "worker-1"


async def _noop():
    return None


async def _return(value):
    return value


# ---------------------------------------------------------------------------
# _apply_parse_memory_limit — a hard ceiling on one parse (#997, audit A2)
# ---------------------------------------------------------------------------


def _child_alloc(mib: int) -> str:
    """Allocate ``mib`` MiB in this process; report what happened."""
    try:
        buf = bytearray(mib * 1024 * 1024)
        return f"allocated {len(buf) // (1024 * 1024)}"
    except MemoryError:
        return "MemoryError"


def _in_a_forked_child(fn, *args, timeout: float = 60):
    """Run *fn* in a forked pool child and return its result.

    Not ``with ProcessPoolExecutor(...)``: leaving that block waits for the
    child to exit, and a child forked from this multi-threaded process can
    deadlock on exit on a lock it inherited held (seen in this suite: the run
    hung instead of failing). The child is killed once the answer is in, so
    nothing waits on its exit.
    """
    pool = concurrent.futures.ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context("fork"))
    try:
        return pool.submit(fn, *args).result(timeout=timeout)
    finally:
        for process in list(pool._processes.values()):
            process.kill()
        pool.shutdown(wait=True, cancel_futures=True)


def _vmdata_mib() -> int:
    """This process's current private data size — what RLIMIT_DATA is measured against."""
    with open("/proc/self/status") as status:
        for line in status:
            if line.startswith("VmData:"):
                return int(line.split()[1]) // 1024
    raise RuntimeError("VmData not reported")


def _child_limit_unchanged() -> bool:
    """Is a disabled limit a true no-op?

    The parametrized success case above can only show there is no ceiling *below
    its own size*, and sizing it to prove more means committing that much memory
    in a child on a shared runner. Reading the limit back settles it exactly and
    allocates nothing.
    """
    import resource

    from services.workers.parsers.marker_runtime import _apply_parse_memory_limit

    before = resource.getrlimit(resource.RLIMIT_DATA)
    _apply_parse_memory_limit(0)
    return resource.getrlimit(resource.RLIMIT_DATA) == before


def _child_probe(headroom_mb: int | None, alloc_mib: int) -> str:
    from services.workers.parsers.marker_runtime import _apply_parse_memory_limit

    # The ceiling covers the whole child, not just the parse's own growth, so it
    # has to sit above whatever the process already holds — a forked test child
    # inherits the runner's heap, and a real Marker child holds torch's.
    _apply_parse_memory_limit(0 if headroom_mb is None else _vmdata_mib() + headroom_mb)
    return _child_alloc(alloc_mib)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="RLIMIT_DATA only covers mmap on Linux")
@pytest.mark.parametrize(
    ("headroom_mb", "alloc_mib", "expected"),
    [
        (256, 1024, "MemoryError"),  # over the ceiling -> refused
        (256, 64, "allocated 64"),  # under it -> untouched
        (None, 64, "allocated 64"),  # disabled -> the same allocation is fine
    ],
)
def test_the_limit_actually_bounds_an_allocation_in_a_real_child(headroom_mb, alloc_mib, expected):
    """Run it for real in a forked child.

    Asserting that ``setrlimit`` was *called* would pass just as well with the
    wrong resource — and ``RLIMIT_AS`` is the wrong one here (it also refuses
    file-backed mappings, so Marker's weights and CUDA's device maps would fail).
    Only allocating against the live limit distinguishes them.
    """
    assert _in_a_forked_child(_child_probe, headroom_mb, alloc_mib) == expected


def _child_mmap_probe(headroom_mb: int) -> str:
    """A file-backed mapping far over the ceiling must still be allowed."""
    import mmap
    import tempfile

    from services.workers.parsers.marker_runtime import _apply_parse_memory_limit

    _apply_parse_memory_limit(_vmdata_mib() + headroom_mb)
    with tempfile.NamedTemporaryFile() as fh:
        fh.truncate(2 * 1024 * 1024 * 1024)
        try:
            with mmap.mmap(fh.fileno(), 0, prot=mmap.PROT_READ):
                return "mapped"
        except OSError as exc:
            return f"refused: {exc.errno}"


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="RLIMIT_DATA only covers mmap on Linux")
def test_a_disabled_limit_leaves_the_rlimit_untouched():
    """0 must not lower the ceiling at all, not merely leave room for the test's
    own allocation."""
    assert _in_a_forked_child(_child_limit_unchanged) is True


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="RLIMIT_DATA only covers mmap on Linux")
def test_a_file_backed_mapping_is_not_counted_against_the_limit():
    """Mutation guard for the choice of resource: with ``RLIMIT_AS`` this returns
    ``refused: 12``, which is Marker failing to load its model weights."""
    assert _in_a_forked_child(_child_mmap_probe, 256) == "mapped"


def test_a_refused_setrlimit_does_not_stop_the_worker_starting(monkeypatch):
    """Best-effort: a platform that refuses the call must still yield a worker."""
    resource = pytest.importorskip("resource", reason="Unix-only; the missing case is covered below")

    def _boom(*_args, **_kwargs):
        raise OSError("not supported here")

    monkeypatch.setattr(resource, "setrlimit", _boom)
    monkeypatch.setattr(process_limits, "logger", _NullLogger())

    marker_runtime._apply_parse_memory_limit(256)  # must not raise


def test_a_missing_resource_module_does_not_stop_the_worker_starting(monkeypatch):
    """The case the import placement exists for — and it cannot import the module
    it is proving absent, which is why it is separate from the test above.

    ``resource`` is Unix-only. At module scope its absence would raise before any
    handler could run and the worker would not start at all; inside the function
    it degrades to a worker with no ceiling, which is the intended behaviour.
    """
    monkeypatch.setitem(sys.modules, "resource", None)  # import raises ImportError
    monkeypatch.setattr(process_limits, "logger", _NullLogger())

    marker_runtime._apply_parse_memory_limit(256)  # must not raise


# ---------------------------------------------------------------------------
# MemoryError is the one failure that leaves the child alive (#997 review)
# ---------------------------------------------------------------------------


async def test_process_chunk_recycles_the_slot_after_a_memory_error(monkeypatch):
    """The parse ceiling raises *in* the child instead of killing it, and freeing
    the objects need not bring ``VmData`` back below the limit. Returning that
    slot to the pool hands the next chunk a child that fails for a reason that is
    not its own, so a MemoryError must recycle like a timeout does."""
    pool = _bare_marker_pool()
    reset_calls = []

    async def fake_reset(worker):
        reset_calls.append(worker)

    async def fake_run_chunk(worker, file_path, page_range, label, *, extract_images=True):
        raise _as_production_raises_it()

    monkeypatch.setattr(pool, "ensure_worker_pool_healthy", lambda worker: _noop())
    monkeypatch.setattr(pool, "_run_chunk", fake_run_chunk)
    monkeypatch.setattr(pool, "_reset_worker_pool", fake_reset)

    with pytest.raises(MemoryError):
        await pool._process_chunk("f.pdf", None, "(all pages)")

    await asyncio.sleep(0)  # let the recycle task created in `finally` start
    await asyncio.sleep(0)
    assert reset_calls, "a MemoryError left the child alive but the slot was not recycled"


async def test_process_chunk_does_not_retry_a_memory_error(monkeypatch):
    """A chunk over the ceiling is over it again every time: retrying costs
    ~4x the parse plus backoff and ends with the same error.

    The pool is given a real retry budget on purpose — ``_bare_marker_pool``
    defaults to ``marker_max_task_retry=0``, where one attempt happens whether
    or not the fix is present and the assertion below proves nothing.
    """
    pool = _bare_marker_pool()
    pool.config.loader.marker_max_task_retry = 3
    attempts = []

    async def fake_run_chunk(worker, file_path, page_range, label, *, extract_images=True):
        attempts.append(1)
        raise _as_production_raises_it()

    monkeypatch.setattr(pool, "ensure_worker_pool_healthy", lambda worker: _noop())
    monkeypatch.setattr(pool, "_run_chunk", fake_run_chunk)
    monkeypatch.setattr(pool, "_reset_worker_pool", lambda worker: _noop())

    with pytest.raises(MemoryError):
        await pool._process_chunk("f.pdf", None, "(all pages)")

    assert len(attempts) == 1, f"MemoryError was retried {len(attempts)} times"


def _as_production_raises_it() -> RuntimeError:
    """Build the exception `_process_chunk` actually sees for a child OOM.

    The child raises MemoryError; Ray hands it back as RayTaskError(MemoryError);
    `call_ray_actor_with_timeout` re-raises *that* as RuntimeError with the Ray
    error only as `__cause__`. Tests that raise MemoryError directly skip the two
    conversions that decide whether the fix works at all.
    """
    from ray.exceptions import RayTaskError
    from services.workers.ray_utils import _task_failed

    try:
        raise MemoryError("parse ceiling")
    except MemoryError as exc:
        ray_error = RayTaskError("t", "traceback", exc).as_instanceof_cause()
    produced = _task_failed("MarkerPool PDF (all pages) (f.pdf)", ray_error)
    produced.__cause__ = ray_error
    return produced


async def test_call_ray_actor_with_timeout_really_converts_to_runtimeerror():
    """The premise of `_as_production_raises_it`. If this ever stops holding —
    say the wrapper starts re-raising the original type — the helper above is
    testing a path that no longer exists, and both guards would go untested
    while staying green."""
    from ray.exceptions import RayTaskError
    from services.workers.ray_utils import _task_failed, call_ray_actor_with_timeout

    ray_error = RayTaskError("t", "traceback", MemoryError("parse ceiling")).as_instanceof_cause()

    async def remote():
        raise ray_error

    with pytest.raises(RuntimeError) as raised:
        await call_ray_actor_with_timeout(asyncio.create_task(remote()), 1, "MarkerPool PDF (all pages) (f.pdf)")

    assert type(raised.value) is RuntimeError
    assert raised.value.__cause__ is ray_error
    assert str(raised.value) == str(_task_failed("MarkerPool PDF (all pages) (f.pdf)", ray_error))


def test_caused_by_finds_the_memory_error_through_the_ray_wrapper():
    """`isinstance(exc, MemoryError)` is False for what production raises; the
    whole fix depends on looking through `__cause__`."""
    from services.workers.ray_utils import caused_by

    produced = _as_production_raises_it()

    assert not isinstance(produced, MemoryError), "premise changed: it is a plain RuntimeError"
    assert caused_by(produced, MemoryError)


def test_caused_by_survives_a_chained_cycle():
    """An explicitly chained cycle must not spin forever."""
    from services.workers.ray_utils import caused_by

    a, b = RuntimeError("a"), RuntimeError("b")
    a.__cause__ = b
    b.__cause__ = a

    assert caused_by(a, MemoryError) is False


async def test_an_ordinary_error_still_uses_the_retry_budget(monkeypatch):
    """Control for the test above: with the same retry budget, a non-ceiling
    failure is retried. Without this, a broken `no_retry` that swallowed every
    retry would look identical to the fix working."""
    pool = _bare_marker_pool()
    pool.config.loader.marker_max_task_retry = 3
    attempts = []

    async def fake_run_chunk(worker, file_path, page_range, label, *, extract_images=True):
        attempts.append(1)
        raise RuntimeError("parse error")

    monkeypatch.setattr(pool, "ensure_worker_pool_healthy", lambda worker: _noop())
    monkeypatch.setattr(pool, "_run_chunk", fake_run_chunk)
    monkeypatch.setattr(pool, "_reset_worker_pool", lambda worker: _noop())

    with pytest.raises(RuntimeError):
        await pool._process_chunk("f.pdf", None, "(all pages)")

    assert len(attempts) == 4, f"expected 1 try + 3 retries, got {len(attempts)}"


# ---------------------------------------------------------------------------
# The ceiling reports itself: a bad value must not be silent (#997 review)
# ---------------------------------------------------------------------------


class _RecordingLogger:
    def __init__(self) -> None:
        self.records: list[tuple[str, str]] = []

    def _log(self, level):
        def record(message):
            self.records.append((level, str(message)))

        return record

    def __getattr__(self, name):
        return self._log(name)

    def levels(self):
        return [level for level, _ in self.records]


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="/proc/self/status is Linux-only")
@pytest.mark.parametrize(
    ("headroom_mb", "expected"),
    [
        (-64, "error"),  # at or below the baseline: every parse fails
        (32, "warning"),  # technically above it, with no room to work
        (4096, "info"),  # comfortable
    ],
)
def test_the_limit_reports_how_it_compares_to_the_child_baseline(monkeypatch, headroom_mb, expected):
    """An operator who picks a value below the child's baseline gets 100% Marker
    failures. The only thing standing between them and a silent outage is this
    log line, so its level has to follow the headroom."""
    recorder = _RecordingLogger()
    monkeypatch.setattr(process_limits, "logger", recorder)
    monkeypatch.setattr(process_limits, "child_vmdata_mb", lambda: 1000)

    import resource as real_resource

    monkeypatch.setattr(real_resource, "setrlimit", lambda *a: None)
    monkeypatch.setattr(real_resource, "getrlimit", lambda _w: (real_resource.RLIM_INFINITY,) * 2)

    marker_runtime._apply_parse_memory_limit(1000 + headroom_mb)

    assert expected in recorder.levels(), f"headroom {headroom_mb} MiB logged {recorder.levels()}"


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="/proc/self/status is Linux-only")
def test_child_vmdata_is_readable_and_positive():
    """The baseline the log line reports has to be a real measurement."""
    assert (process_limits.child_vmdata_mb() or 0) > 0


# ---------------------------------------------------------------------------
# Torch's allocator fails as RuntimeError, and only the top-level type crosses
# the process pool (#997 review)
# ---------------------------------------------------------------------------


class _TorchOverTheCeiling:
    """Stands in for ``PdfConverter``: the parse allocates a tensor, as Marker's do."""

    def __init__(self, artifact_dict=None, config=None):
        pass

    def __call__(self, file_path):
        import torch

        return torch.empty(1024 * 1024 * 1024, dtype=torch.uint8)  # 1 GiB, over a 256 MiB ceiling


class _WrapsAMemoryError:
    def __init__(self, artifact_dict=None, config=None):
        pass

    def __call__(self, file_path):
        try:
            raise MemoryError("inner")
        except MemoryError as exc:
            raise ValueError("a library wrapped it") from exc


def _child_parse(headroom_mb: int) -> str:
    """Run the real ``_process_pdf`` under a real ceiling, in this (forked) child,
    set up by the real pool initializer as production does."""
    from services.workers.parsers import marker_workers as mw

    mw.MarkerWorker._worker_init({}, _vmdata_mib() + headroom_mb)
    mw.MarkerWorker._process_pdf("f.pdf", {})
    return "parsed"


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="RLIMIT_DATA only covers mmap on Linux")
@pytest.mark.parametrize("converter", [_TorchOverTheCeiling, _WrapsAMemoryError])
def test_a_ceiling_failure_reaches_the_parent_as_memory_error(monkeypatch, converter):
    """The production path end to end, up to the pool: a real allocation under a
    real ``RLIMIT_DATA`` in a real child, back through ``concurrent.futures``.

    Torch raises ``RuntimeError`` here, not ``MemoryError``, and the pool keeps
    only the top-level type — so without the conversion in the child the parent
    sees ``RuntimeError`` (or the wrapper's ``ValueError``) and neither the
    recycle nor ``no_retry`` fires. From ``MemoryError`` onwards, the Ray wrapping
    is pinned by ``_as_production_raises_it``.
    """
    monkeypatch.setattr(marker_runtime, "PdfConverter", converter)  # inherited by the fork
    # On a GPU host the forked child cannot touch CUDA, so the cleanup in
    # _process_pdf's `finally` would raise and replace the MemoryError.
    # Production starts these children with spawn, where that doesn't happen.
    monkeypatch.setattr(marker_workers.torch.cuda, "is_available", lambda: False)
    with pytest.raises(MemoryError):
        _in_a_forked_child(_child_parse, 256, timeout=120)


def test_the_real_torch_allocator_error_is_recognised():
    """Pins the message the conversion matches on to the torch actually installed,
    so an upgrade that rewords it fails here rather than silently disabling the
    guard. Needs no ceiling: an impossible size fails the same allocator."""
    import torch

    with pytest.raises(RuntimeError) as caught:
        torch.empty(2**62, dtype=torch.uint8)

    assert not isinstance(caught.value, MemoryError), "premise changed: torch now raises MemoryError itself"
    assert isinstance(pdf_runtime.as_parse_memory_error(caught.value), MemoryError)


@pytest.mark.parametrize(
    "exc",
    [
        pytest.param(RuntimeError("some other failure"), id="ordinary-runtime-error"),
        pytest.param(ValueError("bad pdf"), id="unrelated"),
    ],
)
def test_other_failures_are_not_turned_into_memory_errors(exc):
    """Control: converting too much would stop ordinary errors being retried."""
    assert pdf_runtime.as_parse_memory_error(exc) is None


def test_a_gpu_out_of_memory_is_not_mistaken_for_the_ceiling():
    """``torch.OutOfMemoryError`` is a ``RuntimeError`` too, but device memory is
    not what ``RLIMIT_DATA`` bounds, so the conversion must leave it alone."""
    import torch

    gpu_oom = torch.OutOfMemoryError("CUDA out of memory. Tried to allocate 2.00 GiB")

    assert isinstance(gpu_oom, RuntimeError)
    assert pdf_runtime.as_parse_memory_error(gpu_oom) is None


# ---------------------------------------------------------------------------
# A limit that cannot work is not applied, and nothing logs after it (#997 review)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="/proc/self/status is Linux-only")
@pytest.mark.parametrize(("headroom_mb", "applied"), [(-64, False), (0, False), (32, True), (4096, True)])
def test_a_limit_at_or_below_the_baseline_is_not_applied(monkeypatch, headroom_mb, applied):
    """Applied, it would fail every parse and — with the recycle on MemoryError —
    respawn the child for every chunk. The thin-headroom case stays applied."""
    monkeypatch.setattr(process_limits, "logger", _RecordingLogger())
    monkeypatch.setattr(process_limits, "child_vmdata_mb", lambda: 1000)

    import resource as real_resource

    calls = []
    monkeypatch.setattr(real_resource, "setrlimit", lambda *a: calls.append(a))
    monkeypatch.setattr(real_resource, "getrlimit", lambda _w: (real_resource.RLIM_INFINITY,) * 2)

    marker_runtime._apply_parse_memory_limit(1000 + headroom_mb)

    assert bool(calls) is applied, f"headroom {headroom_mb} MiB: setrlimit called={bool(calls)}"


def test_worker_init_logs_before_it_applies_the_limit(monkeypatch):
    """Under a tight ceiling the log call's own allocation could raise, and the
    pool initializer has no handler — so nothing may log after the limit."""
    from services.workers.parsers import marker_workers as mw

    order = []
    monkeypatch.setattr(marker_runtime, "logger", SimpleNamespace(debug=lambda *a, **k: order.append("log")))
    monkeypatch.setattr(marker_runtime, "_apply_parse_memory_limit", lambda _mb: order.append("limit"))

    mw.MarkerWorker._worker_init({}, 2048)

    assert order == ["log", "limit"]


def _across_an_actor_boundary(exc: BaseException, description: str) -> RuntimeError:
    """What a caller of `call_ray_actor_with_timeout` gets when the actor raised *exc*.

    Ray pickles the actor's exception, and pickling keeps the type but drops
    `__cause__`; the wrapper then re-raises a RuntimeError with the Ray error as
    its cause. Applied to the pool's exception, this is what `MarkerLoader` sees.
    """
    import pickle

    from ray.exceptions import RayTaskError
    from services.workers.ray_utils import _task_failed

    ray_error = RayTaskError("t", "traceback", pickle.loads(pickle.dumps(exc))).as_instanceof_cause()
    produced = _task_failed(description, ray_error)
    produced.__cause__ = ray_error
    return produced


async def _pool_failure(monkeypatch, child_failure: BaseException) -> BaseException:
    """Run the real `_process_chunk` over a child failure; return what the pool raises."""
    pool = _bare_marker_pool()

    async def fake_run_chunk(worker, file_path, page_range, label, *, extract_images=True):
        raise child_failure

    monkeypatch.setattr(pool, "ensure_worker_pool_healthy", lambda worker: _noop())
    monkeypatch.setattr(pool, "_run_chunk", fake_run_chunk)
    monkeypatch.setattr(pool, "_reset_worker_pool", lambda worker: _noop())

    with pytest.raises(Exception) as raised:
        await pool._process_chunk("f.pdf", [10, 11], "[p10-11]")
    await asyncio.sleep(0)  # let the recycle task created in `finally` run
    return raised.value


def _loader_raising(monkeypatch, exc: BaseException, limit_mb: int):
    """A `MarkerLoader` whose pool call fails with *exc*."""

    async def fake_call(future, timeout, task_description):
        raise exc

    monkeypatch.setattr(marker_workers, "call_ray_actor_with_timeout", fake_call)
    config = SimpleNamespace(loader=SimpleNamespace(marker_timeout=60, marker_parse_memory_limit_mb=limit_mb))
    conversion = marker_workers.RayMarkerConversion.__new__(marker_workers.RayMarkerConversion)
    conversion.config = config
    conversion._pool = lambda: SimpleNamespace(convert_pdf=SimpleNamespace(remote=lambda path, **_kwargs: None))
    loader = marker_workers.MarkerLoader.__new__(marker_workers.MarkerLoader)
    loader.config = config
    loader._conversion = conversion
    return loader


def test_an_actor_boundary_drops_the_cause_but_keeps_the_type():
    """The premise of the two tests below. A RuntimeError caused by a MemoryError
    arrives one hop later with no MemoryError left to find — which is why the
    pool must raise the type itself."""
    from services.workers.ray_utils import caused_by

    caused = RuntimeError("MarkerPool PDF [p10-11] failed")
    caused.__cause__ = MemoryError("ceiling")

    assert not caused_by(_across_an_actor_boundary(caused, "MarkerLoader PDF loading"), MemoryError)
    assert caused_by(_across_an_actor_boundary(MemoryError("ceiling"), "MarkerLoader PDF loading"), MemoryError)


async def test_a_ceiling_failure_reaches_the_task_reason_through_both_hops(monkeypatch):
    """Child -> pool -> loader, each hop as Ray delivers it. With only the loader
    looking for the MemoryError, the reason stayed "RuntimeError: MarkerLoader PDF
    loading (...) failed" — the text a corrupt PDF gets too — measured on an L4
    with a 1418 MiB limit, while a one-hop test of the loader passed."""
    from core.utils.error_summary import failure_reason_from_exception

    pool_raised = await _pool_failure(monkeypatch, _as_production_raises_it())
    assert isinstance(pool_raised, MemoryError), "the pool must raise the type that survives the next hop"

    loader = _loader_raising(monkeypatch, _across_an_actor_boundary(pool_raised, "MarkerLoader PDF loading"), 1418)
    with pytest.raises(MemoryError) as raised:
        await loader._convert_pdf("/tmp/doc.pdf")

    reason = failure_reason_from_exception(raised.value)
    assert reason.startswith("MemoryError: Marker ran out of memory")
    assert "MARKER_PARSE_MEMORY_LIMIT_MB=1418 MiB" in reason
    assert raised.value.__cause__ is not None, "the remote traceback must stay on the chain"


async def test_a_memory_error_without_a_ceiling_does_not_name_the_setting(monkeypatch):
    pool_raised = await _pool_failure(monkeypatch, _as_production_raises_it())
    loader = _loader_raising(monkeypatch, _across_an_actor_boundary(pool_raised, "MarkerLoader PDF loading"), 0)

    with pytest.raises(MemoryError, match=r"^Marker ran out of memory parsing this PDF\.$"):
        await loader._convert_pdf("/tmp/doc.pdf")


async def test_other_failures_cross_both_hops_unchanged(monkeypatch):
    child_failure = RuntimeError("MarkerPool PDF [p10-11] failed")
    child_failure.__cause__ = ValueError("not a PDF")

    pool_raised = await _pool_failure(monkeypatch, child_failure)
    assert pool_raised is child_failure

    produced = _across_an_actor_boundary(pool_raised, "MarkerLoader PDF loading")
    loader = _loader_raising(monkeypatch, produced, 1418)
    with pytest.raises(RuntimeError) as raised:
        await loader._convert_pdf("/tmp/doc.pdf")

    assert raised.value is produced


# ---------------------------------------------------------------------------
# MarkerLoader.parse keeps the event loop free while building image blocks
# ---------------------------------------------------------------------------


async def test_parse_splits_the_pages_off_the_event_loop(monkeypatch):
    """Post-processing a long PDF must not starve other coroutines (worker lease
    renewals) running on the same loop."""
    from core.models.document import Document, DocumentType

    loader = marker_workers.MarkerLoader.__new__(marker_workers.MarkerLoader)
    loader.config = SimpleNamespace(loader=SimpleNamespace(marker_max_image_mb_per_document=0))

    ticks = 0
    # Ticks seen when the split starts and ends: only that span counts, not the
    # temporary-file write around the dispatch.
    window: list[int] = []

    async def _fake_dispatch(path, *, extract_images=True):
        return "<page1>{1}[PAGE_SEP]text", {"_page_1_Picture_0.png": object()}

    def _slow_split(markdown):
        window.append(ticks)
        time.sleep(0.5)
        window.append(ticks)
        return [(1, "text")]

    monkeypatch.setattr(loader, "_dispatch", _fake_dispatch)
    monkeypatch.setattr(loader, "_split_pages", _slow_split)

    document = Document(id="d", filename="f.pdf", content_type=DocumentType.PDF, raw_bytes=b"%PDF")

    async def _ticker():
        nonlocal ticks
        while True:
            await asyncio.sleep(0.01)
            ticks += 1

    task = asyncio.create_task(_ticker())
    try:
        await loader.parse(document)
    finally:
        task.cancel()

    during_split = window[1] - window[0]
    assert during_split >= 20, f"event loop was blocked while splitting the pages (ticks={during_split})"


async def test_parse_takes_decoded_figures_from_an_older_pool(monkeypatch):
    """A pool from before #1533 sends the figures decoded: they stay decoded for
    the caption stage to encode if it runs."""
    from core.models.document import Document, DocumentType

    loader = marker_workers.MarkerLoader.__new__(marker_workers.MarkerLoader)
    loader.config = SimpleNamespace(loader=SimpleNamespace(marker_max_image_mb_per_document=0))
    # Not images at all: encoding either of them would fail and drop its block.
    figures = {"_page_0_Picture_0.png": object(), "_page_2_Figure_1.jpeg": object()}

    async def _fake_dispatch(path, *, extract_images=True):
        return "<page1>{1}[PAGE_SEP]text", figures

    monkeypatch.setattr(loader, "_dispatch", _fake_dispatch)

    document = Document(id="d", filename="f.pdf", content_type=DocumentType.PDF, raw_bytes=b"%PDF")
    parsed = await loader.parse(document)

    assert [image.pil_image for image in parsed.images] == list(figures.values())
    assert all(image.image_bytes == b"" for image in parsed.images)
    assert [image.metadata["markdown_ref"] for image in parsed.images] == [f"![]({key})" for key in figures]
    assert [image.page_number for image in parsed.images] == [1, 3]


def test_a_page_separator_too_long_to_be_a_page_stays_text():
    """int() refuses more than 4,300 digits, and the PDF's own text can hold the
    separator's shape: such a number used to fail the file."""
    forged = "{" + "9" * 5_000 + "}[PAGE_SEP]"
    pages = marker_workers.MarkerLoader._split_pages(
        "[PAGE_SEP]one " + forged + " still one{1}[PAGE_SEP]two{2}[PAGE_SEP]"
    )

    assert [page for page, _ in pages] == [1, 2]
    assert forged in pages[0][1]


def test_a_page_separator_has_at_most_nine_digits():
    pages = marker_workers.MarkerLoader._split_pages("[PAGE_SEP]a{999999999}[PAGE_SEP]b{1000000000}[PAGE_SEP]")

    assert [page for page, _ in pages] == [999_999_999, 1_000_000_000]
    assert "{1000000000}[PAGE_SEP]" in pages[1][1]


# ---------------------------------------------------------------------------
# #1533: no image nobody captions, images encoded in the child, bounded renders
# ---------------------------------------------------------------------------


def _pdf_with_pages(path, sizes):
    """A real PDF whose pages have the given (width, height) boxes, in points."""
    import pypdfium2

    pdf = pypdfium2.PdfDocument.new()
    try:
        for width, height in sizes:
            pdf.new_page(width, height)
        pdf.save(str(path))
    finally:
        pdf.close()
    return str(path)


A4 = (595, 842)
# A 300-dpi A4 scan whose page box says one point per pixel: 34 x 48 inches.
SCAN_AT_ONE_POINT_PER_PIXEL = (2480, 3508)


def test_render_dpi_override_leaves_a_chunk_of_ordinary_pages_alone(tmp_path):
    path = _pdf_with_pages(tmp_path / "a.pdf", [A4, SCAN_AT_ONE_POINT_PER_PIXEL])

    assert marker_runtime._render_dpi_override(path, [0], 16.0) == {}


@pytest.mark.parametrize("page_range", [[1], None])
def test_render_dpi_override_brings_the_largest_page_of_the_chunk_under_the_cap(tmp_path, page_range):
    path = _pdf_with_pages(tmp_path / "a.pdf", [A4, SCAN_AT_ONE_POINT_PER_PIXEL])
    width, height = SCAN_AT_ONE_POINT_PER_PIXEL

    override = marker_runtime._render_dpi_override(path, page_range, 16.0)

    def pixels(dpi):
        return (width * dpi / 72) * (height * dpi / 72)

    high = override["highres_image_dpi"]
    assert pixels(192) > 16e6, "guard: the page must be over the cap at Marker's own dpi"
    assert pixels(high) <= 16e6 < pixels(high + 1), "the cap is reached, not undershot"
    assert override["lowres_image_dpi"] == round(high * 96 / 192), "both renders keep Marker's ratio"


def test_render_dpi_override_is_off_at_zero(tmp_path):
    path = _pdf_with_pages(tmp_path / "a.pdf", [SCAN_AT_ONE_POINT_PER_PIXEL])

    assert marker_runtime._render_dpi_override(path, None, 0) == {}


def test_render_dpi_override_never_goes_below_72_dpi(tmp_path):
    # 5000 x 5000 points is 25 MP even at 72 dpi: the cap cannot be met at a
    # readable dpi, so the page renders above it rather than at, say, 57 dpi.
    path = _pdf_with_pages(tmp_path / "a.pdf", [(5000, 5000)])

    override = marker_runtime._render_dpi_override(path, None, 16.0)

    assert override == {"highres_image_dpi": 72, "lowres_image_dpi": 36}


def test_render_dpi_override_leaves_an_unreadable_pdf_to_marker(tmp_path):
    path = tmp_path / "a.pdf"
    path.write_bytes(b"not a pdf at all")

    assert marker_runtime._render_dpi_override(str(path), None, 16.0) == {}


def test_encode_images_sends_png_and_lets_go_of_each_decoded_image():
    from io import BytesIO

    from PIL import Image

    unreadable = object()
    images = {"_page_0_Picture_0.jpeg": Image.new("RGB", (4, 3)), "_page_1_Figure_1.jpeg": unreadable}

    encoded = marker_runtime._encode_images(images)

    assert images == {}, "each decoded image is dropped as it is encoded"
    with Image.open(BytesIO(encoded["_page_0_Picture_0.jpeg"])) as png:
        assert (png.format, png.size) == ("PNG", (4, 3))
    assert encoded["_page_1_Figure_1.jpeg"] is unreadable, "a figure that can't be encoded goes on decoded"


def test_encode_images_is_lossless_at_the_fast_level_and_keeps_the_order():
    from io import BytesIO

    from PIL import Image

    noise = Image.frombytes("RGB", (64, 48), os.urandom(64 * 48 * 3))
    keys = [f"_page_{i}_Picture_0.jpeg" for i in range(6)]
    images = {key: noise.copy() for key in keys}

    encoded = marker_runtime._encode_images(images)

    assert list(encoded) == keys
    for png_bytes in encoded.values():
        with Image.open(BytesIO(png_bytes)) as png:
            assert png.tobytes() == noise.tobytes()


def test_encode_images_encodes_at_the_fast_level_on_several_threads(monkeypatch):
    from core.indexing import image_preprocessor

    # Two encodings that each wait for the other: one at a time, the barrier times out.
    both_running = threading.Barrier(2, timeout=5)
    levels = []

    def encode(image, *, compress_level):
        levels.append(compress_level)
        both_running.wait()
        return b"png"

    monkeypatch.setattr(image_preprocessor, "pil_to_png_bytes", encode)

    encoded = marker_runtime._encode_images({"a": object(), "b": object()})

    assert encoded == {"a": b"png", "b": b"png"}
    assert levels == [marker_runtime._PNG_COMPRESS_LEVEL] * 2
    assert marker_runtime._PNG_COMPRESS_LEVEL == 1


def test_encode_images_lets_a_memory_error_fail_the_chunk(monkeypatch):
    from core.indexing import image_preprocessor

    def encode(image, *, compress_level):
        raise MemoryError

    monkeypatch.setattr(image_preprocessor, "pil_to_png_bytes", encode)

    with pytest.raises(MemoryError):
        marker_runtime._encode_images({"a": object(), "b": object()})


def test_encode_images_of_a_chunk_without_images_starts_no_thread():
    before = threading.active_count()

    assert marker_runtime._encode_images({}) == {}
    assert threading.active_count() == before


def test_the_child_renders_oversized_pages_lower_and_sends_png(monkeypatch, tmp_path):
    from PIL import Image

    path = _pdf_with_pages(tmp_path / "a.pdf", [SCAN_AT_ONE_POINT_PER_PIXEL])
    seen_config = {}

    class FakeConverter:
        def __init__(self, artifact_dict, config):
            seen_config.update(config)

        def __call__(self, file_path):
            return SimpleNamespace(markdown="md", images={"_page_0_Picture_0.jpeg": Image.new("RGB", (2, 2))})

    monkeypatch.setattr(marker_runtime, "PdfConverter", FakeConverter)
    monkeypatch.setattr(marker_runtime, "worker_model_dict", {}, raising=False)

    markdown, images = marker_workers.MarkerWorker._process_pdf(path, {"page_range": [0], "extract_images": True}, 16.0)

    assert markdown == "md"
    assert isinstance(images["_page_0_Picture_0.jpeg"], bytes)
    assert seen_config["highres_image_dpi"] < 192
    assert seen_config["extract_images"] is True


@pytest.mark.parametrize("extract_images", [True, False])
async def test_the_worker_hands_the_image_hint_to_marker(extract_images):
    worker = _bare_marker_worker()
    submitted = []

    class RecordingExecutor:
        def submit(self, fn, *args):
            submitted.append(args)
            future = concurrent.futures.Future()
            future.set_result(("md", {}))
            return future

    worker.executors = [RecordingExecutor()]

    assert await worker.process_pdf("f.pdf", [0, 1], slot=0, extract_images=extract_images) == ("md", {})
    file_path, converter_config, max_page_megapixels = submitted[0]
    assert converter_config["extract_images"] is extract_images
    assert converter_config["page_range"] == [0, 1]
    assert worker.converter_config == {}, "the shared config is copied, never changed"


async def test_convert_pdf_hands_the_image_hint_to_every_chunk(monkeypatch):
    pool = _bare_marker_pool()
    pool.config.loader.marker_chunk_size = 10
    monkeypatch.setattr(pool, "_get_page_count", lambda _path: 25)
    seen = []

    async def fake_process_chunk(file_path, page_range, label, *, extract_images=True, owner=None):
        seen.append(extract_images)
        return f"md{page_range[0]}", {}

    monkeypatch.setattr(pool, "_process_chunk", fake_process_chunk)

    assert (await pool.convert_pdf("f.pdf", extract_images=False))[0] == "md0\n\nmd10\n\nmd20"
    assert seen == [False, False, False]

    seen.clear()
    await pool.process_pdf("f.pdf")
    assert seen == [True, True, True], "process_pdf, the older loaders' call, still extracts"


class _RecordingHandle:
    """A Ray actor handle with only the methods its actor class defines."""

    def __init__(self, methods):
        self.calls = []
        for name in methods:
            setattr(self, name, SimpleNamespace(remote=self._recorder(name)))

    def _recorder(self, name):
        def remote(*args, **kwargs):
            self.calls.append((name, args, kwargs))
            return _return(("md", {}))

        return remote


def _loader_on(monkeypatch, handle):
    config = SimpleNamespace(loader=SimpleNamespace(marker_timeout=60, marker_parse_memory_limit_mb=0))
    conversion = marker_workers.RayMarkerConversion.__new__(marker_workers.RayMarkerConversion)
    conversion.config = config
    monkeypatch.setattr(conversion, "_pool", lambda: handle)
    loader = marker_workers.MarkerLoader.__new__(marker_workers.MarkerLoader)
    loader.config = config
    loader._conversion = conversion

    async def await_ref(ref, **_kwargs):
        return await ref

    monkeypatch.setattr(marker_workers, "call_ray_actor_with_timeout", await_ref)
    return loader


async def test_the_loader_asks_a_current_pool_for_images_only_when_wanted(monkeypatch):
    handle = _RecordingHandle(["process_pdf", "convert_pdf"])
    loader = _loader_on(monkeypatch, handle)

    await loader._convert_pdf("f.pdf", extract_images=False)

    assert handle.calls == [("convert_pdf", ("f.pdf",), {"extract_images": False})]


async def test_parse_hands_the_documents_image_hint_to_the_pool(monkeypatch):
    from core.models.document import Document, DocumentType

    loader = marker_workers.MarkerLoader.__new__(marker_workers.MarkerLoader)
    loader.config = SimpleNamespace(loader=SimpleNamespace(marker_max_image_mb_per_document=0))
    seen = []

    async def _fake_dispatch(path, *, extract_images=True):
        seen.append(extract_images)
        return "<page1>{1}[PAGE_SEP]text", {}

    monkeypatch.setattr(loader, "_dispatch", _fake_dispatch)

    await loader.parse(
        Document(id="d", filename="f.pdf", content_type=DocumentType.PDF, raw_bytes=b"%PDF", extract_images=False)
    )

    assert seen == [False]


async def test_parse_hands_encoded_figures_over_as_bytes(monkeypatch):
    from core.models.document import Document, DocumentType

    loader = marker_workers.MarkerLoader.__new__(marker_workers.MarkerLoader)
    loader.config = SimpleNamespace(loader=SimpleNamespace(marker_max_image_mb_per_document=0))
    figures = {"_page_0_Picture_0.jpeg": b"\x89PNG-one", "_page_2_Figure_1.jpeg": b"\x89PNG-two"}

    async def _fake_dispatch(path, *, extract_images=True):
        return "<page1>{1}[PAGE_SEP]text", figures

    monkeypatch.setattr(loader, "_dispatch", _fake_dispatch)

    parsed = await loader.parse(Document(id="d", filename="f.pdf", content_type=DocumentType.PDF, raw_bytes=b"%PDF"))

    assert [image.image_bytes for image in parsed.images] == list(figures.values())
    assert all(image.pil_image is None for image in parsed.images)
    assert [image.page_number for image in parsed.images] == [1, 3]


# #1534: a large PDF no longer holds every slot until it is done
# ---------------------------------------------------------------------------


async def test_a_small_pdf_is_not_parsed_after_every_chunk_of_a_large_one(monkeypatch):
    """The test #1534 asks for: a 50-chunk PDF, then a 1-chunk PDF, on 2 workers.
    First come first served parsed the small one after all 50; it must now
    finish after at most 2 chunks of the large one."""
    pool = _bare_marker_pool()
    pool._queue.put_nowait("worker-2")
    pool.config.loader.marker_chunk_size = 10
    pages = {"large.pdf": 500, "small.pdf": 1}
    monkeypatch.setattr(pool, "_get_page_count", lambda path: pages[path])

    # The page count runs in a thread, which takes milliseconds, against
    # seconds for a real chunk. These fake chunks take a few loop turns, so a
    # thread hop would let the large PDF run several of them meanwhile: count
    # the pages inline, as their cost compares to a chunk's.
    async def inline(func, /, *args, **kwargs):
        return func(*args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", inline)
    monkeypatch.setattr(pool, "ensure_worker_pool_healthy", lambda worker: _noop())
    finished: list[str] = []

    async def fake_run_chunk(worker, file_path, page_range, label, *, extract_images=True):
        for _ in range(3):
            await asyncio.sleep(0)
        finished.append(file_path)
        return "md", {}

    monkeypatch.setattr(pool, "_run_chunk", fake_run_chunk)

    large = asyncio.create_task(pool.process_pdf("large.pdf"))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert pool._queue.qsize() == 0, "guard: the large PDF must hold both workers before the small one arrives"
    small = asyncio.create_task(pool.process_pdf("small.pdf"))
    await asyncio.gather(large, small)

    assert finished.count("large.pdf") == 50
    assert finished.index("small.pdf") <= 2, f"the small PDF waited behind {finished.index('small.pdf')} chunks"
    assert pool._queue.qsize() == 2, "every worker is back once both are done"


# ---------------------------------------------------------------------------
# The child's VmData per chunk: what MARKER_PARSE_MEMORY_LIMIT_MB is chosen from (#1533)
# ---------------------------------------------------------------------------


class _KwargsLogger:
    """Records every call as (level, message, kwargs)."""

    def __init__(self) -> None:
        self.records: list[tuple[str, str, dict]] = []

    def __getattr__(self, level):
        def record(message, *args, **kwargs):
            self.records.append((level, str(message), kwargs))

        return record

    def named(self, message):
        return [(level, kwargs) for level, msg, kwargs in self.records if msg == message]


class _VmData:
    """A stand-in for /proc/self/status: the VmData a test sets."""

    def __init__(self, mb: int) -> None:
        self.mb = mb
        self.awaited_mb: int | None = None
        self.awaited_read = threading.Event()

    def __call__(self) -> int:
        mb = self.mb
        if mb == self.awaited_mb:
            self.awaited_read.set()
        return mb


def _fake_converter(
    vmdata: _VmData,
    *,
    peak_mb: int,
    after_mb: int,
    error: BaseException | None = None,
    wait_for_sampler: bool = False,
):
    class Converter:
        def __init__(self, artifact_dict, config):
            pass

        def __call__(self, file_path):
            vmdata.awaited_mb = peak_mb
            vmdata.mb = peak_mb
            if wait_for_sampler:
                assert vmdata.awaited_read.wait(timeout=5), "the sampler never read the peak"
            vmdata.mb = after_mb
            if error is not None:
                raise error
            return SimpleNamespace(markdown="text", images={})

    return Converter


@pytest.fixture
def chunk_memory(monkeypatch):
    log = _KwargsLogger()
    vmdata = _VmData(400)
    monkeypatch.setattr(marker_runtime, "logger", log)
    monkeypatch.setattr(marker_runtime, "child_vmdata_mb", vmdata)
    monkeypatch.setattr(marker_runtime, "_VMDATA_SAMPLE_SECONDS", 0.005)
    monkeypatch.setattr(marker_runtime, "worker_model_dict", {}, raising=False)
    monkeypatch.setattr(marker_runtime, "_child_memory_limit_mb", 6144)
    return log, vmdata


def test_a_chunk_logs_the_childs_vmdata_before_at_its_peak_and_after(monkeypatch, chunk_memory):
    log, vmdata = chunk_memory
    monkeypatch.setattr(
        marker_runtime, "PdfConverter", _fake_converter(vmdata, peak_mb=900, after_mb=500, wait_for_sampler=True)
    )

    assert marker_runtime.convert_in_child("a.pdf", {"page_range": [0, 9]}) == ("text", {})

    [(level, fields)] = log.named("Marker chunk memory")
    assert level == "info"
    assert fields == {
        "path": "a.pdf",
        "label": "[p0-9]",
        "vmdata_before_mb": 400,
        "vmdata_peak_mb": 900,
        "vmdata_after_mb": 500,
        "memory_limit_mb": 6144,
    }


def test_a_failed_chunk_logs_its_memory_and_still_raises_its_error(monkeypatch, chunk_memory):
    log, vmdata = chunk_memory
    error = ValueError("broken page")
    monkeypatch.setattr(
        marker_runtime,
        "PdfConverter",
        _fake_converter(vmdata, peak_mb=800, after_mb=450, error=error, wait_for_sampler=True),
    )

    with pytest.raises(ValueError) as raised:
        marker_runtime.convert_in_child("a.pdf", {})

    assert raised.value is error
    [(_level, fields)] = log.named("Marker chunk memory")
    assert (fields["label"], fields["vmdata_peak_mb"], fields["vmdata_after_mb"]) == ("(all pages)", 800, 450)


def test_a_sampler_that_cannot_start_leaves_the_before_and_after_readings(monkeypatch, chunk_memory):
    log, vmdata = chunk_memory

    class NoThread:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            raise RuntimeError("can't start new thread")

    monkeypatch.setattr(marker_runtime.threading, "Thread", NoThread)
    monkeypatch.setattr(marker_runtime, "PdfConverter", _fake_converter(vmdata, peak_mb=900, after_mb=500))

    marker_runtime.convert_in_child("a.pdf", {})

    [(_level, fields)] = log.named("Marker chunk memory")
    # Not sampled during the chunk: the peak is the highest of what was read.
    assert (fields["vmdata_before_mb"], fields["vmdata_peak_mb"], fields["vmdata_after_mb"]) == (400, 500, 500)


def test_a_sampler_whose_first_reading_runs_out_of_memory_still_parses_the_chunk(monkeypatch, chunk_memory):
    log, vmdata = chunk_memory
    readings = iter([MemoryError()])

    def first_reading_fails():
        error = next(readings, None)
        if error is not None:
            raise error
        return vmdata.mb

    monkeypatch.setattr(marker_runtime, "child_vmdata_mb", first_reading_fails)
    monkeypatch.setattr(marker_runtime, "PdfConverter", _fake_converter(vmdata, peak_mb=900, after_mb=500))

    assert marker_runtime.convert_in_child("a.pdf", {}) == ("text", {})

    [(_level, fields)] = log.named("Marker chunk memory")
    assert (fields["vmdata_before_mb"], fields["vmdata_after_mb"]) == (None, 500)


def test_a_sampler_reading_that_runs_out_of_memory_skips_that_sample_and_goes_on(monkeypatch, chunk_memory):
    log, vmdata = chunk_memory
    calls = 0

    def thread_first_reading_fails():
        nonlocal calls
        calls += 1
        if calls == 2:  # the first reading on the sampler's thread, after start()'s own
            raise MemoryError
        return vmdata()

    thread_errors = []
    monkeypatch.setattr(threading, "excepthook", thread_errors.append)
    monkeypatch.setattr(marker_runtime, "child_vmdata_mb", thread_first_reading_fails)
    monkeypatch.setattr(
        marker_runtime, "PdfConverter", _fake_converter(vmdata, peak_mb=900, after_mb=500, wait_for_sampler=True)
    )

    assert marker_runtime.convert_in_child("a.pdf", {}) == ("text", {})

    assert thread_errors == []
    [(_level, fields)] = log.named("Marker chunk memory")
    assert (fields["vmdata_before_mb"], fields["vmdata_peak_mb"], fields["vmdata_after_mb"]) == (400, 900, 500)


def test_a_last_reading_that_runs_out_of_memory_still_logs_the_ones_taken(monkeypatch, chunk_memory):
    log, vmdata = chunk_memory

    def reading_after_the_chunk_fails():
        if vmdata.mb == 500:
            raise MemoryError
        return vmdata()

    monkeypatch.setattr(marker_runtime, "child_vmdata_mb", reading_after_the_chunk_fails)
    monkeypatch.setattr(
        marker_runtime, "PdfConverter", _fake_converter(vmdata, peak_mb=900, after_mb=500, wait_for_sampler=True)
    )

    assert marker_runtime.convert_in_child("a.pdf", {}) == ("text", {})

    [(_level, fields)] = log.named("Marker chunk memory")
    assert (fields["vmdata_before_mb"], fields["vmdata_peak_mb"], fields["vmdata_after_mb"]) == (400, 900, None)


def test_a_cuda_cleanup_that_raises_still_stops_the_sampler(monkeypatch, chunk_memory):
    log, vmdata = chunk_memory
    error = RuntimeError("CUDA error: an illegal memory access was encountered")

    def empty_cache():
        raise error

    cuda = SimpleNamespace(is_available=lambda: True, empty_cache=empty_cache, ipc_collect=lambda: None)
    monkeypatch.setattr(marker_runtime, "torch", SimpleNamespace(cuda=cuda))
    monkeypatch.setattr(marker_runtime, "PdfConverter", _fake_converter(vmdata, peak_mb=900, after_mb=500))

    for _ in range(2):
        with pytest.raises(RuntimeError) as raised:
            marker_runtime.convert_in_child("a.pdf", {})
        assert raised.value is error

    assert [thread for thread in threading.enumerate() if thread.name == "marker-vmdata"] == []
    assert len(log.named("Marker chunk memory")) == 2


def test_the_memory_line_never_replaces_the_chunks_outcome(monkeypatch):
    def out_of_memory(*args, **kwargs):
        raise MemoryError

    monkeypatch.setattr(marker_runtime, "logger", SimpleNamespace(info=out_of_memory))

    marker_runtime._finish_chunk_memory(marker_runtime._VmDataPeak(), path="a.pdf", label="(all pages)")


def test_a_child_without_a_limit_logs_its_baseline(monkeypatch):
    log = _KwargsLogger()
    monkeypatch.setattr(marker_runtime, "logger", log)
    monkeypatch.setattr(marker_runtime, "child_vmdata_mb", _VmData(3100))
    monkeypatch.setattr(marker_runtime, "_child_memory_limit_mb", 99)

    marker_runtime.init_child({}, 0)

    assert log.named("Marker child started without a memory limit") == [("info", {"baseline_vmdata_mb": 3100})]
    assert marker_runtime._child_memory_limit_mb == 0


def test_a_child_with_a_limit_keeps_the_ceiling_it_applied(monkeypatch):
    log = _KwargsLogger()
    monkeypatch.setattr(marker_runtime, "logger", log)
    monkeypatch.setattr(marker_runtime, "_apply_parse_memory_limit", lambda _mb: 4096)
    monkeypatch.setattr(marker_runtime, "_child_memory_limit_mb", 0)

    marker_runtime.init_child({}, 8192)

    # The ceiling's own lines name the baseline; no second one.
    assert log.named("Marker child started without a memory limit") == []
    assert marker_runtime._child_memory_limit_mb == 4096
