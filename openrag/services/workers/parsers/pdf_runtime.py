"""What any PDF conversion needs, whichever parser converts.

The page count, the chunk plan and the page cap, the force-kill of a wedged
child, and the mapping of an allocator failure to ``MemoryError``. It imports
neither Marker nor Docling, so a process that converts with one parser never
loads the other.
"""

from __future__ import annotations

from core.indexing.pdf_integrity import pdfium_page_count
from core.utils.child_process import kill_process_group

# Parser-bomb cap: never process more than this many pages from one PDF, so a
# crafted high-page-count file can't exhaust CPU/memory during ingestion.
# 0 or negative disables the cap.
_MAX_PDF_PAGES = 2000

#: Torch's CPU allocator reports a refused allocation as a ``RuntimeError`` with
#: this text, not as ``MemoryError`` — measured under ``RLIMIT_DATA`` with torch
#: 2.7.1. CUDA's out-of-memory error is also a ``RuntimeError`` subclass, but it is
#: a different failure (device memory, not this ceiling), so the match is on this
#: message and never on the type.
_TORCH_CPU_ALLOC_FAILURE = "DefaultCPUAllocator: can't allocate memory"


def page_count(file_path: str) -> int:
    """Raises ``InvalidDocumentError`` for a file pdfium cannot open, which
    Marker could not parse either: before a slot is taken and outside the
    retries, since the same bytes fail the same way every time."""
    return pdfium_page_count(file_path)


def create_chunks(page_count: int, chunk_size: int) -> list[tuple[list[int], str]]:
    if page_count <= chunk_size:
        return [(list(range(page_count)), f"({page_count}p)")]
    chunks = []
    for start in range(0, page_count, chunk_size):
        end = min(start + chunk_size, page_count)
        page_range = list(range(start, end))
        label = f"[p{start}-{end - 1}]"
        chunks.append((page_range, label))
    return chunks


def plan_chunks(total_pages: int, chunk_size: int) -> list[tuple[list[int] | None, str]]:
    """The ``(page_range, label)`` chunks a PDF of *total_pages* pages is converted in.

    At most ``_MAX_PDF_PAGES`` pages. A ``None`` page range means every page;
    a capped PDF always gets explicit ranges, since ``None`` would convert the
    whole file and bypass the cap. ``chunk_size`` 0 or below converts the PDF in
    one piece.
    """
    capped = _MAX_PDF_PAGES > 0 and total_pages > _MAX_PDF_PAGES
    page_count = min(total_pages, _MAX_PDF_PAGES) if _MAX_PDF_PAGES > 0 else total_pages
    if chunk_size <= 0:
        # When capped, restrict to the first page_count pages instead of all.
        return [(list(range(page_count)), f"(first {page_count}p)") if capped else (None, "(all pages)")]
    chunks = create_chunks(page_count, chunk_size)
    if len(chunks) == 1:
        page_range, label = chunks[0]
        return [(page_range if capped else None, label)]
    return chunks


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
