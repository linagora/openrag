"""PDF conversions in this process, without Ray, for every PDF parser.

``LocalPdfEngine`` converts in a fixed number of slots, each a single-process
``spawn`` executor. A PDF is cut into page chunks, each converted in a slot's
child process, and the chunks are joined back in page order. What differs
between parsers is their ``PdfBackend``: what is prepared once in this process,
what each child loads, how a chunk is converted, and how chunks are joined.
"""

from __future__ import annotations

import asyncio
import functools
import os
import tempfile
import threading
import time
from collections.abc import Callable, Hashable
from concurrent.futures import Future, ProcessPoolExecutor, ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import torch.multiprocessing as mp
from core.utils.exceptions import ChunkTimeoutError, ParseTimeoutError, ServiceUnavailableError
from core.utils.logging import get_logger
from core.utils.retry import caused_by, retry_with_backoff

from . import pdf_runtime
from .fair_slots import FairSlotQueue

logger = get_logger()


class PdfEngineClosed(ServiceUnavailableError, RuntimeError):
    """The engine was closed and converts nothing more.

    A 503: the worker is stopping, not the file failing. A job whose
    conversion it cuts short (a worker that exits on an error closes its
    engines at once) is requeued uncharged, as for any dependency outage,
    and runs again on another worker (#1585).
    """

    def __init__(self, message: str) -> None:
        super().__init__(message, code="PDF_ENGINE_CLOSED")


@dataclass(frozen=True)
class EngineSettings:
    """How an engine converts, read from its parser's settings."""

    slots: int
    #: Pages per chunk; 0 or below converts a PDF in one piece.
    chunk_size: int
    #: Seconds a chunk may run in its child before the child is killed.
    child_timeout: float
    #: Seconds a whole PDF may take.
    file_timeout: float
    max_retries: int
    retry_base_delay: float
    #: Each child's memory ceiling; 0 means none.
    memory_limit_mb: int
    #: Chunks a child converts before it is replaced; ``None`` means never.
    max_tasks_per_child: int | None

    def __post_init__(self) -> None:
        # Neither is bounded where Marker's settings are read: without a slot
        # every PDF waits out file_timeout, and below 0 no attempt is made.
        if self.slots < 1:
            raise ValueError(f"A PDF engine needs at least one slot, not {self.slots}")
        if self.max_retries < 0:
            raise ValueError(f"max_retries can't be negative: {self.max_retries}")
        # The Ray pool's ProcessPoolExecutor refuses it too; None is the way to say never.
        if self.max_tasks_per_child is not None and self.max_tasks_per_child < 1:
            raise ValueError(f"max_tasks_per_child must be at least 1, or None: {self.max_tasks_per_child}")


class ChunkJoiner(Protocol):
    """Joins the chunks of one PDF."""

    def admit(self, chunk: Any) -> Any:
        """A chunk's result as soon as it completes, in completion order; what it returns is held for ``join``.

        Runs before the chunk waits for the others, so what it drops is
        released there and then rather than at the file's last chunk (#1533).
        """
        ...

    def join(self, chunks: list[Any]) -> Any:
        """The conversion of the PDF, from its chunks' admitted results in page order."""
        ...


class PdfBackend(Protocol):
    """What a parser gives ``LocalPdfEngine``.

    ``child_init`` and ``child_convert`` run in the children: they must be
    module-level functions, importable without Ray. ``child_init`` is called as
    ``child_init(prepared, memory_limit_mb, parent_pid)`` and must call
    ``tie_to_parent(parent_pid)`` first; the engine has already called it, before
    the child read ``prepared``. ``child_convert`` is called as
    ``child_convert(file_path, *chunk_args(page_range, **options))`` and
    returns a picklable chunk result; it raises ``MemoryError`` for the memory
    ceiling. ``options`` are the keywords the engine's ``convert`` was given,
    the same for every chunk of the file.
    """

    name: str
    settings: EngineSettings
    child_init: Callable[..., None]
    child_convert: Callable[..., Any]

    def prepare(self) -> Any:
        """Loaded once in this process, on a thread, and handed to every child's ``child_init``.

        Pickled for each new child into a file it reads, never through the pipe
        that starts it (``pdf_runtime.init_child_from_file``); the descriptors of
        its shared CPU tensors are passed to the child when it is spawned.
        """
        ...

    def chunk_args(self, page_range: list[int] | None, **options: Any) -> tuple[Any, ...]:
        """The arguments after the file path of ``child_convert`` for *page_range* (``None``: every page)."""
        ...

    def joiner(self, file_name: str) -> ChunkJoiner:
        """What joins the chunks of one PDF, called once per conversion."""
        ...

    def log_start(self) -> None:
        """Log, once, what this parser converts with here and which settings it ignores."""
        ...


class LocalPdfEngine:
    """A PDF conversion in this process, with a backend's children as its slots.

    A chunk whose child may still be running when its call ends (a timeout, a
    cancel, the memory ceiling) gets its slot's child killed, with everything
    it started, and a new executor before the slot is used again. A child that
    died on its own leaves a broken executor, rebuilt before the next chunk. A
    rebuild that fails leaves the slot without an executor: the next chunk that
    takes it tries again. ``healthy`` is False from a slot's failed rebuild, or
    from a child of the slot that died before it was initialized, until one of
    the slot's children is.

    The slots are shared between files as the Ray pool shares them
    (``FairSlotQueue``, #1534): a small file waits about one chunk behind
    large ones instead of behind every chunk queued before it.

    Blocking work (preparing, starting a child, killing one, counting pages)
    runs on the engine's own threads, never on the event loop. Page counts have
    a thread of their own: a count that stalls in pdfium, or many waiting for
    its lock, never holds up a child's start or kill, and a conversion waiting
    for its count ends as closed when the engine closes. Those threads live as
    long as the engine: a child dies with the thread that started it
    (``tie_to_parent``).
    """

    def __init__(self, backend: PdfBackend, *, page_count: Callable[[str], int] = pdf_runtime.page_count) -> None:
        self._backend = backend
        self._settings = backend.settings
        self._page_count = page_count
        slots = self._settings.slots

        # Enough threads for every slot to start or recycle a child at once,
        # plus one for preparing and for close.
        self._threads = ThreadPoolExecutor(max_workers=2 * slots + 1, thread_name_prefix=backend.name.lower())
        # One: pdfium counts one file at a time in this process anyway.
        self._counting = ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"{backend.name.lower()}-pages")
        self._executors: list[ProcessPoolExecutor | None] = [None] * slots
        # Serializes a slot's submit with its rebuild and with close.
        self._slot_locks = [threading.Lock() for _ in range(slots)]
        # Guards _failed_rebuilds and _started_children. Not the slot's lock: a
        # child's start can end inside a submit that holds it, and its callback
        # then runs there.
        self._health_lock = threading.Lock()
        self._failed_rebuilds: set[int] = set()
        # Chunks submitted to each slot's current child, for max_tasks_per_child.
        self._submitted = [0] * slots
        # Per slot, a call that ends once its current child is initialized;
        # None once the child is killed, so that its start changes nothing.
        self._started_children: list[Future | None] = [None] * slots
        # Per slot, the file its current child reads ``prepared`` from.
        self._prepared_files: list[str | None] = [None] * slots
        self._prepared: Any = None
        # Whether ``prepare`` has run: a start that failed on a child doesn't run it again.
        self._loaded = False
        self._started = False
        self._closed = False
        # The one preparation every caller awaits, created on first use in the
        # loop that converts.
        self._preparing: asyncio.Task | None = None
        self._free_slots: FairSlotQueue[int] | None = None
        # One future per chunk admitted to a slot, done when its call ends: what
        # close gives its grace to, including a chunk still being submitted.
        self._admitted: set[asyncio.Future] = set()
        self._recycles: set[asyncio.Task] = set()
        # The one shutdown every close awaits.
        self._closing: asyncio.Task | None = None
        # Done once closed: what a conversion waiting for its page count also
        # waits for. Created on first use in the loop that converts.
        self._closed_signal: asyncio.Future | None = None

    @property
    def slots(self) -> int:
        """How many chunks this engine converts at once."""
        return self._settings.slots

    @property
    def healthy(self) -> bool:
        """False once closed, or while a slot's last child failed to be built or initialized."""
        return not self._closed and not self._failed_rebuilds

    async def start(self) -> None:
        """Prepare the backend, then start every slot's child. Idempotent; the first conversion calls it otherwise.

        Marker loads its models in ``prepare``, Docling in each child's
        initializer: once ``start`` returns, every slot's child is initialized,
        for both. A child whose initializer fails (models missing, a full GPU)
        makes ``start`` raise how it failed, with ``healthy`` False; the next
        call starts that slot's child again, without preparing again.

        A worker calls it, and checks ``healthy``, before it takes files (#1585).
        A start that a conversion triggers instead fails that file when a child
        can't initialize, rather than leaving the slot to the chunk retry.

        Every caller awaits the same start, and a caller that is cancelled or
        runs past its deadline leaves it running: its threads can't be stopped,
        so the next caller waits for it rather than starting a second load. A
        start that fails is tried again by the next caller.
        """
        if self._closed:
            raise PdfEngineClosed(f"The {self._backend.name} engine is closed")
        if self._closed_signal is None:
            self._closed_signal = asyncio.get_running_loop().create_future()
        if self._started:
            return
        if self._preparing is None:
            self._preparing = asyncio.create_task(self._prepare())
            # Read even when the start that awaited it was cancelled (the
            # worker's stop, its start timeout): the shield leaves it running.
            self._preparing.add_done_callback(_retrieve_outcome)
        await asyncio.shield(self._preparing)
        # Closed while preparing: its threads are shut down.
        if self._closed:
            raise PdfEngineClosed(f"The {self._backend.name} engine is closed")

    async def _prepare(self) -> None:
        try:
            if not self._loaded:
                self._backend.log_start()
                prepared = await asyncio.get_running_loop().run_in_executor(self._threads, self._backend.prepare)
                if self._closed:
                    # Closed while it loaded: nothing will use it, and start() refuses.
                    return
                self._prepared = prepared
                self._loaded = True
            await self._start_children()
        except BaseException:
            self._preparing = None
            raise
        self._free_slots = FairSlotQueue()
        for slot in range(self._settings.slots):
            self._free_slots.put_nowait(slot)
        self._started = True

    async def _start_children(self) -> None:
        """Start the child of every slot that has none started, and wait for their initializers."""
        loop = asyncio.get_running_loop()
        submissions = [
            loop.run_in_executor(self._threads, self._start_child, slot) for slot in range(self._settings.slots)
        ]
        outcomes = await asyncio.gather(*submissions, return_exceptions=True)
        starts = [asyncio.wrap_future(outcome) for outcome in outcomes if isinstance(outcome, Future)]
        if starts:
            # A close kills the children, which ends their starts too.
            await asyncio.wait(starts)
        # A start is done before its callbacks run: the health they set is
        # recorded here too, so start() never ends ahead of it.
        for slot, outcome in enumerate(outcomes):
            if isinstance(outcome, Future):
                self._record_start(slot, outcome)
        # Every failed start is read, not only the one raised.
        for start in starts:
            _retrieve_outcome(start)
        if self._closed:
            raise PdfEngineClosed(f"The {self._backend.name} engine was closed while it started")
        for outcome in outcomes:
            if isinstance(outcome, BaseException):
                raise outcome
        for start in starts:
            if start.exception() is not None:
                raise start.exception()

    def _start_child(self, slot: int) -> Future:
        """The call that ends once the slot's child is initialized, after starting a child unless one already was."""
        with self._slot_locks[slot]:
            if self._closed:
                raise PdfEngineClosed(f"The {self._backend.name} engine is closed")
            executor = self._executors[slot]
            with self._health_lock:
                failed = slot in self._failed_rebuilds
            if executor is None or failed or getattr(executor, "_broken", False):
                self._replace_executor(slot)
            return self._started_children[slot]

    async def convert(self, file_path: str | os.PathLike[str], **options: Any) -> Any:
        """The backend's conversion of the PDF at *file_path*; *options* go to its ``chunk_args``.

        A ``PooledFile`` is read at its path: this engine runs in the process
        that wrote it, and the parsers want a ``str`` (pypdfium2 and Marker
        refuse anything else).

        Raises ``ParseTimeoutError`` when the whole file runs past
        ``file_timeout``, which counts the time its chunks waited for slots and
        for the engine's first start when no ``start`` came before (Docling's
        children load their models one at a time, so that is one load per
        slot), and
        ``ChunkTimeoutError``, not retried, when a chunk runs past
        ``child_timeout`` on its slot: that time is the file's own.

        Errors name the file, never its path: they end up in the task's error.
        """
        file_path = os.fspath(file_path)
        deadline = asyncio.timeout(self._settings.file_timeout)
        try:
            async with deadline:
                await self.start()
                return await self._convert(file_path, options)
        except TimeoutError as exc:
            if not deadline.expired():
                raise
            raise ParseTimeoutError(
                f"{self._backend.name} conversion of {Path(file_path).name} ran past {self._settings.file_timeout}s"
            ) from exc

    async def close(self, grace: float) -> None:
        """Convert nothing more: wait up to *grace* seconds for running chunks, then kill every child.

        Every call awaits the same shutdown, started by the first with its
        *grace*, and a caller that is cancelled leaves it running.
        """
        self._closed = True
        if self._closed_signal is not None and not self._closed_signal.done():
            self._closed_signal.set_result(None)
        if self._closing is None:
            self._closing = asyncio.create_task(self._shut_down(grace))
        await asyncio.shield(self._closing)

    async def _shut_down(self, grace: float) -> None:
        running = set(self._admitted)
        if running:
            await asyncio.wait(running, timeout=grace)
        await asyncio.get_running_loop().run_in_executor(self._threads, self._kill_every_child)
        # Every child is gone: a closed engine kept by its caller keeps no models.
        self._prepared = None
        self._threads.shutdown(wait=False, cancel_futures=True)
        # A conversion waiting for a count cancels it when the engine closes, if
        # it has not started: a count that is running can't be stopped.
        self._counting.shutdown(wait=False)

    # ----- a file -----

    async def _convert(self, file_path: str, options: dict[str, Any]) -> Any:
        total_pages = await self._count_pages(file_path)
        pages = pdf_runtime.capped_page_count(total_pages)
        if pages < total_pages:
            logger.warning(f"PDF has {total_pages} pages; processing only the first {pages} (max page cap)")
        chunks = pdf_runtime.plan_chunks(total_pages, self._settings.chunk_size)
        # One owner per conversion, not per path: the same file converted twice
        # at once is two files to share slots between.
        owner = object()

        joiner = self._backend.joiner(Path(file_path).name)

        if len(chunks) == 1:
            page_range, label = chunks[0]
            chunk = await self._process_chunk(file_path, page_range, label, pages, options, owner)
            return joiner.join([joiner.admit(chunk)])

        logger.info(f"Splitting {pages}-page PDF into {len(chunks)} chunks of ~{self._settings.chunk_size} pages")
        tasks = [
            asyncio.create_task(
                self._admitted_chunk(joiner, file_path, page_range, label, len(page_range), options, owner)
            )
            for page_range, label in chunks
        ]
        try:
            results = await asyncio.gather(*tasks)
        except BaseException:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        return joiner.join(results)

    async def _admitted_chunk(
        self,
        joiner: ChunkJoiner,
        file_path: str,
        page_range: list[int] | None,
        label: str,
        pages: int,
        options: dict[str, Any],
        owner: Hashable,
    ) -> Any:
        return joiner.admit(await self._process_chunk(file_path, page_range, label, pages, options, owner))

    async def _count_pages(self, file_path: str) -> int:
        """The PDF's page count, on the counting thread; ``PdfEngineClosed`` as soon as the engine closes.

        A count behind one that stalls in pdfium would otherwise wait for it,
        then run for a file the engine refuses, or run the file out of its
        deadline. A count that has not started is cancelled; one that is
        running ends on its own.
        """
        count = asyncio.get_running_loop().run_in_executor(self._counting, self._count_if_open, file_path)
        try:
            await asyncio.wait({count, self._closed_signal}, return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:
            if not count.cancel():
                # It ended as the caller was cancelled: nobody reads its outcome.
                _retrieve_outcome(count)
            raise
        # Closed, even if the count has also ended since: its outcome is for a
        # file the engine no longer converts.
        if self._closed_signal.done():
            if not count.cancel():
                _retrieve_outcome(count)
            raise PdfEngineClosed(f"The {self._backend.name} engine was closed during the conversion")
        try:
            return count.result()
        except FileNotFoundError:
            # pdfium names the path, which must not reach the task's error.
            raise FileNotFoundError(f"{Path(file_path).name} does not exist") from None

    def _count_if_open(self, file_path: str) -> int:
        """On the counting thread: a count that reaches it after close never reads the file."""
        if self._closed:
            raise PdfEngineClosed(f"The {self._backend.name} engine was closed during the conversion")
        return self._page_count(file_path)

    async def _process_chunk(
        self,
        file_path: str,
        page_range: list[int] | None,
        label: str,
        pages: int,
        options: dict[str, Any],
        owner: Hashable,
    ) -> Any:
        name = self._backend.name
        try:
            return await retry_with_backoff(
                lambda _attempt: self._convert_chunk(file_path, page_range, label, pages, options, owner),
                max_retries=self._settings.max_retries,
                base_delay=self._settings.retry_base_delay,
                task_description=f"{name} PDF {label} ({Path(file_path).name})",
                # A chunk over the memory ceiling is over it again every time,
                # and one past its child's limit took that time on its own slot.
                no_retry=(MemoryError, ChunkTimeoutError, PdfEngineClosed),
            )
        except Exception as exc:
            if isinstance(exc, PdfEngineClosed) or not caused_by(exc, MemoryError):
                raise
            raise MemoryError(f"{name} parse of {label} ran out of memory") from exc

    # ----- a chunk on a slot -----

    async def _convert_chunk(
        self,
        file_path: str,
        page_range: list[int] | None,
        label: str,
        pages: int,
        options: dict[str, Any],
        owner: Hashable,
    ) -> Any:
        name = self._backend.name
        slot = await self._free_slots.get(owner)
        recycle = False
        submission: asyncio.Future | None = None
        # Registered before the closed check, with no await between them: a
        # close either refuses this chunk or waits for it.
        ended = asyncio.get_running_loop().create_future()
        self._admitted.add(ended)
        try:
            if self._closed:
                raise PdfEngineClosed(f"The {name} engine is closed")
            args = self._backend.chunk_args(page_range, **options)
            submission = asyncio.get_running_loop().run_in_executor(self._threads, self._submit, slot, file_path, args)
            # Shielded: a cancelled caller leaves the submission to end, and the
            # recycle below waits for it.
            ready, submitted = await asyncio.shield(submission)
            child = asyncio.wrap_future(submitted)
            started_child = asyncio.wrap_future(ready)
            started_child.add_done_callback(_retrieve_outcome)
            # asyncio.wait never cancels the child's future: a timeout or a
            # cancelled caller leaves it to the recycle below.
            try:
                # A new child runs its initializer first, and Docling loads its
                # models there, one child at a time: that isn't the chunk's time.
                # The file's deadline still bounds it.
                await asyncio.wait({started_child})
                started = time.monotonic()
                done, _ = await asyncio.wait({child}, timeout=self._settings.child_timeout)
            except asyncio.CancelledError:
                child.add_done_callback(_retrieve_outcome)
                raise
            if child not in done:
                child.add_done_callback(_retrieve_outcome)
                raise ChunkTimeoutError(
                    f"{name} chunk {label} of {Path(file_path).name} ran past {self._settings.child_timeout}s"
                )
            result = child.result()
            logger.info(
                "PDF chunk converted",
                parser=name,
                path=file_path,
                chunk=label,
                pages=pages,
                seconds=round(time.monotonic() - started, 2),
            )
            return result
        except (TimeoutError, asyncio.CancelledError):
            recycle = True
            raise
        except Exception as exc:
            # The memory ceiling raises in the child and leaves it alive, with a
            # heap that need not shrink back below the limit: the next chunk on
            # it would fail for a reason that is not its own.
            if caused_by(exc, MemoryError):
                recycle = True
            if self._closed and not isinstance(exc, PdfEngineClosed):
                raise PdfEngineClosed(f"The {name} engine was closed during the conversion") from exc
            raise
        finally:
            self._admitted.discard(ended)
            ended.set_result(None)
            if recycle and submission is not None and not submission.done():
                # Still submitting: a recycle started now could rebuild the slot
                # before the submission takes its lock, which would then queue
                # this chunk on the new child, ahead of the next file's.
                submission.add_done_callback(functools.partial(self._recycle_after_submission, slot))
            elif recycle:
                self._recycle_later(slot)
            else:
                self._free_slots.put_nowait(slot)

    def _submit(self, slot: int, file_path: str, args: tuple[Any, ...]) -> tuple[Future, Future]:
        """Submit a chunk to the slot's child: ``(started, chunk)``, where *started* ends once the child is initialized."""
        with self._slot_locks[slot]:
            if self._closed:
                raise PdfEngineClosed(f"The {self._backend.name} engine is closed")
            executor = self._executors[slot]
            limit = self._settings.max_tasks_per_child
            # The child is replaced here once it has run its chunks, not by
            # ProcessPoolExecutor(max_tasks_per_child=...): that spawns the next
            # child on the executor's own thread, which dies without marking the
            # executor broken when the spawn fails. Here the failure raises.
            spent = limit is not None and self._submitted[slot] >= limit
            if executor is None or getattr(executor, "_broken", False) or spent:
                executor = self._replace_executor(slot)
            try:
                submitted = executor.submit(self._backend.child_convert, file_path, *args)
            except Exception:
                # A child that died starting can break the pool before its start
                # ends: the kill below would then hide that failure from
                # _child_started.
                with self._health_lock:
                    started = self._started_children[slot]
                    if started is not None and not _succeeded(started):
                        self._failed_rebuilds.add(slot)
                # submit() queues the chunk before it starts the child: a child
                # that can't start leaves it queued for whichever child starts
                # next. A fresh executor drops it.
                self._kill_slot(slot)
                raise
            self._submitted[slot] += 1
            return self._started_children[slot], submitted

    def _recycle_after_submission(self, slot: int, submission: asyncio.Future) -> None:
        if not submission.cancelled():
            submission.exception()
        self._recycle_later(slot)

    def _recycle_later(self, slot: int) -> None:
        task = asyncio.get_running_loop().create_task(self._recycle(slot))
        self._recycles.add(task)
        task.add_done_callback(self._recycles.discard)

    async def _recycle(self, slot: int) -> None:
        """Kill the slot's child and build its executor, then free the slot."""
        name = self._backend.name
        logger.warning(f"{name} slot {slot} did not end cleanly; killing its child before reuse")
        try:
            await asyncio.get_running_loop().run_in_executor(self._threads, self._rebuild, slot)
        except Exception:
            # Once closed, the threads are shut down and close killed every child.
            if not self._closed:
                logger.exception(f"Could not rebuild {name} slot {slot}; its next chunk tries again")
        finally:
            self._free_slots.put_nowait(slot)

    def _rebuild(self, slot: int) -> None:
        with self._slot_locks[slot]:
            if self._closed:
                self._kill_slot(slot)
                return
            self._replace_executor(slot)

    def _replace_executor(self, slot: int) -> ProcessPoolExecutor:
        """Kill the slot's child, if any, and give the slot a new executor. Hold the slot's lock."""
        self._kill_slot(slot)
        try:
            prepared_file, fds = self._write_prepared()
            self._prepared_files[slot] = prepared_file
            executor = self._new_executor(prepared_file, fds)
            self._executors[slot] = executor
            # Starts the child now: its initializer runs before this call, so the
            # call ends when the child is ready for chunks.
            started = executor.submit(os.getpid)
        except Exception:
            self._kill_slot(slot)
            with self._health_lock:
                self._failed_rebuilds.add(slot)
            raise
        with self._health_lock:
            self._started_children[slot] = started
        # After the slot holds it: a start that already ended runs this now.
        started.add_done_callback(functools.partial(self._child_started, slot, prepared_file))
        self._submitted[slot] = 0
        return executor

    def _write_prepared(self) -> tuple[str, list[int]]:
        """``prepared`` pickled for one child, in a file only this user can read, and the descriptors it names.

        Not passed through the pipe that starts the child: CPython writes it
        there while it keeps the child's end open, so a child that dies before
        reading it all (a full GPU, a memory kill) blocks the write for good,
        with the slot's lock held. Pickled again for each child: torch counts
        each pickle of a CUDA tensor as one handoff, to one reader.

        Written on the descriptor ``mkstemp`` returns and closed here on every
        path: ``os.fdopen`` can fail before or after it owns the descriptor, so
        a failure there could neither leave it nor close it again safely.
        """
        data, fds = pdf_runtime.pickle_prepared(self._prepared)
        fd, path = tempfile.mkstemp(prefix=f"openrag-{self._backend.name.lower()}-prepared-")
        try:
            try:
                view = memoryview(data)
                while view:
                    view = view[os.write(fd, view) :]
            finally:
                os.close(fd)
        except BaseException:
            _remove(path)
            raise
        return path, fds

    def _child_started(self, slot: int, prepared_file: str, started: Future) -> None:
        """The slot's health from how its child's start ended; a replaced child's start changes nothing."""
        _remove(prepared_file)
        self._record_start(slot, started)

    def _record_start(self, slot: int, started: Future) -> None:
        """Set the slot's health from how its child's start ended, unless that child was replaced."""
        with self._health_lock:
            if self._started_children[slot] is not started:
                return
            if _succeeded(started):
                self._failed_rebuilds.discard(slot)
            else:
                self._failed_rebuilds.add(slot)

    def _new_executor(self, prepared_file: str, fds: list[int]) -> ProcessPoolExecutor:
        return ProcessPoolExecutor(
            max_workers=1,
            initializer=pdf_runtime.init_child_from_file,
            initargs=(
                self._backend.child_init,
                prepared_file,
                pdf_runtime.PassedFds(fds),
                self._settings.memory_limit_mb,
                os.getpid(),
            ),
            mp_context=mp.get_context("spawn"),
        )

    def _kill_slot(self, slot: int) -> None:
        """Kill the slot's child and everything it started. Hold the slot's lock."""
        executor = self._executors[slot]
        self._executors[slot] = None
        with self._health_lock:
            # Its start may still end, in either way, after a replacement failed.
            self._started_children[slot] = None
        pdf_runtime.force_kill_executor(executor, logger)
        prepared_file = self._prepared_files[slot]
        self._prepared_files[slot] = None
        if prepared_file is not None:
            _remove(prepared_file)

    def _kill_every_child(self) -> None:
        for slot in range(self._settings.slots):
            with self._slot_locks[slot]:
                self._kill_slot(slot)


def _remove(path: str) -> None:
    """Remove a prepared file. Never raises: a kill pass, or a start's health, must not stop at it."""
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    except OSError:
        logger.warning(f"Could not remove the prepared file {path}", exc_info=True)


def _succeeded(started: Future) -> bool:
    """Whether a child's start has ended with the child initialized."""
    return started.done() and not started.cancelled() and started.exception() is None


def _retrieve_outcome(child: asyncio.Future) -> None:
    """Read the outcome of a child nobody waits for, so its error isn't reported as never retrieved."""
    if not child.cancelled():
        child.exception()


__all__ = ["EngineSettings", "LocalPdfEngine", "PdfBackend", "PdfEngineClosed"]
