import asyncio
import gc
import math
import os
import re
import threading
import time
from collections.abc import Hashable
from pathlib import Path

import pypdfium2
import ray
import torch
from core.config import load_config
from core.indexing.parsers.document_parser import BasePooledParser
from core.indexing.parsers.progress import report_parser_substage
from core.indexing.pdf_integrity import pdfium_page_count
from core.indexing.pdf_page_cap import pdf_page_cap
from core.models.document import (
    Document,
    DocumentType,
    ImageBlock,
    ProcessedDocument,
    TextBlock,
)
from core.utils.child_process import kill_process_group, tie_to_parent
from core.utils.exceptions import InvalidDocumentError
from core.utils.logging import get_logger
from core.utils.process_limits import apply_parse_memory_limit
from marker.converters.pdf import PdfConverter
from ray.exceptions import TaskCancelledError

from ..ray_utils import call_ray_actor_with_timeout, caused_by, find_cause, retry_with_backoff
from .fair_slots import FairSlotQueue

logger = get_logger()


def _force_kill_executor(executor, log) -> None:
    """SIGKILL an executor's worker processes, then shut it down.

    ``ProcessPoolExecutor.shutdown()`` only asks workers to exit *after* their
    current task finishes. A worker wedged on a pathological PDF never finishes,
    so a plain shutdown leaves it running — holding its pool slot and the GPU
    indefinitely (#659). Killing the OS processes directly is the only way to
    reclaim a wedged worker. ``ProcessPoolExecutor`` doesn't expose which
    process ran a given task, which is why ``MarkerWorker`` gives every slot its
    own single-process executor: killing one never touches another slot's parse.

    Each worker leads its own process group (``tie_to_parent``), and the whole
    group is killed, so nothing a worker started outlives it (#1167).
    """
    if executor is None:
        return
    # Snapshot before shutdown(): the shutdown machinery clears ``_processes``.
    procs = list(getattr(executor, "_processes", {}).values())
    for proc in procs:
        try:
            # A broken pool keeps its crashed child, already reaped: its pid may
            # belong to another process now. Nothing it started is left to
            # reclaim, since pdftext runs inside the child (``pdftext_workers``).
            if proc.exitcode is not None:
                continue
            kill_process_group(proc.pid)
        except Exception:  # noqa: BLE001 - one unkillable proc must not block the rest
            log.warning("Failed to kill Marker worker process", exc_info=True)
    try:
        executor.shutdown(wait=False, cancel_futures=True)
    except Exception:  # noqa: BLE001 - teardown is best-effort; a fresh pool follows
        log.warning("Failed to shut down Marker executor", exc_info=True)
    for proc in procs:
        try:
            proc.join(timeout=5)
        except Exception:  # noqa: BLE001 - a stuck join must not block the rebuild
            pass


def _marker_num_gpus(config) -> float:
    """Return Marker's Ray GPU reservation, falling back to CUDA detection.

    Ray scheduling must see GPU capacity before an actor can request a GPU
    fraction. If Ray cannot report cluster resources yet, use local CUDA
    availability as the fallback so single-node startup still honors the
    configured Marker GPU request.
    """
    requested_gpus = config.loader.marker_num_gpus
    if requested_gpus <= 0:
        return 0
    try:
        return requested_gpus if ray.cluster_resources().get("GPU", 0) > 0 else 0
    except Exception as exc:
        logger.warning("Failed to query Ray cluster GPU resources; falling back to CUDA check", error=str(exc))
        return requested_gpus if torch.cuda.is_available() else 0


#: Headroom the ceiling must leave above the child's baseline ``VmData`` before a
#: parse has room to work. Below this the limit is far more likely to be a
#: misconfiguration than a tight budget, so it is reported rather than left to
#: surface as a 100% Marker failure rate.
_MIN_PARSE_HEADROOM_MB = 256


#: Torch's CPU allocator reports a refused allocation as a ``RuntimeError`` with
#: this text, not as ``MemoryError`` — measured under ``RLIMIT_DATA`` with torch
#: 2.7.1. CUDA's out-of-memory error is also a ``RuntimeError`` subclass, but it is
#: a different failure (device memory, not this ceiling), so the match is on this
#: message and never on the type.
_TORCH_CPU_ALLOC_FAILURE = "DefaultCPUAllocator: can't allocate memory"


def _as_parse_memory_error(exc: BaseException) -> MemoryError | None:
    """The ``MemoryError`` a child failure stands for, or ``None``.

    Only the top-level exception *type* crosses the process pool back to the
    parent — ``concurrent.futures`` replaces the chain with a remote traceback —
    so the guards in ``_process_chunk`` see ``MemoryError`` only if the child
    raises exactly that. Two shapes would otherwise arrive as something else:
    torch's allocator ``RuntimeError``, and a ``MemoryError`` a library wrapped in
    its own exception. ``None`` when *exc* already is one, or is unrelated.
    """
    if isinstance(exc, MemoryError):
        return None
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, MemoryError) or (
            isinstance(current, RuntimeError) and _TORCH_CPU_ALLOC_FAILURE in str(current)
        ):
            return MemoryError(str(current))
        current = current.__cause__ or current.__context__
    return None


def _apply_parse_memory_limit(memory_limit_mb: int) -> None:
    """Cap what this child process may allocate, so one parse cannot take the pod.

    Runs in the slot's child process, which ``MarkerPool`` hands at most one chunk
    at a time — so with page chunking on each chunk runs under this bound rather
    than a whole document doing so. The limit is set once per child and persists
    across chunks until that child is recycled, so it is a per-*child* ceiling
    that each chunk shares, not a fresh allowance per chunk. A chunk that blows through it
    raises ``MemoryError`` in the process responsible instead of tripping a
    pod-level OOM kill that takes every file sharing the worker with it (#997).

    The limit covers the child's *whole* ``VmData`` — torch, Marker's startup
    allocations and the parse together — and Linux accepts a limit below what the
    process already uses, after which every allocation fails. The baseline is
    logged beside the ceiling and thin headroom is reported, because otherwise a
    plausible-looking value yields 100% Marker failures with nothing saying why.

    ``RLIMIT_DATA`` bounds the heap and private anonymous mappings. Deliberately
    not ``RLIMIT_AS``: that also counts file-backed mappings, so it would refuse
    the model weights and CUDA's device maps and break the parse outright.

    The ceiling is per process. Marker runs pdftext with one worker, which
    extracts text inside the child instead of starting processes, so one ceiling
    bounds a chunk's whole parse.

    Best-effort — a platform without ``RLIMIT_DATA``, or an existing limit
    below the request, must not stop the worker from starting.
    """
    apply_parse_memory_limit(
        memory_limit_mb,
        process="Marker child",
        setting="MARKER_PARSE_MEMORY_LIMIT_MB",
        min_headroom_mb=_MIN_PARSE_HEADROOM_MB,
    )


# How many times a pool-recycle retries after its own reset call is cancelled
# (rather than failing) before the worker slot is dropped for good.
_RECYCLE_CANCEL_RETRIES = 3
_RECYCLE_CANCEL_RETRY_DELAY = 0.5

#: Older ``MarkerPool`` actors have no ``convert_pdf``; warned about once.
_warned_about_older_pool = False


# The lowest high-res dpi _render_dpi_override lowers a page to: one pixel per
# point, below which body text stops being legible to OCR.
_MIN_RENDER_DPI = 72


def _render_dpi_override(file_path: str, page_range: list[int] | None, max_page_megapixels: float) -> dict[str, int]:
    """The dpi to render a chunk at when its largest page is over the cap (#1533).

    Marker renders every page of the chunk twice before parsing, at
    ``lowres_image_dpi`` and ``highres_image_dpi``, at the size the page box
    declares: nothing bounds the pixels but the file. A chunk whose largest page
    would exceed ``max_page_megapixels`` at the high dpi gets both lowered,
    keeping their ratio, so that page renders at the cap. One dpi applies to the
    whole chunk, as Marker renders it. Empty when the chunk fits, or the cap is 0.

    The high dpi never goes below ``_MIN_RENDER_DPI`` (72, one pixel per point):
    below it the text is too small to read, so a page that large renders above
    the cap, with a warning. Best-effort: a page box pypdfium2 cannot read
    leaves Marker's own dpi in place rather than fail a chunk Marker may parse.
    """
    if max_page_megapixels <= 0:
        return {}
    from marker.builders.document import DocumentBuilder

    high, low = DocumentBuilder.highres_image_dpi, DocumentBuilder.lowres_image_dpi
    try:
        pdf = pypdfium2.PdfDocument(file_path)
        try:
            indices = range(len(pdf)) if page_range is None else page_range
            largest = max((w * h for w, h in (pdf.get_page_size(i) for i in indices)), default=0.0)
        finally:
            pdf.close()
    except MemoryError:
        raise
    except Exception as exc:
        logger.warning(
            "Could not read the page sizes; rendering at Marker's own dpi",
            file_path=file_path,
            page_range=page_range,
            error=str(exc),
        )
        return {}
    max_pixels = max_page_megapixels * 1_000_000
    if largest <= 0 or largest * (high / 72) ** 2 <= max_pixels:
        return {}
    capped_high = int(72 * math.sqrt(max_pixels / largest))
    if capped_high < _MIN_RENDER_DPI:
        capped_high = _MIN_RENDER_DPI
        logger.warning(
            "Page too large to render under MARKER_MAX_PAGE_MEGAPIXELS at a readable dpi; rendering above it",
            file_path=file_path,
            page_points=largest,
            highres_image_dpi=capped_high,
            megapixels=round(largest * (capped_high / 72) ** 2 / 1_000_000, 1),
        )
    return {"highres_image_dpi": capped_high, "lowres_image_dpi": max(1, round(capped_high * low / high))}


#: zlib level of the PNGs the child sends. Lossless like any level; against
#: Pillow's default 6, about 3x faster for files about 20 % larger, which only
#: the caption model reads.
_PNG_COMPRESS_LEVEL = 1

#: Threads encoding one chunk's images. Pillow releases the GIL while zlib
#: compresses, so they run in parallel; the slot waits for the slowest batch.
_PNG_ENCODE_THREADS = 4


def _encode_images(images: dict) -> dict:
    """PNG-encode Marker's decoded images, dropping each as it is encoded (#1533).

    Runs in the child: what leaves it, crosses Ray twice and waits for the
    file's last chunk is then about the file's own size instead of several
    times its decoded pixels. The caption stage sends PNG bytes as they are. A
    figure that fails to encode is passed on decoded; the caption stage tries
    again and logs it, as before.

    The chunk's slot waits for this, so it is kept short: a fast zlib level,
    and a few threads (see the constants above).
    """
    from concurrent.futures import ThreadPoolExecutor

    from core.indexing.image_preprocessor import pil_to_png_bytes

    def encode(key: str, image: object) -> object:
        try:
            return pil_to_png_bytes(image, compress_level=_PNG_COMPRESS_LEVEL)
        except MemoryError:
            raise
        except Exception as exc:  # noqa: BLE001 - one unreadable figure must not fail the chunk
            logger.warning(f"Could not encode Marker image {key}; passing it on decoded: {exc}")
            return image

    if not images:
        return {}
    executor = ThreadPoolExecutor(max_workers=min(_PNG_ENCODE_THREADS, len(images)), thread_name_prefix="marker-png")
    try:
        # Each decoded image leaves the dict here; the executor drops its
        # reference once that image is encoded.
        futures = {key: executor.submit(encode, key, images.pop(key)) for key in list(images)}
        return {key: future.result() for key, future in futures.items()}
    finally:
        # After a MemoryError, the images still queued are not encoded.
        executor.shutdown(wait=True, cancel_futures=True)


@ray.remote
class MarkerWorker:
    def __init__(self):
        from core.config import load_config
        from core.utils.logging import get_logger

        self.logger = get_logger()
        self.config = load_config()
        self.page_sep = "[PAGE_SEP]"

        self._workers = self.config.loader.marker_max_processes

        self.converter_config = {
            "output_format": "markdown",
            "paginate_output": True,
            "page_separator": self.page_sep,
            # One worker: pdftext extracts in the slot child itself. With more,
            # it starts processes of its own, which do not die with the child
            # and each get a full memory ceiling (#1167). The slots already
            # parse chunks in parallel.
            "pdftext_workers": 1,
            # Surya passes disable= explicitly, which beats TQDM_DISABLE: honor
            # it here (non-empty = off, as tqdm reads it), and turn the bars
            # off with JSON logs even when TQDM_DISABLE was not set (#1297).
            "disable_tqdm": bool(os.environ.get("TQDM_DISABLE")) or self.config.verbose.format == "json",
        }
        if self.config.loader.marker_pdftext_workers > 1:
            self.logger.warning(
                f"MARKER_PDFTEXT_WORKERS={self.config.loader.marker_pdftext_workers} is ignored: "
                "Marker runs pdftext with one worker. Remove the setting."
            )
        os.environ["RAY_ADDRESS"] = "auto"

        # One single-process executor per slot. MarkerPool hands each slot to at
        # most one chunk at a time, so recycling a slot (cancel, timeout, broken
        # pool) kills only the child running that slot's chunk — never a
        # concurrent parse from another file on the same actor.
        self.executors = [None] * self._workers
        # Serializes a slot's submit vs. its teardown/rebuild: a parse timeout can
        # reset the slot from a worker thread while MarkerPool is resetting it too.
        self._executor_locks = [threading.Lock() for _ in range(self._workers)]
        self.init_resources()

    def init_resources(self):
        from marker.models import create_model_dict

        self.model_dict = create_model_dict()
        for v in self.model_dict.values():
            if hasattr(v.model, "share_memory"):
                v.model.share_memory()

        for slot in range(self._workers):
            self.setup_mp(slot)
        self.logger.info(f"MarkerWorker initialized with {self._workers} single-process executors")

    def setup_mp(self, slot: int, old_executor=None):
        """Initialize (or rebuild) the ProcessPoolExecutor backing one slot.

        We use ProcessPoolExecutor instead of multiprocessing.Pool because:
        - Ray actors run as daemon processes
        - Pool workers are daemonic by default and cannot spawn children
        - Libraries used in a parse may start processes of their own
        - ProcessPoolExecutor workers are non-daemon, allowing nested process creation

        ``old_executor`` guards against concurrent resets cascading: a timeout
        handler passes the executor it timed out on, and if the slot has already
        been recycled since then (its executor has moved on), we skip — otherwise
        the second handler would force-kill the fresh executor the first just
        built. ``None`` (init / explicit slot reset) always rebuilds.
        """
        from concurrent.futures import ProcessPoolExecutor

        import torch.multiprocessing as mp

        with self._executor_locks[slot]:
            if old_executor is not None and self.executors[slot] is not old_executor:
                # The slot was already recycled; nothing wedged to reclaim.
                return

            if self.executors[slot] is not None:
                # Force-kill: a wedged worker won't exit on a plain shutdown, so
                # it would keep holding its slot and the GPU (#659).
                self.logger.warning(f"Resetting ProcessPoolExecutor for slot {slot} (killing its worker process)")
                _force_kill_executor(self.executors[slot], self.logger)
                self.executors[slot] = None

            # Ensure spawn method for CUDA compatibility
            try:
                if mp.get_start_method(allow_none=True) != "spawn":
                    mp.set_start_method("spawn", force=True)
            except RuntimeError:
                self.logger.warning("Process start method already set, using existing method")

            self.executors[slot] = ProcessPoolExecutor(
                max_workers=1,
                initializer=self._worker_init,
                initargs=(self.model_dict, self.config.loader.marker_parse_memory_limit_mb, os.getpid()),
                mp_context=mp.get_context("spawn"),
                max_tasks_per_child=self.config.loader.marker_max_tasks_per_child,
            )
            self.logger.debug(f"MarkerWorker slot {slot} executor ready")

    @staticmethod
    def _worker_init(model_dict, memory_limit_mb: int = 0, parent_pid: int | None = None):
        global worker_model_dict
        # First, so a child whose actor is already gone exits before loading
        # anything, and one whose actor dies later dies with it (#1167).
        if parent_pid is not None:
            tie_to_parent(parent_pid)
        worker_model_dict = model_dict
        # Logged before the ceiling, like `_apply_parse_memory_limit`'s own lines:
        # under a tight limit the log call's allocation could raise MemoryError,
        # and nothing catches it in the pool initializer.
        logger.debug("Worker initialized with model dictionary")
        _apply_parse_memory_limit(memory_limit_mb)

    @staticmethod
    def _process_pdf(file_path, config, max_page_megapixels: float = 0):
        """Convert one chunk in the slot's child: ``(markdown, {key: PNG bytes})``."""
        global worker_model_dict

        page_range = config.get("page_range")
        if page_range is not None:
            label = f"[p{page_range[0]}-{page_range[-1]}]"
        else:
            label = "(all pages)"

        try:
            logger.debug("Processing PDF", path=file_path, label=label)
            dpi_override = _render_dpi_override(file_path, page_range, max_page_megapixels)
            if dpi_override:
                logger.info(
                    "Rendering oversized pages at a lower dpi",
                    path=file_path,
                    label=label,
                    max_page_megapixels=max_page_megapixels,
                    **dpi_override,
                )
                config = {**config, **dpi_override}
            converter = PdfConverter(
                artifact_dict=worker_model_dict,
                config=config,
            )
            render = converter(file_path)
            return render.markdown, _encode_images(render.images)
        except Exception as e:
            logger.exception("Error processing PDF", path=file_path, label=label, error=str(e))
            ceiling = _as_parse_memory_error(e)
            if ceiling is not None:
                raise ceiling from e
            raise
        finally:
            gc.collect()
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
                torch.cuda.ipc_collect()

    async def process_pdf(
        self, file_path: str, page_range: list[int] | None = None, *, slot: int, extract_images: bool = True
    ):
        from concurrent.futures import TimeoutError as FuturesTimeoutError

        converter_config = self.converter_config.copy()
        if page_range is not None:
            converter_config["page_range"] = page_range
        # Marker's renderer reads it: no image is cropped, encoded or sent back
        # for a file whose images nothing will caption (#1533).
        converter_config["extract_images"] = extract_images
        max_page_megapixels = self.config.loader.marker_max_page_megapixels

        loop = asyncio.get_event_loop()
        # Expires before the bounds wrapping this call, so the recycle below
        # actually runs instead of being cancelled from outside (#894).
        timeout = self.config.loader.marker_child_timeout

        # Runs on the event loop's default thread pool, whose threads live as
        # long as the actor. A slot's child is started either here by
        # ``submit``, or by the executor's manager thread when it replaces a
        # child after ``max_tasks_per_child``; both threads outlive the child.
        # The child is tied to the thread that started it (``tie_to_parent``):
        # a short-lived thread would take the child with it when it ends.
        def run_with_timeout():
            with self._executor_locks[slot]:
                current_executor = self.executors[slot]
                future = current_executor.submit(self._process_pdf, file_path, converter_config, max_page_megapixels)
            try:
                result = future.result(timeout=timeout)
                return result
            except FuturesTimeoutError:
                # The child is still computing on the GPU and won't stop on its
                # own; recycle this slot's executor to reclaim it so the slot
                # isn't lost forever (#659). Other slots keep parsing. Pass the
                # executor we timed out on so a concurrent reset of this slot
                # can't kill an executor that was already rebuilt in the meantime.
                self.logger.exception(
                    "MarkerWorker child process timed out; recycling its slot",
                    path=file_path,
                    slot=slot,
                )
                self.setup_mp(slot, old_executor=current_executor)
                raise
            except Exception:
                self.logger.exception("Error processing with MarkerWorker", path=file_path)
                raise

        return await loop.run_in_executor(None, run_with_timeout)

    def is_pool_broken(self, slot: int):
        # ProcessPoolExecutor auto-replaces dead/finished workers on next
        # submit(), so counting live processes is unreliable and unnecessary.
        # Only a None or shut-down executor requires reinitialization.
        executor = self.executors[slot]
        return executor is None or bool(getattr(executor, "_broken", False))

    def __del__(self):
        """Clean up every slot's ProcessPoolExecutor on actor destruction.

        Force-kill so a worker still wedged on a parse doesn't outlive the actor
        and keep holding the GPU (#659).
        """
        for executor in getattr(self, "executors", None) or []:
            if executor:
                try:
                    _force_kill_executor(executor, self.logger)
                except Exception:
                    pass  # Best effort cleanup


@ray.remote(max_restarts=5)
class MarkerPool:
    def __init__(self):
        from core.config import load_config
        from core.utils.logging import get_logger

        self.logger = get_logger()
        self.config = load_config()
        self.max_processes = self.config.loader.marker_max_processes
        self.pool_size = self.config.loader.marker_pool_size
        self.actors = [
            MarkerWorker.options(num_gpus=_marker_num_gpus(self.config), max_restarts=5).remote()
            for _ in range(self.pool_size)
        ]
        # A slot is ``(actor, slot index)``: the index picks that actor's
        # single-process executor, so a slot recycle only touches its own child.
        # Shared between files, not first come first served: a 575-page PDF's
        # 58 chunks held every slot until it was done, in front of every file
        # that came after it (#1534). The file that started first keeps one
        # slot; the others go to the file with the fewest chunks left.
        self._queue: FairSlotQueue[tuple[ray.actor.ActorHandle, int]] = FairSlotQueue()

        for slot in range(self.max_processes):
            for actor in self.actors:
                self._queue.put_nowait((actor, slot))

        self.logger.info(
            f"Marker pool: {self.pool_size} actors × {self.max_processes} slots = "
            f"{self.pool_size * self.max_processes} PDF concurrency"
        )

    @staticmethod
    def _get_page_count(file_path: str) -> int:
        """Raises ``InvalidDocumentError`` for a file pdfium cannot open, which
        Marker could not parse either: before a slot is taken and outside the
        retries, since the same bytes fail the same way every time."""
        return pdfium_page_count(file_path)

    @staticmethod
    def _create_chunks(page_count: int, chunk_size: int) -> list[tuple[list[int], str]]:
        if page_count <= chunk_size:
            return [(list(range(page_count)), f"({page_count}p)")]
        chunks = []
        for start in range(0, page_count, chunk_size):
            end = min(start + chunk_size, page_count)
            page_range = list(range(start, end))
            label = f"[p{start}-{end - 1}]"
            chunks.append((page_range, label))
        return chunks

    async def _check_pool_broken(self, worker):
        actor, slot = worker
        return await call_ray_actor_with_timeout(
            actor.is_pool_broken.remote(slot),
            timeout=self.config.loader.marker_timeout,
            task_description=f"MarkerWorker slot {slot} health check",
        )

    async def _reset_worker_pool(self, worker):
        actor, slot = worker
        return await call_ray_actor_with_timeout(
            actor.setup_mp.remote(slot),
            timeout=self.config.loader.marker_timeout,
            task_description=f"MarkerWorker slot {slot} reset",
        )

    async def ensure_worker_pool_healthy(self, worker):
        if await self._check_pool_broken(worker):
            self.logger.warning(f"Worker ProcessPoolExecutor for slot {worker[1]} is broken. Reinitializing it...")
            await self._reset_worker_pool(worker)

    async def _run_chunk(
        self, worker, file_path: str, page_range: list[int] | None, label: str, *, extract_images: bool = True
    ):
        actor, slot = worker
        return await call_ray_actor_with_timeout(
            actor.process_pdf.remote(file_path, page_range=page_range, slot=slot, extract_images=extract_images),
            timeout=self.config.loader.marker_timeout,
            task_description=f"MarkerPool PDF {label} ({Path(file_path).name})",
        )

    async def _recycle_and_release(self, worker, label: str):
        """Rebuild a slot's executor before handing the slot back.

        Runs after a timed-out or cancelled ``_run_chunk``: ``run_in_executor``
        isn't cancellable, so the child may still be parsing when we get here.
        Recycling first (kills the slot's child, rebuilds its executor) stops the
        next dispatched chunk from landing on a slot still busy with this one
        (#723). Other slots on the same actor are untouched.

        A cancel delivered to the reset call itself (the same delete that is
        tearing down this chunk can recursively cancel it) is not a failed
        reset, so it is retried instead of dropping the slot. If recycling
        genuinely keeps failing, the worker is never returned to ``_queue`` —
        a slot silently lost is safer than one that might still be busy. It
        is ``discard``-ed instead, so the chunk's file stops being charged
        for a slot it no longer holds.
        """
        for cancel_attempt in range(_RECYCLE_CANCEL_RETRIES + 1):
            try:
                await retry_with_backoff(
                    lambda _i: self._reset_worker_pool(worker),
                    max_retries=self.config.loader.marker_max_task_retry,
                    base_delay=self.config.loader.marker_retry_base_delay,
                    task_description=f"MarkerWorker recycle after {label}",
                )
            except (asyncio.CancelledError, TaskCancelledError):
                if cancel_attempt >= _RECYCLE_CANCEL_RETRIES:
                    self.logger.exception(
                        f"MarkerWorker recycle after {label} kept getting cancelled; dropping its slot"
                    )
                    # Uncharge the chunk's file: the slot is gone, not held.
                    self._queue.discard(worker)
                    return
                self.logger.warning(f"MarkerWorker recycle after {label} was cancelled; retrying")
                await asyncio.sleep(_RECYCLE_CANCEL_RETRY_DELAY)
                continue
            except Exception:
                self.logger.exception(f"MarkerWorker recycle after {label} failed; dropping its slot")
                self._queue.discard(worker)
                return
            break

        await self._queue.put(worker)
        self.logger.debug(f"MarkerWorker returned to pool for {label}")

    async def _process_chunk(
        self,
        file_path: str,
        page_range: list[int] | None,
        label: str,
        *,
        extract_images: bool = True,
        owner: Hashable | None = None,
    ):
        """Acquire a worker slot, process a PDF chunk, and release the slot.

        A fresh worker is acquired per attempt so a flaky worker can be
        sidestepped and ``ensure_worker_pool_healthy`` re-runs each time.
        Retries are handled by ``retry_with_backoff``. ``owner`` is the
        conversion the chunk belongs to: slots are shared fairly between owners.
        """
        owner = object() if owner is None else owner

        async def attempt(_i: int):
            worker = await self._queue.get(owner)
            completed = False
            child_may_still_run = False
            try:
                self.logger.info(f"MarkerWorker allocated for {label}")
                await self.ensure_worker_pool_healthy(worker)
                result = await self._run_chunk(worker, file_path, page_range, label, extract_images=extract_images)
                completed = True
                return result
            except (TimeoutError, asyncio.CancelledError, TaskCancelledError):
                child_may_still_run = True
                raise
            except Exception as exc:
                # The parse ceiling (#997) is the one failure that leaves the child
                # *alive*: it raises inside the child rather than killing it, and
                # freeing the objects afterwards need not bring VmData back below
                # the limit — one long-lived allocation near the top of the heap
                # keeps it from shrinking. Returning this slot to the pool would
                # hand the next, innocent chunk a child that fails for a reason
                # that is not its own, so recycle it the way a timeout does.
                #
                # Matched through the cause chain, not with `except MemoryError`:
                # the child's error reaches here as RayTaskError(MemoryError),
                # which `call_ray_actor_with_timeout` re-raises as RuntimeError
                # with the Ray error only as __cause__. A bare isinstance check
                # never fires in production, however well it passes in a test
                # that raises MemoryError directly.
                if caused_by(exc, MemoryError):
                    child_may_still_run = True
                raise
            finally:
                if completed:
                    await self._queue.put(worker)
                    self.logger.debug(f"MarkerWorker returned to pool for {label}")
                elif child_may_still_run:
                    self.logger.warning(f"MarkerWorker for {label} did not complete cleanly; recycling before reuse")
                    asyncio.create_task(self._recycle_and_release(worker, label))
                else:
                    # An ordinary exception (a parse error, or an OOM the kernel
                    # resolved by killing the child) means the child already
                    # stopped on its own; nothing to reclaim, and a recycle would
                    # only cost a respawn of the slot's child. The parse ceiling's
                    # MemoryError is handled above precisely because it is the one
                    # case where the child survives.
                    await self._queue.put(worker)
                    self.logger.debug(f"MarkerWorker returned to pool for {label} without recycling")

        try:
            return await retry_with_backoff(
                attempt,
                max_retries=self.config.loader.marker_max_task_retry,
                base_delay=self.config.loader.marker_retry_base_delay,
                task_description=f"MarkerPool PDF {label} ({Path(file_path).name})",
                # A chunk over the ceiling is over it again every time, so retrying
                # costs ~4x the parse plus backoff and ends with the same error.
                no_retry=(MemoryError,),
            )
        except Exception as exc:
            # Raise the type itself: this exception crosses one more actor
            # boundary to `MarkerLoader`, and Ray carries the type across but
            # not `__cause__`, so a RuntimeError caused by a MemoryError arrives
            # there as a plain RuntimeError.
            if not caused_by(exc, MemoryError):
                raise
            raise MemoryError(f"Marker parse of {label} ran out of memory") from exc

    async def process_pdf(self, file_path: str):
        """``convert_pdf`` with images extracted: the call of loaders from before it."""
        return await self.convert_pdf(file_path)

    async def convert_pdf(self, file_path: str, *, extract_images: bool = True):
        """Convert a PDF: ``(markdown, {key: PNG bytes})``, in page order.

        ``extract_images`` False skips Marker's image extraction for a file whose
        images nothing will caption (#1533). A new method rather than a keyword
        on ``process_pdf``: the pool is detached, so a loader can meet one from
        an earlier release, whose handle has no ``convert_pdf`` (Ray builds it
        from the running actor). ``MarkerLoader`` checks for it and falls back.
        """
        chunk_size = self.config.loader.marker_chunk_size
        # One owner per conversion, not per path: the same file converted twice
        # at once is two files to share slots between.
        owner = object()

        # Off the loop, which every other chunk's bookkeeping runs on.
        total_pages = await asyncio.to_thread(self._get_page_count, file_path)
        cap = pdf_page_cap()
        capped = cap is not None and total_pages > cap
        if capped:
            self.logger.warning(f"PDF has {total_pages} pages; processing only the first {cap} (max page cap)")
        page_count = cap if capped else total_pages

        if chunk_size <= 0:
            # When capped, restrict to the first page_count pages instead of all.
            page_range = list(range(page_count)) if capped else None
            label = f"(first {page_count}p)" if capped else "(all pages)"
            return await self._process_chunk(
                file_path, page_range=page_range, label=label, extract_images=extract_images, owner=owner
            )

        chunks = self._create_chunks(page_count, chunk_size)

        if len(chunks) == 1:
            page_range, label = chunks[0]
            # When capped, the single chunk only covers the first page_count pages,
            # so pass that explicit range — page_range=None would process the whole
            # file and bypass the cap. Uncapped, None means "all pages".
            return await self._process_chunk(
                file_path,
                page_range=(page_range if capped else None),
                label=label,
                extract_images=extract_images,
                owner=owner,
            )

        self.logger.info(
            f"Splitting {page_count}-page PDF into {len(chunks)} chunks of ~{chunk_size} pages for parallel processing"
        )

        tasks = [
            asyncio.create_task(
                self._process_chunk(file_path, page_range, label, extract_images=extract_images, owner=owner)
            )
            for page_range, label in chunks
        ]
        try:
            results = await asyncio.gather(*tasks)
        except Exception:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise

        # Reassemble: concatenate markdown in order, merge image dicts
        all_markdown = []
        all_images = {}
        for markdown, images in results:
            all_markdown.append(markdown)
            all_images.update(images)

        combined_markdown = "\n\n".join(all_markdown)
        return combined_markdown, all_images


_MARKER_KEY_PAGE_RE = re.compile(r"_page_(\d+)_")


def _marker_key_to_page(key: str) -> int | None:
    """Extract the 1-indexed page number from a Marker image key.

    Marker emits keys like ``_page_0_Picture_1.jpeg`` (0-indexed). We
    return ``N + 1`` so callers see 1-indexed pages aligned with the
    ``[PAGE_N]`` markers produced by the post-processing step.
    Returns ``None`` if the key doesn't match the expected pattern.
    """
    match = _MARKER_KEY_PAGE_RE.search(key)
    if match is None:
        return None
    try:
        return int(match.group(1)) + 1
    except (TypeError, ValueError):
        return None


class MarkerLoader(BasePooledParser):
    """Public ``BasePooledParser`` facade for the Marker Ray pool.

    Holds a handle to the named ``MarkerPool`` Ray actor and dispatches
    each ``parse()`` call to it. Marker requires a file path on disk, so
    ``Document.raw_bytes`` is materialized to a temporary file (via
    ``Document.as_temporary_file``) before handoff.

    Output: one ``TextBlock`` per page (1-indexed ``page_number``) plus
    one ``ImageBlock`` per Marker image. Each ``ImageBlock`` carries the
    ``![](key)`` markdown ref in ``metadata['markdown_ref']`` so a
    downstream caption stage can substitute the wrapped caption back
    into the markdown by string match. Captioning is not done here —
    see :class:`ImageBlock` for the parser→caption contract.
    """

    PAGE_SEP = "[PAGE_SEP]"
    # The page is read with int(), which refuses more than 4,300 digits, and the
    # PDF's own text can contain ``{N}[PAGE_SEP]``: a number no page count reaches
    # leaves it plain text, as ``PAGE_RE`` does for ``[PAGE_N]``.
    _PAGE_MARKER_RE = re.compile(r"\{(\d{1,9})\}" + re.escape(PAGE_SEP))

    def __init__(self) -> None:
        self.config = load_config()

    def _pool(self) -> MarkerPool:
        """Look up the named ``MarkerPool`` actor; call once per dispatch.

        Never cached: this loader lives as long as its indexer worker, and
        ``POST /actors/MarkerPool/restart`` replaces the pool with a new actor,
        so a cached handle would keep dispatching to the killed one. Store the
        result before calling a method on it: Ray's ``ActorMethod`` holds its
        handle weakly, so ``self._pool().process_pdf.remote()`` raises
        "Lost reference to actor".
        """
        # Lazily create the pool if bootstrap didn't (it only pre-warms the
        # globally-configured PDF backend; a preset can select marker even when
        # the global default is docling — see #569/#575).
        from services.workers.bootstrap import get_or_create_actor

        return get_or_create_actor("MarkerPool", MarkerPool, lifetime="detached")

    def supported_types(self) -> list[str]:
        return [DocumentType.PDF.value]

    async def parse(self, document: Document) -> ProcessedDocument:
        if not document.raw_bytes:
            return ProcessedDocument(
                document_id=document.id,
                metadata=dict(document.metadata),
            )

        report_parser_substage("parse.convert", "Converting PDF with Marker")
        async with document.as_temporary_file() as path:
            markdown, images = await self._dispatch(str(path), extract_images=document.extract_images)

        # Splitting the markdown of a long PDF runs off the loop, which also
        # renews the leases of every other file on this worker.
        pages, image_blocks = await asyncio.to_thread(self._postprocess, markdown, images)
        text_blocks = [TextBlock(text=text, page_number=page) for page, text in pages]

        return ProcessedDocument(
            document_id=document.id,
            text_blocks=text_blocks,
            images=image_blocks,
            metadata=dict(document.metadata),
            page_count=pages[-1][0] if pages else 0,
        )

    # ----- helpers -----

    def _postprocess(self, markdown: str, images: dict) -> tuple[list[tuple[int, str]], list[ImageBlock]]:
        return self._split_pages(markdown), self._build_image_blocks(images)

    async def _convert_pdf(self, file_path: str, *, extract_images: bool = True):
        global _warned_about_older_pool

        pool = self._pool()
        # A detached pool from an earlier release has no ``convert_pdf``, and
        # Ray builds the handle from the running actor: ask it the old way. It
        # extracts every image, decoded, as before (#1533).
        convert_pdf = getattr(pool, "convert_pdf", None)
        if convert_pdf is not None:
            call = convert_pdf.remote(file_path, extract_images=extract_images)
        else:
            if not _warned_about_older_pool:
                _warned_about_older_pool = True
                logger.warning(
                    "MarkerPool predates convert_pdf: it extracts every image, decoded. "
                    "Restart it (POST /actors/MarkerPool/restart) to apply the image memory fixes of #1533."
                )
            call = pool.process_pdf.remote(file_path)
        try:
            return await call_ray_actor_with_timeout(
                call,
                timeout=self.config.loader.marker_timeout,
                # The name, not the path: this ends up in the task's error.
                task_description=f"MarkerLoader PDF loading ({Path(file_path).name})",
            )
        except Exception as exc:
            # The pool found the file unreadable. Raise that error itself, not
            # the Ray wrapper around it: a RuntimeError a client cannot tell from
            # an outage, which re-sending the same bytes would never get past.
            invalid = find_cause(exc, InvalidDocumentError)
            if invalid is not None:
                raise InvalidDocumentError(invalid.message, code=invalid.code) from exc
            # The Ray wrapper's message names the remote cause, but only as
            # "MemoryError" at the end of a chain of task names. Name the memory
            # failure up front, and the setting that decides it, so an admin
            # can act from the jobs view.
            if not caused_by(exc, MemoryError):
                raise
            raise MemoryError(self._out_of_memory_message()) from exc

    def _out_of_memory_message(self) -> str:
        limit_mb = self.config.loader.marker_parse_memory_limit_mb
        if limit_mb > 0:
            return (
                "Marker ran out of memory parsing this PDF: the parse exceeded "
                f"MARKER_PARSE_MEMORY_LIMIT_MB={limit_mb} MiB. Raise that limit to index this file."
            )
        return "Marker ran out of memory parsing this PDF."

    async def _dispatch(self, file_path: str, *, extract_images: bool = True) -> tuple[str, dict]:
        start = time.time()
        try:
            markdown, images = await self._convert_pdf(file_path, extract_images=extract_images)
            if not markdown:
                raise RuntimeError("Marker returned no Markdown for this PDF.")
            duration = time.time() - start
            logger.info(f"Processed {file_path} in {duration:.2f}s")
            return markdown, images or {}
        except InvalidDocumentError:
            # The file's outcome, not an error of the parser: the task's failure
            # report logs it, without a traceback.
            raise
        except Exception:
            logger.exception("Error in MarkerLoader.parse", path=file_path)
            raise

    @staticmethod
    def _build_image_blocks(images: dict) -> list[ImageBlock]:
        """Convert Marker's ``{key: image}`` dict into ``ImageBlock``s.

        Each block records the ``![](key)`` markdown ref in
        ``metadata['markdown_ref']`` so a downstream caption stage can
        substitute the wrapped caption back into the text. The page
        number is parsed from Marker's key format
        (``_page_{N}_Picture_{i}.{ext}``) and stored 1-indexed to match
        the ``[PAGE_N]`` markers in the post-processed markdown.

        The pool sends each image PNG-encoded (``_encode_images``), so it
        goes to ``image_bytes``, which the caption stage sends as it is. A pool
        from an earlier release sends it decoded: it goes to ``pil_image``,
        which the caption stage encodes. Either way the images only exist
        when the file will be captioned (``Document.extract_images``).
        """
        blocks: list[ImageBlock] = []
        for key, image in images.items():
            payload = {"image_bytes": image} if isinstance(image, bytes) else {"pil_image": image}
            blocks.append(
                ImageBlock(
                    **payload,
                    page_number=_marker_key_to_page(str(key)),
                    mime_type="image/png",
                    metadata={"markdown_ref": f"![]({key})", "marker_key": str(key)},
                )
            )
        return blocks

    @classmethod
    def _split_pages(cls, markdown: str) -> list[tuple[int, str]]:
        """Clean Marker output and split it into ``[(page_number, text), …]``.

        Marker emits ``<page1>{1}[PAGE_SEP]<page2>{2}[PAGE_SEP]…``. We
        drop the leading ``[PAGE_SEP]`` segment (Marker prefixes one),
        strip ``<br>``, then split on each ``{N}[PAGE_SEP]`` marker —
        the captured ``N`` is the 1-indexed page that just ended.

        Blank pages are preserved (text=``""``) so ``page_number`` and
        ``page_count`` reflect the source document, not just the
        non-empty subset. Trailing text after the last marker (rare) is
        assigned to ``last_page + 1``. Markdown with no markers collapses
        to a single page-1 entry.
        """
        if markdown is None:
            return []
        if cls.PAGE_SEP in markdown:
            markdown = markdown.split(cls.PAGE_SEP, 1)[1]
        markdown = markdown.replace("<br>", "")

        matches = list(cls._PAGE_MARKER_RE.finditer(markdown))
        has_trailing_page = bool(markdown[matches[-1].end() :].strip()) if matches else bool(markdown.strip())
        total_pages = len(matches) + int(has_trailing_page and bool(matches))
        if not matches and markdown.strip():
            total_pages = 1
        if total_pages:
            report_parser_substage("parse.text", "Extracting page text", progress=0, total=total_pages)

        pairs: list[tuple[int, str]] = []
        cursor = 0
        last_page = 0
        for index, match in enumerate(matches, start=1):
            page = int(match.group(1))
            text = markdown[cursor : match.start()].strip()
            pairs.append((page, text))
            cursor = match.end()
            last_page = page
            report_parser_substage("parse.text", "Extracting page text", progress=index, total=total_pages)
        tail = markdown[cursor:].strip()
        if tail:
            pairs.append((last_page + 1, tail))
            report_parser_substage("parse.text", "Extracting page text", progress=len(pairs), total=total_pages)
        elif not pairs and markdown.strip():
            pairs.append((1, markdown.strip()))
        return pairs
