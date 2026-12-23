"""LocalPdfEngine: chunks on slots of real spawn children, recycled and killed, without Ray.

The children run ``pdf_engine_children``, never Marker or Docling: these tests
cover the engine every PDF parser shares, not a conversion. A real PDF runs on
a GPU host.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import errno
import functools
import gc
import json
import os
import sys
import tempfile
import threading
import time
from concurrent.futures import Future
from concurrent.futures.process import BrokenProcessPool
from multiprocessing.reduction import DupFd
from pathlib import Path

import pdf_engine_children
import pytest
from core.models.document import PooledFile
from services.workers.parsers.pdf_engine import EngineSettings, LocalPdfEngine, PdfEngineClosed


class _Backend:
    """A ``PdfBackend`` whose children run ``pdf_engine_children``."""

    name = "Test"
    child_init = staticmethod(pdf_engine_children.init)
    child_convert = staticmethod(pdf_engine_children.convert)

    def __init__(self, prepare=dict, **settings) -> None:
        values = {
            "slots": 2,
            "chunk_size": 10,
            "child_timeout": 30,
            "file_timeout": 60,
            "max_retries": 0,
            "retry_base_delay": 0,
            "memory_limit_mb": 0,
            "max_tasks_per_child": 20,
        }
        values.update(settings)
        self.settings = EngineSettings(**values)
        self.prepare = prepare

    def chunk_args(self, page_range, **options):
        return (page_range, options)

    def joiner(self, file_name):
        return self

    @staticmethod
    def admit(chunk):
        return chunk

    def join(self, chunks):
        markdown = "\n\n".join(text for text, _ in chunks)
        images = {key: image for _, found in chunks for key, image in found.items()}
        return markdown, images

    def log_start(self) -> None:
        pass


def _page_count(file_path: str) -> int:
    return json.loads(Path(file_path).read_text())["pages"]


def _engine(prepare=dict, **settings) -> LocalPdfEngine:
    return LocalPdfEngine(_Backend(prepare, **settings), page_count=_page_count)


class _Pdf:
    """A spec the fake children read in place of a PDF, and the calls they recorded."""

    def __init__(self, tmp_path: Path, name: str, **spec) -> None:
        self.records = tmp_path / f"{name}-calls"
        self.records.mkdir()
        self.path = str(tmp_path / f"{name}.json")
        Path(self.path).write_text(json.dumps({"pages": 5, "record_dir": str(self.records), **spec}))

    def calls(self) -> list[dict]:
        found = []
        for record in sorted(self.records.glob("call-*.json"), key=lambda p: int(p.stem.split("-")[1])):
            try:
                found.append(json.loads(record.read_text()))
            except json.JSONDecodeError:
                continue  # being written
        return found


@pytest.fixture
async def engines():
    """Every engine a test makes is closed, so no child outlives the test."""
    made: list[LocalPdfEngine] = []

    def make(**kwargs) -> LocalPdfEngine:
        engine = _engine(**kwargs)
        made.append(engine)
        return engine

    yield make
    for engine in made:
        await engine.close(grace=0)


def _dead(pid: int) -> bool:
    if not Path("/proc/self").exists():
        # No procfs: a child of this process stays a zombie, found by kill(), until reaped.
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        return False
    try:
        status = Path(f"/proc/{pid}/status").read_text()
    except (FileNotFoundError, ProcessLookupError):
        # Gone before the open, or between the open and the read.
        return True
    return "\nState:\tZ" in status


async def _until(condition, timeout: float = 20) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "condition never held"
        await asyncio.sleep(0.05)


# ── A file ───────────────────────────────────────────────────────────


async def test_chunks_are_joined_in_page_order(engines, tmp_path):
    pdf = _Pdf(tmp_path, "a", pages=25, first_chunk_delay=1.0)

    markdown, images = await engines().convert(pdf.path)

    assert markdown == "p0-9\n\np10-19\n\np20-24"
    assert images == {f"_page_{n}_Picture_0.jpeg": f"image {n}" for n in (0, 10, 20)}


async def test_never_more_chunks_run_than_slots(engines, tmp_path):
    pdf = _Pdf(tmp_path, "a", pages=60, delay=0.5)

    await engines(slots=2).convert(pdf.path)

    calls = pdf.calls()
    assert len(calls) == 6
    edges = sorted([(call["start"], 1) for call in calls] + [(call["end"], -1) for call in calls])
    running, most = 0, 0
    for _, step in edges:
        running += step
        most = max(most, running)
    # The ceiling only: two children running at once depends on how fast the second starts.
    assert most <= 2


async def test_a_pdf_over_the_page_cap_converts_only_the_capped_pages(engines, tmp_path):
    pdf = _Pdf(tmp_path, "a", pages=2500)

    await engines(chunk_size=1000).convert(pdf.path)

    ranges = sorted((call["page_range"][0], call["page_range"][-1]) for call in pdf.calls())
    assert ranges == [(0, 999), (1000, 1999)]


async def test_the_options_of_a_conversion_reach_every_chunk(engines, tmp_path):
    pdf = _Pdf(tmp_path, "a", pages=25)

    await engines().convert(pdf.path, extract_images=False)

    assert [call["options"] for call in pdf.calls()] == [{"extract_images": False}] * 3


async def test_a_pooled_file_is_read_at_its_path_as_a_str(tmp_path):
    """The loaders hand a ``PooledFile``; pypdfium2 and Marker take only a ``str`` or ``Path``."""
    counted = []

    def page_count(file_path):
        counted.append(type(file_path))
        return _page_count(file_path)

    engine = LocalPdfEngine(_Backend(), page_count=page_count)
    pdf = _Pdf(tmp_path, "a", pages=25)
    try:
        await engine.convert(PooledFile(pdf.path, "uploads/a.pdf"))
    finally:
        await engine.close(grace=0)

    assert counted == [str]
    assert {call["path_type"] for call in pdf.calls()} == {"str"}


async def test_a_small_pdf_is_not_converted_after_every_chunk_of_a_large_one(engines, tmp_path):
    """#1534 on the engine: a 50-chunk PDF holds both slots when a 1-chunk PDF
    arrives. A first-come queue converted the small one after all 50; it must
    now finish after at most the 2 chunks already running."""
    engine = engines(slots=2)
    # Its first 2 chunks run long enough for the small PDF to queue behind them.
    large = _Pdf(tmp_path, "large", pages=500, delay=0.1, slow_calls=2, slow_delay=1.0)
    small = _Pdf(tmp_path, "small")

    large_task = asyncio.create_task(engine.convert(large.path))
    await _until(lambda: len(large.calls()) == 2)
    await engine.convert(small.path)
    small_end = small.calls()[0]["end"]
    await large_task

    assert len(large.calls()) == 50
    large_done_before = sum(1 for call in large.calls() if call["end"] <= small_end)
    assert large_done_before <= 2, f"the small PDF waited behind {large_done_before} chunks"


async def test_a_file_past_its_own_bound_fails_as_a_parse_timeout(engines, tmp_path):
    from core.utils.exceptions import ParseTimeoutError
    from core.utils.failure_kind import classify_failure

    # Each chunk is within the child's limit; the file as a whole is not.
    engine = engines(slots=1, child_timeout=30, file_timeout=2)
    slow = _Pdf(tmp_path, "slow", pages=30, delay=1)

    with pytest.raises(ParseTimeoutError) as raised:
        await engine.convert(slow.path)
    assert classify_failure(raised.value).kind == "contended"
    # The task's error names the file, never its path.
    assert "slow.json" in str(raised.value)
    assert str(tmp_path) not in str(raised.value)


async def test_a_chunk_past_the_childs_limit_fails_on_its_own_and_is_not_retried(engines, tmp_path):
    from core.utils.exceptions import ChunkTimeoutError, ParseTimeoutError
    from core.utils.failure_kind import classify_failure

    engine = engines(slots=1, child_timeout=1, file_timeout=60, max_retries=2)
    slow = _Pdf(tmp_path, "slow", delay=60)

    with pytest.raises(ChunkTimeoutError) as raised:
        await engine.convert(slow.path)
    assert not isinstance(raised.value, ParseTimeoutError)
    failure = classify_failure(raised.value)
    assert (failure.kind, failure.error_code, failure.retryable) == ("fatal", "parse_timeout", False)
    # The time was the chunk's own, on its slot: another try would take it again.
    assert len(slow.calls()) == 1
    assert "slow.json" in str(raised.value)
    assert str(tmp_path) not in str(raised.value)


async def test_the_backend_is_prepared_once_off_the_loop(engines, tmp_path):
    prepared_in: list[threading.Thread] = []

    def prepare():
        prepared_in.append(threading.current_thread())
        return {}

    engine = engines(prepare=prepare)
    first, second = _Pdf(tmp_path, "a"), _Pdf(tmp_path, "b")

    await asyncio.gather(engine.start(), engine.convert(first.path), engine.convert(second.path))

    assert len(prepared_in) == 1
    assert prepared_in[0] is not threading.main_thread()


async def test_a_cold_start_counts_against_the_files_deadline_and_keeps_loading(engines, tmp_path):
    from core.utils.exceptions import ParseTimeoutError

    loads: list[str] = []

    def slow_prepare():
        loads.append(threading.current_thread().name)
        time.sleep(2)
        return {}

    engine = engines(prepare=slow_prepare, file_timeout=0.5)

    with pytest.raises(ParseTimeoutError):
        await engine.convert(_Pdf(tmp_path, "first").path)
    # The load went on past the file's deadline; the next start waits for it.
    await engine.start()
    assert len(loads) == 1


async def test_a_caller_cancelled_while_the_backend_loads_leaves_one_load(engines, tmp_path):
    loading = threading.Event()
    loads: list[str] = []

    def prepare():
        loads.append(threading.current_thread().name)
        loading.set()
        time.sleep(1)
        return {}

    engine = engines(prepare=prepare)
    first = asyncio.create_task(engine.convert(_Pdf(tmp_path, "a").path))
    await _until(loading.is_set)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first

    await engine.convert(_Pdf(tmp_path, "b").path)
    assert len(loads) == 1


async def test_a_load_that_fails_after_its_start_was_cancelled_leaves_no_unread_error():
    """The shield keeps the load running past the cancelled start: its error is read all the same."""
    loading = threading.Event()
    release = threading.Event()

    def prepare():
        loading.set()
        release.wait(5)
        raise ValueError("no model")

    engine = _engine(prepare=prepare)
    unread: list[dict] = []
    loop = asyncio.get_running_loop()
    loop.set_exception_handler(lambda _loop, context: unread.append(context))
    try:
        start = asyncio.create_task(engine.start())
        await _until(loading.is_set)
        start.cancel()
        with pytest.raises(asyncio.CancelledError):
            await start
        preparing = engine._preparing
        release.set()
        await asyncio.wait({preparing})
        del preparing
        gc.collect()
    finally:
        loop.set_exception_handler(None)
        await engine.close(grace=0)

    assert unread == []


async def test_a_conversion_waiting_on_the_first_start_stops_when_the_engine_closes(tmp_path):
    loading = threading.Event()

    def prepare():
        loading.set()
        time.sleep(1)
        return {}

    engine = _engine(prepare=prepare)
    task = asyncio.create_task(engine.convert(_Pdf(tmp_path, "a").path))
    await _until(loading.is_set)
    await engine.close(grace=0)

    with pytest.raises(PdfEngineClosed):
        await task


async def test_start_returns_once_every_slots_child_is_initialized(tmp_path):
    engine = _engine(slots=2, prepare=lambda: {"init_delay": 1})
    try:
        started = time.monotonic()
        await engine.start()
        assert time.monotonic() - started >= 1
        assert all(
            child is not None and child.done() and child.exception() is None for child in engine._started_children
        )
        assert engine.healthy
        # Neither of the file's two chunks waits for a child's initializer.
        started = time.monotonic()
        assert (await engine.convert(_Pdf(tmp_path, "a", pages=20).path))[0] == "p0-9\n\np10-19"
        assert time.monotonic() - started < 1
    finally:
        await engine.close(grace=0)


async def test_a_start_whose_child_cannot_initialize_raises_and_the_next_one_starts_that_slot_again(tmp_path):
    records = tmp_path / "inits"
    records.mkdir()
    prepared = []

    def prepare():
        prepared.append(True)
        return {"init_failures": 1, "init_record_dir": str(records)}

    engine = _engine(slots=2, prepare=prepare)
    try:
        with pytest.raises(BrokenProcessPool):
            await engine.start()
        assert not engine.healthy
        kept = [child for child in engine._started_children if child.exception() is None]
        assert len(kept) == 1

        await engine.start()
        assert engine.healthy
        assert prepared == [True]
        # The slot whose child started keeps it.
        assert kept[0] in engine._started_children
        assert (await engine.convert(_Pdf(tmp_path, "a").path))[0] == "p0-4"
    finally:
        await engine.close(grace=0)


async def test_a_start_whose_children_all_fail_reads_every_failure(tmp_path):
    records = tmp_path / "inits"
    records.mkdir()
    engine = _engine(slots=3, prepare=lambda: {"init_failures": 3, "init_record_dir": str(records)})
    loop = asyncio.get_running_loop()
    reported = []
    loop.set_exception_handler(lambda _loop, context: reported.append(context["message"]))
    try:
        try:
            with pytest.raises(BrokenProcessPool):
                await engine.start()
        finally:
            await engine.close(grace=0)
        # The failed starts are let go of with the engine.
        del engine
        gc.collect()
        await asyncio.sleep(0)
        assert not [message for message in reported if "never retrieved" in message]
    finally:
        loop.set_exception_handler(None)


async def test_a_starts_health_is_set_when_it_ends_even_before_the_childs_callback_runs(tmp_path, monkeypatch):
    records = tmp_path / "inits"
    records.mkdir()
    engine = _engine(slots=1, prepare=lambda: {"init_failures": 1, "init_record_dir": str(records)})
    # The child's callback is held back until released, as a slow one would be,
    # and its start has ended before the engine waits for it.
    released = threading.Event()
    ran = threading.Event()
    child_started = engine._child_started
    start_child = engine._start_child

    def delayed(*args):
        released.wait(10)
        child_started(*args)
        ran.set()

    def start_child_ended(slot):
        started = start_child(slot)
        concurrent.futures.wait([started])
        return started

    monkeypatch.setattr(engine, "_child_started", delayed)
    monkeypatch.setattr(engine, "_start_child", start_child_ended)
    try:
        with pytest.raises(BrokenProcessPool):
            await engine.start()
        assert not engine.healthy
        released.set()
        await _until(ran.is_set)

        released.clear()
        await engine.start()
        assert engine.healthy
    finally:
        released.set()
        await engine.close(grace=0)


async def test_a_close_while_the_children_start_stops_the_start(tmp_path):
    engine = _engine(slots=2, prepare=lambda: {"init_delay": 30})
    start = asyncio.create_task(engine.start())
    await _until(lambda: all(child is not None for child in engine._started_children))
    await asyncio.wait_for(engine.close(grace=0), timeout=10)

    with pytest.raises(PdfEngineClosed):
        await asyncio.wait_for(start, timeout=5)


# ── Retries ──────────────────────────────────────────────────────────


async def test_a_failed_chunk_is_retried(engines, tmp_path):
    pdf = _Pdf(tmp_path, "a", fail_calls=1)

    assert await engines(max_retries=1).convert(pdf.path) == (
        "p0-4",
        {"_page_0_Picture_0.jpeg": "image 0"},
    )
    assert len(pdf.calls()) == 2


async def test_a_child_that_dies_is_replaced_and_its_chunk_retried(engines, tmp_path):
    pdf = _Pdf(tmp_path, "a", exit_calls=1)

    markdown, _ = await engines(slots=1, max_retries=1).convert(pdf.path)

    assert markdown == "p0-4"
    first, second = pdf.calls()
    assert first["pid"] != second["pid"]


async def test_a_chunk_over_the_memory_ceiling_is_not_retried_and_its_child_is_replaced(engines, tmp_path):
    engine = engines(slots=1, max_retries=2)
    over = _Pdf(tmp_path, "over", memory=True)

    with pytest.raises(MemoryError):
        await engine.convert(over.path)
    assert len(over.calls()) == 1

    # The child survived its MemoryError: it is killed before the slot is reused.
    old_pid = over.calls()[0]["pid"]
    after = _Pdf(tmp_path, "after")
    assert (await engine.convert(after.path))[0] == "p0-4"
    assert after.calls()[0]["pid"] != old_pid
    assert _dead(old_pid)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="RLIMIT_DATA only covers mmap on Linux")
async def test_a_file_over_the_memory_ceiling_fails_alone(engines, tmp_path):
    """#1584: each child runs under the engine's memory_limit_mb (RLIMIT_DATA)."""
    engine = engines(slots=1, max_retries=2, memory_limit_mb=1024)
    over = _Pdf(tmp_path, "over", allocate_mb=2048)

    with pytest.raises(MemoryError):
        await engine.convert(over.path)
    assert len(over.calls()) == 1

    under = _Pdf(tmp_path, "under", allocate_mb=64)
    assert (await engine.convert(under.path))[0] == "p0-4"
    assert under.calls()[0]["pid"] != over.calls()[0]["pid"]


# ── A child that may still run ───────────────────────────────────────


async def test_a_timed_out_chunk_has_its_child_killed(engines, tmp_path):
    engine = engines(slots=1, child_timeout=2)
    slow = _Pdf(tmp_path, "slow", delay=60)

    with pytest.raises(TimeoutError):
        await engine.convert(slow.path)

    await _until(lambda: _dead(slow.calls()[0]["pid"]))
    following = _Pdf(tmp_path, "next")
    assert (await engine.convert(following.path))[0] == "p0-4"


async def test_a_cancelled_conversion_has_its_child_killed(engines, tmp_path):
    engine = engines(slots=1)
    slow = _Pdf(tmp_path, "slow", delay=60)

    task = asyncio.create_task(engine.convert(slow.path))
    await _until(lambda: slow.calls())
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    await _until(lambda: _dead(slow.calls()[0]["pid"]))
    following = _Pdf(tmp_path, "next")
    assert (await engine.convert(following.path))[0] == "p0-4"


async def test_a_chunk_cancelled_while_it_is_submitted_is_not_left_on_the_rebuilt_child(engines, tmp_path, monkeypatch):
    engine = engines(slots=1, child_timeout=3)
    await engine.start()
    abandoned = _Pdf(tmp_path, "abandoned", delay=60)
    submit, rebuild = engine._submit, engine._rebuild
    entered, gate, rebuilt = threading.Event(), threading.Event(), threading.Event()

    def submit_held_before_the_lock(*args):
        entered.set()
        gate.wait(10)
        return submit(*args)

    def rebuild_and_record(slot):
        rebuild(slot)
        rebuilt.set()

    monkeypatch.setattr(engine, "_submit", submit_held_before_the_lock)
    monkeypatch.setattr(engine, "_rebuild", rebuild_and_record)
    task = asyncio.create_task(engine.convert(abandoned.path))
    assert await asyncio.to_thread(entered.wait, 10), "the submission never started"
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    # A recycle that does not wait for the submission rebuilds the slot first.
    await asyncio.to_thread(rebuilt.wait, 2)
    gate.set()

    # The next file gets a child with nothing queued ahead of its chunk.
    following = _Pdf(tmp_path, "next")
    assert (await engine.convert(following.path))[0] == "p0-4"


async def test_page_counts_that_stall_hold_up_neither_a_kill_nor_close(tmp_path):
    gate = threading.Event()
    stalling: list[str] = []

    def count(file_path: str) -> int:
        if "stalled" in file_path:
            stalling.append(file_path)
            gate.wait(30)
        return _page_count(file_path)

    engine = LocalPdfEngine(_Backend(slots=1), page_count=count)
    running = _Pdf(tmp_path, "running", delay=60)
    first = asyncio.create_task(engine.convert(running.path))
    await _until(lambda: running.calls())
    # As many as the engine has threads for its slots.
    stalled = [asyncio.create_task(engine.convert(_Pdf(tmp_path, f"stalled{i}").path)) for i in range(3)]
    # Once one count runs, all three are asked for: the others wait behind it.
    await _until(lambda: stalling)
    try:
        await asyncio.wait_for(engine.close(grace=0), timeout=5)
        assert _dead(running.calls()[0]["pid"])
    finally:
        gate.set()
    for task in (first, *stalled):
        with pytest.raises(PdfEngineClosed):
            await task


async def test_a_conversion_waiting_for_its_page_count_ends_as_closed_at_close(tmp_path):
    gate = threading.Event()
    counted: list[str] = []

    def count(file_path: str) -> int:
        counted.append(file_path)
        if "stalled" in file_path:
            gate.wait(30)
        return _page_count(file_path)

    engine = LocalPdfEngine(_Backend(slots=1), page_count=count)
    stalled = _Pdf(tmp_path, "stalled")
    queued = _Pdf(tmp_path, "queued")
    try:
        first = asyncio.create_task(engine.convert(stalled.path))
        await _until(lambda: counted)
        second = asyncio.create_task(engine.convert(queued.path))
        await asyncio.sleep(0.2)
        await asyncio.wait_for(engine.close(grace=0), timeout=5)
        # Well before file_timeout, whether its count is running or waiting.
        for task in (first, second):
            with pytest.raises(PdfEngineClosed):
                await asyncio.wait_for(task, timeout=5)
    finally:
        gate.set()
    # The waiting count was cancelled: it never runs, even once the thread is free.
    await asyncio.sleep(0.2)
    assert counted == [stalled.path]


async def _signal_close(engine: LocalPdfEngine) -> asyncio.Task:
    """Start closing *engine*: on return the closure is signalled, and no conversion has resumed since."""
    closing = asyncio.ensure_future(engine.close(grace=0))
    await asyncio.sleep(0)
    assert engine._closed
    return closing


async def test_a_queued_count_freed_before_its_conversion_resumes_never_reads_the_file(tmp_path):
    gate = threading.Event()
    counted: list[str] = []

    def count(file_path: str) -> int:
        counted.append(file_path)
        if "stalled" in file_path:
            gate.wait(30)
        return _page_count(file_path)

    engine = LocalPdfEngine(_Backend(slots=1), page_count=count)
    stalled = _Pdf(tmp_path, "stalled")
    queued = _Pdf(tmp_path, "queued")
    try:
        first = asyncio.create_task(engine.convert(stalled.path))
        await _until(lambda: counted)
        second = asyncio.create_task(engine.convert(queued.path))
        await asyncio.sleep(0.2)
        closing = await _signal_close(engine)
        # The thread frees up while the loop is held: the queued count reaches
        # it before its conversion can cancel it.
        gate.set()
        time.sleep(0.3)
        await asyncio.wait_for(closing, timeout=5)
        for task in (first, second):
            with pytest.raises(PdfEngineClosed):
                await asyncio.wait_for(task, timeout=5)
    finally:
        gate.set()
    assert counted == [stalled.path]


async def test_a_count_that_fails_after_close_ends_its_conversion_as_closed(tmp_path):
    gate = threading.Event()
    counting = threading.Event()
    failed = threading.Event()

    def count(file_path: str) -> int:
        counting.set()
        try:
            gate.wait(30)
            raise ValueError("not a PDF")
        finally:
            failed.set()

    engine = LocalPdfEngine(_Backend(slots=1), page_count=count)
    try:
        conversion = asyncio.create_task(engine.convert(_Pdf(tmp_path, "broken").path))
        await _until(counting.is_set)
        closing = await _signal_close(engine)
        # Both are done by the time the conversion resumes.
        gate.set()
        assert failed.wait(5)
        await asyncio.wait_for(closing, timeout=5)
        with pytest.raises(PdfEngineClosed):
            await asyncio.wait_for(conversion, timeout=5)
    finally:
        gate.set()


async def test_a_failed_rebuild_leaves_the_engine_unhealthy_until_one_succeeds(engines, tmp_path, monkeypatch):
    engine = engines(slots=1, child_timeout=2)
    slow = _Pdf(tmp_path, "slow", delay=60)
    await engine.start()
    build = engine._new_executor
    failures = []

    def fail_once(*args):
        if not failures:
            failures.append(True)
            raise OSError("no more processes")
        return build(*args)

    # The first chunk's executor is built before the failure is armed.
    task = asyncio.create_task(engine.convert(slow.path))
    await _until(lambda: slow.calls())
    monkeypatch.setattr(engine, "_new_executor", fail_once)
    with pytest.raises(TimeoutError):
        await task

    await _until(lambda: not engine.healthy)
    assert _dead(slow.calls()[0]["pid"])

    following = _Pdf(tmp_path, "next")
    assert (await engine.convert(following.path))[0] == "p0-4"
    assert engine.healthy


def _prepared_files_in(tmp_path: Path, monkeypatch) -> Path:
    """Where the engine writes what each child reads, for this test alone."""
    prepared_dir = tmp_path / "prepared"
    prepared_dir.mkdir()
    # Only mkstemp: multiprocessing puts its own files in the temporary
    # directory too, some under paths that can't be as long as tmp_path.
    monkeypatch.setattr(tempfile, "mkstemp", functools.partial(tempfile.mkstemp, dir=prepared_dir))
    return prepared_dir


class _ExitOnceWhenUnpickled:
    """Part of what ``prepare`` returns: the first child that unpickles it dies there."""

    def __init__(self, flag: Path) -> None:
        self.flag = str(flag)

    def __reduce__(self):
        return (pdf_engine_children.exit_once, (self.flag,))


async def test_a_child_that_dies_reading_what_was_prepared_fails_its_chunk_without_blocking_the_slot(
    tmp_path, monkeypatch
):
    prepared_dir = _prepared_files_in(tmp_path, monkeypatch)
    # Followed by more than a pipe holds: through the pipe that starts the
    # child, the parent's write would block for good once the child died.
    engine = _engine(
        slots=1,
        file_timeout=20,
        prepare=lambda: [_ExitOnceWhenUnpickled(tmp_path / "died"), b"x" * (1 << 20)],
    )
    try:
        started = time.monotonic()
        with pytest.raises(BrokenProcessPool):
            await engine.convert(_Pdf(tmp_path, "first").path)
        assert time.monotonic() - started < 10
        await _until(lambda: not engine.healthy)

        assert (await engine.convert(_Pdf(tmp_path, "next").path))[0] == "p0-4"
        assert engine.healthy
    finally:
        await asyncio.wait_for(engine.close(grace=1), timeout=10)
    assert not list(prepared_dir.iterdir())


async def test_a_child_whose_initializer_fails_leaves_the_engine_unhealthy_until_one_starts(engines, tmp_path):
    records = tmp_path / "inits"
    records.mkdir()
    engine = engines(slots=1, prepare=lambda: {"init_failures": 2, "init_record_dir": str(records)})

    for name in ("a", "b"):
        with pytest.raises(BrokenProcessPool):
            await engine.convert(_Pdf(tmp_path, name).path)
        await _until(lambda: not engine.healthy)

    assert (await engine.convert(_Pdf(tmp_path, "c").path))[0] == "p0-4"
    assert engine.healthy


class _SharedFd:
    """Part of what ``prepare`` returns, pickled as torch pickles a shared CPU tensor:
    a descriptor, through ``DupFd``."""

    def __init__(self, fd: int) -> None:
        self.fd = fd

    def __reduce__(self):
        return (pdf_engine_children.read_shared_fd, (DupFd(self.fd),))


async def test_each_new_child_gets_its_own_copy_of_what_was_prepared(engines, tmp_path, monkeypatch):
    prepared_dir = _prepared_files_in(tmp_path, monkeypatch)
    shared = os.open(tmp_path, os.O_RDONLY)
    try:
        engine = engines(slots=1, max_tasks_per_child=1, prepare=lambda: _SharedFd(shared))
        pdfs = [_Pdf(tmp_path, name) for name in ("a", "b")]
        for pdf in pdfs:
            assert (await engine.convert(pdf.path))[0] == "p0-4"
        assert pdfs[0].calls()[0]["pid"] != pdfs[1].calls()[0]["pid"]
        # Each child's copy is gone once it has read it, while the child lives on.
        assert not list(prepared_dir.iterdir())
    finally:
        os.close(shared)


def _descriptors_open_on(path: Path) -> int:
    """How many descriptors this process has open on *path*."""
    target = os.path.realpath(path)
    count = 0
    for fd in os.listdir("/proc/self/fd"):
        try:
            count += os.readlink(f"/proc/self/fd/{fd}") == target
        except OSError:
            continue  # closed meanwhile
    return count


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="counts descriptors through /proc/self/fd")
async def test_a_child_that_dies_before_reading_a_shared_descriptor_leaves_no_copy_open(tmp_path):
    shared_dir = tmp_path / "shared"
    shared_dir.mkdir()
    shared = os.open(shared_dir, os.O_RDONLY)
    # The first child dies unpickling what comes before the descriptor.
    engine = _engine(slots=1, prepare=lambda: [_ExitOnceWhenUnpickled(tmp_path / "died"), _SharedFd(shared)])
    try:
        with pytest.raises(BrokenProcessPool):
            await engine.convert(_Pdf(tmp_path, "first").path)
        assert _descriptors_open_on(shared_dir) == 1

        assert (await engine.convert(_Pdf(tmp_path, "next").path))[0] == "p0-4"
        assert _descriptors_open_on(shared_dir) == 1
    finally:
        await engine.close(grace=0)
        os.close(shared)


def test_a_prepared_file_that_cannot_be_written_is_removed_and_closed(tmp_path, monkeypatch):
    prepared_dir = _prepared_files_in(tmp_path, monkeypatch)
    engine = _engine(slots=1)
    made = tempfile.mkstemp
    opened: list[int] = []

    def mkstemp(*args, **kwargs):
        fd, path = made(*args, **kwargs)
        opened.append(fd)
        return fd, path

    def full(fd: int, data) -> int:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(tempfile, "mkstemp", mkstemp)
    monkeypatch.setattr(os, "write", full)
    with pytest.raises(OSError, match="No space"):
        engine._write_prepared()
    monkeypatch.undo()
    assert not list(prepared_dir.iterdir())
    with pytest.raises(OSError) as closed:
        os.fstat(opened[0])
    assert closed.value.errno == errno.EBADF


def test_a_killed_childs_start_does_not_clear_its_replacements_failure(tmp_path, monkeypatch):
    prepared_dir = _prepared_files_in(tmp_path, monkeypatch)
    engine = _engine(slots=1)
    killed = Future()
    engine._started_children[0] = killed
    killed.add_done_callback(functools.partial(engine._child_started, 0, str(tmp_path / "gone")))

    def no_process(*args):
        raise OSError("no more processes")

    engine._new_executor = no_process
    with pytest.raises(OSError):
        engine._replace_executor(0)
    assert not engine.healthy

    # The killed child's start ends late, initialized.
    killed.set_result(1234)
    assert not engine.healthy
    assert not list(prepared_dir.iterdir())


class _BrokenOnSubmit:
    """An executor whose child broke it before its start ended: submit() raises, as CPython's does."""

    _broken = False
    _processes: dict = {}

    def submit(self, *args):
        raise BrokenProcessPool("the child died starting")

    def shutdown(self, wait=True, cancel_futures=False) -> None:
        pass


def test_a_child_that_breaks_its_pool_before_its_start_ends_leaves_the_slot_unhealthy(tmp_path):
    engine = _engine(slots=1)
    starting = Future()
    engine._executors[0] = _BrokenOnSubmit()
    engine._started_children[0] = starting
    starting.add_done_callback(functools.partial(engine._child_started, 0, str(tmp_path / "gone")))

    with pytest.raises(BrokenProcessPool):
        engine._submit(0, "file.pdf", ())
    assert not engine.healthy

    # Its start ends after the slot was cleared: the failure stays recorded.
    starting.set_exception(BrokenProcessPool("the child died starting"))
    assert not engine.healthy


def test_a_pool_that_breaks_after_its_child_started_leaves_the_slot_healthy(tmp_path):
    engine = _engine(slots=1)
    started = Future()
    started.set_result(1234)
    engine._executors[0] = _BrokenOnSubmit()
    engine._started_children[0] = started

    with pytest.raises(BrokenProcessPool):
        engine._submit(0, "file.pdf", ())
    assert engine.healthy


def test_the_start_of_a_replaced_child_does_not_change_the_slots_health(tmp_path):
    engine = _engine(slots=1)
    current = Future()
    current.set_result(1)
    engine._started_children[0] = current
    replaced = Future()
    replaced.add_done_callback(functools.partial(engine._child_started, 0, str(tmp_path / "gone")))

    replaced.set_exception(BrokenProcessPool("the replaced child died"))

    assert engine.healthy


# ── Close ────────────────────────────────────────────────────────────


async def test_close_kills_every_child_and_refuses_new_conversions(tmp_path):
    engine = _engine(slots=2)
    slow = _Pdf(tmp_path, "slow", pages=20, delay=60)

    task = asyncio.create_task(engine.convert(slow.path))
    await _until(lambda: len(slow.calls()) == 2)
    await engine.close(grace=0.2)

    for call in slow.calls():
        assert _dead(call["pid"])
    with pytest.raises(PdfEngineClosed):
        await task
    assert not engine.healthy
    with pytest.raises(PdfEngineClosed):
        await engine.convert(_Pdf(tmp_path, "after").path)


async def test_close_lets_a_chunk_finish_within_the_grace(tmp_path):
    engine = _engine(slots=1)
    quick = _Pdf(tmp_path, "quick", delay=1)

    task = asyncio.create_task(engine.convert(quick.path))
    await _until(lambda: quick.calls())
    await engine.close(grace=10)

    assert (await task)[0] == "p0-4"


async def test_close_gives_its_grace_to_a_chunk_still_being_submitted(tmp_path):
    engine = _engine(slots=1)
    quick = _Pdf(tmp_path, "quick", delay=1)
    loop = asyncio.get_running_loop()
    closing: list[asyncio.Task] = []
    submit = engine._submit

    def submit_then_close(*args):
        # The child is running; close starts before the chunk is back on the loop.
        submitted = submit(*args)
        loop.call_soon_threadsafe(lambda: closing.append(loop.create_task(engine.close(grace=10))))
        return submitted

    engine._submit = submit_then_close
    task = asyncio.create_task(engine.convert(quick.path))
    await _until(lambda: closing)
    await closing[0]

    assert (await task)[0] == "p0-4"


async def test_a_close_whose_caller_is_cancelled_still_kills_every_child(tmp_path):
    engine = _engine(slots=1)
    slow = _Pdf(tmp_path, "slow", delay=60)
    task = asyncio.create_task(engine.convert(slow.path))
    await _until(lambda: slow.calls())

    closing = asyncio.create_task(engine.close(grace=1))
    await asyncio.sleep(0.2)
    closing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await closing

    await _until(lambda: _dead(slow.calls()[0]["pid"]), timeout=10)
    with pytest.raises(PdfEngineClosed):
        await task
    # Every later call awaits the same shutdown, over by now.
    await asyncio.wait_for(engine.close(grace=0), timeout=5)
    await asyncio.wait_for(engine.close(grace=0), timeout=5)


async def test_a_child_is_replaced_by_the_engine_after_its_chunks(engines, tmp_path):
    engine = engines(slots=1, max_tasks_per_child=2)
    pdfs = [_Pdf(tmp_path, name) for name in ("a", "b", "c")]
    for pdf in pdfs:
        await engine.convert(pdf.path)

    first, second, third = (pdf.calls()[0]["pid"] for pdf in pdfs)
    assert first == second != third
    assert _dead(first)


async def test_a_childs_initializer_is_not_counted_in_its_first_chunks_timeout(engines, tmp_path):
    engine = engines(slots=1, child_timeout=1, prepare=lambda: {"init_delay": 2})

    assert (await engine.convert(_Pdf(tmp_path, "a").path))[0] == "p0-4"


async def test_a_submit_that_raises_retires_its_executor(engines, tmp_path):
    engine = engines(slots=1)
    made = []
    new_executor = engine._new_executor

    def tracked(*args):
        executor = new_executor(*args)
        if not made:
            submit = executor.submit

            def refuse_chunks(fn, *args, **kwargs):
                # The child starts: only its chunk is refused.
                if fn is os.getpid:
                    return submit(fn, *args, **kwargs)
                raise OSError("no process slot left")

            executor.submit = refuse_chunks
        made.append(executor)
        return executor

    engine._new_executor = tracked
    with pytest.raises(OSError):
        await engine.convert(_Pdf(tmp_path, "refused").path)
    assert engine._executors[0] is None

    # The chunk it may have queued is gone with it: the next one gets a new executor.
    assert (await engine.convert(_Pdf(tmp_path, "next").path))[0] == "p0-4"
    assert len(made) == 2
    assert engine.healthy


@pytest.mark.parametrize(
    "setting", [{"slots": 0}, {"max_retries": -1}, {"max_tasks_per_child": 0}, {"max_tasks_per_child": -1}]
)
def test_settings_no_conversion_could_run_with_are_refused(setting):
    with pytest.raises(ValueError):
        _Backend(**setting)


@pytest.mark.parametrize("limit", [None, 1])
def test_a_child_replaced_never_or_after_one_chunk_is_accepted(limit):
    assert _Backend(max_tasks_per_child=limit).settings.max_tasks_per_child == limit


async def test_a_missing_file_is_named_without_its_path(engines, tmp_path):
    hidden = tmp_path / "private-dir"

    with pytest.raises(FileNotFoundError) as raised:
        await engines(slots=1).convert(str(hidden / "gone.pdf"))
    assert "gone.pdf" in str(raised.value) and "private-dir" not in str(raised.value)
    assert raised.value.__cause__ is None and raised.value.__suppress_context__


async def test_a_closed_engine_keeps_no_models_even_from_a_load_still_running(tmp_path):
    loaded = threading.Event()

    def prepare():
        loaded.wait(10)
        return {"models": "large"}

    engine = _engine(slots=1, prepare=prepare)
    starting = asyncio.create_task(engine.start())
    await asyncio.sleep(0.2)
    await engine.close(grace=0)
    loaded.set()
    with pytest.raises(PdfEngineClosed):
        await starting
    assert engine._prepared is None

    used = _engine(slots=1)
    assert (await used.convert(_Pdf(tmp_path, "a").path))[0] == "p0-4"
    await used.close(grace=0)
    assert used._prepared is None


async def test_a_prepared_file_that_cannot_be_removed_stops_no_kill(tmp_path, monkeypatch):
    _prepared_files_in(tmp_path, monkeypatch)
    engine = _engine(slots=2)
    slow = _Pdf(tmp_path, "slow", pages=20, delay=60)
    task = asyncio.create_task(engine.convert(slow.path))
    await _until(lambda: len(slow.calls()) == 2)
    unlink = os.unlink

    def refuse_prepared(path, *args, **kwargs):
        if "prepared" in os.path.basename(path):
            raise PermissionError(errno.EACCES, "Permission denied", path)
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", refuse_prepared)
    await asyncio.wait_for(engine.close(grace=0), timeout=10)
    monkeypatch.undo()

    assert all(_dead(call["pid"]) for call in slow.calls())
    with pytest.raises(PdfEngineClosed):
        await task


def test_building_the_engine_starts_no_child():
    engine = _engine()

    assert engine.healthy
    assert all(executor is None for executor in engine._executors)


@pytest.mark.parametrize("wrapped", [False, True])
def test_a_conversion_the_engine_s_close_cut_short_is_requeued_uncharged(wrapped):
    """A worker that exits on an error closes its engines while jobs convert (#1585): those jobs are the
    stop's, not their files' fault, and go back to the queue as on a lost lease, with no failure charged."""
    from core.utils.failure_kind import classify_failure

    error: Exception = PdfEngineClosed("The marker engine was closed during the conversion")
    if wrapped:
        try:
            raise RuntimeError("Marker conversion failed") from error
        except RuntimeError as outer:
            error = outer

    failure = classify_failure(error)

    assert failure.kind == "dependency"
    assert failure.retryable
    assert isinstance(PdfEngineClosed("closed"), RuntimeError)
