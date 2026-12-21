"""What a Marker conversion needs, without Ray.

The converter settings, the models, the child process's initializer and
conversion function, and the memory ceiling; the page count, chunking and the
force-kill of a wedged child come from ``pdf_runtime``. ``MarkerWorker`` and
``MarkerPool`` run them in Ray actors; an engine running in its own process
imports them from here without Ray.
"""

from __future__ import annotations

import gc
import math
import os
import re
import threading
from collections import deque
from typing import Any

import pypdfium2
import torch
from core.utils.child_process import tie_to_parent
from core.utils.logging import get_logger
from core.utils.process_limits import apply_parse_memory_limit, child_vmdata_mb
from marker.converters.pdf import PdfConverter

from .pdf_runtime import as_parse_memory_error

logger = get_logger()

#: Marker ends each page with ``{N}`` and this separator (``paginate_output``).
PAGE_SEP = "[PAGE_SEP]"


#: Headroom the ceiling must leave above the child's baseline ``VmData`` before a
#: parse has room to work. Below this the limit is far more likely to be a
#: misconfiguration than a tight budget, so it is reported rather than left to
#: surface as a 100% Marker failure rate.
_MIN_PARSE_HEADROOM_MB = 256

#: How often the child reads its ``VmData`` while a chunk converts. Reading
#: ``/proc/self/status`` takes microseconds; a spike shorter than this can be
#: missed, which a ceiling chosen from these numbers covers with its headroom.
_VMDATA_SAMPLE_SECONDS = 0.2

#: The ceiling this child runs under, in MiB (0: none), for its log lines.
_child_memory_limit_mb = 0


def converter_config(config: Any) -> dict[str, Any]:
    """The settings every Marker conversion of this deployment runs with."""
    return {
        "output_format": "markdown",
        "paginate_output": True,
        "page_separator": PAGE_SEP,
        # One worker: pdftext extracts in the slot child itself. With more,
        # it starts processes of its own, which do not die with the child
        # and each get a full memory ceiling (#1167). The slots already
        # parse chunks in parallel.
        "pdftext_workers": 1,
        # Surya passes disable= explicitly, which beats TQDM_DISABLE: honor
        # it here (non-empty = off, as tqdm reads it), and turn the bars
        # off with JSON logs even when TQDM_DISABLE was not set (#1297).
        "disable_tqdm": bool(os.environ.get("TQDM_DISABLE")) or config.verbose.format == "json",
    }


def join_chunks(results: list[tuple[str, dict]]) -> tuple[str, dict]:
    """The chunks' markdown in page order, and all their images."""
    all_markdown = []
    all_images = {}
    for markdown, images in results:
        all_markdown.append(markdown)
        all_images.update(images)
    return "\n\n".join(all_markdown), all_images


#: Pillow keeps a pixel in at most 4 bytes, whatever its mode and bands.
_MAX_BYTES_PER_PIXEL = 4
#: A ref Marker writes for an image it extracted: ``![](_page_{N}_{BlockType}_{id}.{ext})``.
#: Only that grammar, so a candidate can't run into the next ``![](`` and a run of
#: unclosed refs is scanned once, not once per ref.
_MARKER_IMAGE_REF_RE = re.compile(r"!\[\]\((_page_\d+_[A-Za-z]+_\d+\.[A-Za-z0-9]+)\)")
#: A line that opens a Markdown code fence: a backtick fence's info string has no backtick.
_FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}(?=[^`]*$)|~{3,})")
#: A line that can close one: the fence, then only spaces or tabs.
_FENCE_CLOSE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})[ \t]*$")
_BACKTICK_RUN_RE = re.compile(r"`+")


def _image_size(image: object) -> int | None:
    """Bytes an image holds, or ``None`` when that can't be told.

    Its PNG length; for one passed on decoded (see ``_encode_images``), its
    pixels at the most bytes Pillow stores one in, so it can't count for less
    than it holds.
    """
    if isinstance(image, bytes):
        return len(image)
    size = getattr(image, "size", None)
    if isinstance(size, tuple) and len(size) == 2 and all(isinstance(side, int) for side in size):
        return size[0] * size[1] * _MAX_BYTES_PER_PIXEL
    return None


def _inline_code_spans(line: str) -> list[tuple[int, int]]:
    """The inline code spans of *line*, as ``(start, end)``.

    A span is a run of backticks, then the next run of as many; a run with no
    such match is plain text. Each run is looked at once, so a line of many
    unmatched runs isn't scanned again from each of them.
    """
    runs = [(match.start(), match.end()) for match in _BACKTICK_RUN_RE.finditer(line)]
    later: dict[int, deque[int]] = {}
    for index, (start, end) in enumerate(runs):
        later.setdefault(end - start, deque()).append(index)
    spans = []
    index = 0
    while index < len(runs):
        start, end = runs[index]
        candidates = later[end - start]
        while candidates and candidates[0] <= index:
            candidates.popleft()
        if not candidates:
            index += 1
            continue
        closer = candidates.popleft()
        spans.append((start, runs[closer][1]))
        index = closer + 1
    return spans


def _strip_image_refs(markdown: str, keys: set[str]) -> str:
    """*markdown* without Marker's refs to *keys*, except inside code (#1533).

    Marker writes its refs as blocks, never in code, so a ref-shaped text in a
    fenced block or an inline code span is the document's own and stays. The
    scan goes line by line: a code span broken across lines isn't seen as one.
    """
    if not keys:
        return markdown

    def drop(match: re.Match) -> str:
        return "" if match.group(1) in keys else match.group(0)

    lines = markdown.split("\n")
    fence = None
    for index, line in enumerate(lines):
        if fence is not None:
            closing = _FENCE_CLOSE_RE.match(line)
            if closing and closing.group(1)[0] == fence[0] and len(closing.group(1)) >= len(fence):
                fence = None
            continue
        opening = _FENCE_OPEN_RE.match(line)
        if opening:
            fence = opening.group(1)
            continue
        rebuilt = []
        position = 0
        for start, end in _inline_code_spans(line):
            rebuilt.append(_MARKER_IMAGE_REF_RE.sub(drop, line[position:start]))
            rebuilt.append(line[start:end])
            position = end
        rebuilt.append(_MARKER_IMAGE_REF_RE.sub(drop, line[position:]))
        lines[index] = "".join(rebuilt)
    return "\n".join(lines)


class ImageBudget:
    """The image bytes one document keeps, counted as its page ranges complete (#1533).

    Every range's images otherwise wait in memory until the document's last
    range completes. ``admit`` runs on each range's result as it completes:
    while the images fit under ``max_mb``, the range keeps them; a range whose
    images would go over it keeps only its markdown, without their refs, and its
    images are released there and then. First come in completion order;
    ``join`` still puts the markdown in page order and says how many images were
    dropped. An image whose size can't be told is counted as over the budget.
    ``max_mb`` 0 keeps every image.
    """

    def __init__(self, max_mb: int, file_name: str) -> None:
        self._max_bytes = max_mb * 1024 * 1024
        self._max_mb = max_mb
        self._file_name = file_name
        self.kept_bytes = 0
        self.dropped_images = 0
        self.dropped_bytes = 0

    def admit(self, chunk: tuple[str, dict]) -> tuple[str, dict]:
        markdown, images = chunk
        if self._max_bytes <= 0 or not images:
            return chunk
        sizes = [_image_size(image) for image in images.values()]
        size = sum(size for size in sizes if size is not None)
        if None not in sizes and self.kept_bytes + size <= self._max_bytes:
            self.kept_bytes += size
            return chunk
        self.dropped_images += len(images)
        self.dropped_bytes += size
        return _strip_image_refs(markdown, set(images)), {}

    def join(self, chunks: list[tuple[str, dict]]) -> tuple[str, dict, int]:
        """``join_chunks``, and how many images were dropped, logged once for the file."""
        if self.dropped_images:
            logger.warning(
                "Marker images over MARKER_MAX_IMAGE_MB_PER_DOCUMENT dropped; they are not captioned",
                file=self._file_name,
                images_dropped=self.dropped_images,
                bytes_dropped=self.dropped_bytes,
                bytes_kept=self.kept_bytes,
                budget_mb=self._max_mb,
            )
        markdown, images = join_chunks(chunks)
        return markdown, images, self.dropped_images


def _apply_parse_memory_limit(memory_limit_mb: int) -> int:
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

    Returns the ceiling applied, in MiB, 0 when none.
    """
    return apply_parse_memory_limit(
        memory_limit_mb,
        process="Marker child",
        setting="MARKER_PARSE_MEMORY_LIMIT_MB",
        min_headroom_mb=_MIN_PARSE_HEADROOM_MB,
    )


def load_models() -> dict[str, Any]:
    """Marker's models, loaded once and shared with the slot children.

    ``share_memory`` lets the ``spawn`` children use these tensors instead of
    loading their own copy.
    """
    from marker.models import create_model_dict

    models = create_model_dict()
    for model in models.values():
        if hasattr(model.model, "share_memory"):
            model.model.share_memory()
    return models


def init_child(model_dict, memory_limit_mb: int = 0, parent_pid: int | None = None):
    """Initializer of a slot's child process: the models, then the memory ceiling.

    Lives in the same module as ``convert_in_child``, which reads the models it
    stores: a child imports only the module of the function it runs.
    """
    global worker_model_dict, _child_memory_limit_mb
    # First, so a child whose actor is already gone exits before loading
    # anything, and one whose actor dies later dies with it (#1167).
    if parent_pid is not None:
        tie_to_parent(parent_pid)
    worker_model_dict = model_dict
    # Logged before the ceiling, like `_apply_parse_memory_limit`'s own lines:
    # under a tight limit the log call's allocation could raise MemoryError,
    # and nothing catches it in the pool initializer.
    logger.debug("Worker initialized with model dictionary")
    if memory_limit_mb <= 0:
        # With a ceiling, `_apply_parse_memory_limit` logs the baseline beside
        # it. Without one, this is the number a ceiling has to clear (#1533).
        logger.info("Marker child started without a memory limit", baseline_vmdata_mb=child_vmdata_mb())
    _child_memory_limit_mb = _apply_parse_memory_limit(memory_limit_mb) or 0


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


class _VmDataPeak:
    """The child's ``VmData`` before, during (sampled) and after one chunk (#1533).

    ``VmData`` is what ``MARKER_PARSE_MEMORY_LIMIT_MB`` bounds, and nothing else
    reports it: these numbers are what a ceiling is chosen from. The peak is
    sampled every ``_VMDATA_SAMPLE_SECONDS`` on a thread. Best-effort: a start
    that runs out of memory (a tight ceiling) leaves only the readings it got,
    and an unreadable ``/proc`` gives ``None``.
    """

    def __init__(self) -> None:
        self.before_mb: int | None = None
        self.peak_mb: int | None = None
        self.after_mb: int | None = None
        self._stop: threading.Event | None = None
        self._thread: threading.Thread | None = None

    def _sample(self) -> None:
        try:
            reading = child_vmdata_mb()
        except MemoryError:
            # A chunk at its ceiling can leave no room for the read: skip this
            # one. Raised on the thread, it would end the sampling and print a
            # traceback outside the logs.
            return
        if reading is not None and (self.peak_mb is None or reading > self.peak_mb):
            self.peak_mb = reading

    def _run(self) -> None:
        while not self._stop.wait(_VMDATA_SAMPLE_SECONDS):
            self._sample()

    def start(self) -> None:
        # The chunk parses whatever fails here: these numbers are telemetry.
        try:
            self.before_mb = self.peak_mb = child_vmdata_mb()
            self._stop = threading.Event()
            thread = threading.Thread(target=self._run, name="marker-vmdata", daemon=True)
            thread.start()
            self._thread = thread
        except (MemoryError, RuntimeError):
            self._thread = None

    def stop(self) -> None:
        if self._thread is not None:
            self._stop.set()
            self._thread.join()
        self._sample()
        try:
            self.after_mb = child_vmdata_mb()
        except MemoryError:
            # As for a sample: the readings already taken are still logged.
            self.after_mb = None


def _finish_chunk_memory(memory: _VmDataPeak, *, path: str, label: str) -> None:
    try:
        memory.stop()
        logger.info(
            "Marker chunk memory",
            path=path,
            label=label,
            vmdata_before_mb=memory.before_mb,
            vmdata_peak_mb=memory.peak_mb,
            vmdata_after_mb=memory.after_mb,
            memory_limit_mb=_child_memory_limit_mb,
        )
    except MemoryError:
        # A chunk that hit the ceiling leaves little room: reading /proc or the
        # log call can fail too, and must not replace the chunk's own outcome.
        pass


def convert_in_child(file_path, config, max_page_megapixels: float = 0):
    """Convert one chunk in a slot's child process, with the models ``init_child`` stored.

    Returns ``(markdown, {key: PNG bytes})``. Pages larger than
    ``max_page_megapixels`` render at a lower dpi (``_render_dpi_override``).
    Logs the child's ``VmData`` before, at its peak during and after the chunk
    (``_VmDataPeak``).
    """
    global worker_model_dict

    page_range = config.get("page_range")
    if page_range is not None:
        label = f"[p{page_range[0]}-{page_range[-1]}]"
    else:
        label = "(all pages)"

    memory = _VmDataPeak()
    memory.start()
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
        ceiling = as_parse_memory_error(e)
        if ceiling is not None:
            raise ceiling from e
        raise
    finally:
        try:
            gc.collect()
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
                torch.cuda.ipc_collect()
        finally:
            # Even when the cleanup raises: a sampler left running outlives its chunk.
            _finish_chunk_memory(memory, path=file_path, label=label)


__all__ = [
    "PAGE_SEP",
    "ImageBudget",
    "convert_in_child",
    "converter_config",
    "init_child",
    "join_chunks",
    "load_models",
]
