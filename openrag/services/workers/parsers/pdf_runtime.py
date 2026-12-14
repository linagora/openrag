"""What a PDF conversion in child processes needs, whichever parser converts.

Marker's Ray pool uses it today; the local engine shares it. The page count,
the chunk plan (up to the shared page cap), the force-kill of a wedged child,
the local engine's child initializer, and the mapping of an allocator failure
to ``MemoryError``. It imports neither Marker nor Docling, so a process that
converts with one parser never loads the other.
"""

from __future__ import annotations

import pickle

from core.indexing.pdf_integrity import pdfium_page_count
from core.indexing.pdf_page_cap import pdf_page_cap
from core.utils.child_process import kill_process_group, tie_to_parent

#: Torch's CPU allocator reports a refused allocation as a ``RuntimeError`` with
#: this text, not as ``MemoryError`` — measured under ``RLIMIT_DATA`` with torch
#: 2.7.1. CUDA's out-of-memory error is also a ``RuntimeError`` subclass, but it is
#: a different failure (device memory, not this ceiling), so the match is on this
#: message and never on the type.
_TORCH_CPU_ALLOC_FAILURE = "DefaultCPUAllocator: can't allocate memory"


def page_count(file_path: str) -> int:
    """Raises ``InvalidDocumentError`` for a file pdfium cannot open, which
    no parser could convert either: before a slot is taken and outside the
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


def capped_page_count(total_pages: int) -> int:
    """How many of a PDF's *total_pages* are converted: at most ``pdf_page_cap()``."""
    cap = pdf_page_cap()
    return cap if cap is not None and total_pages > cap else total_pages


def plan_chunks(total_pages: int, chunk_size: int) -> list[tuple[list[int] | None, str]]:
    """The ``(page_range, label)`` chunks a PDF of *total_pages* pages is converted in.

    At most ``pdf_page_cap()`` pages. A ``None`` page range means every page;
    a capped PDF always gets explicit ranges, since ``None`` would convert the
    whole file and bypass the cap. ``chunk_size`` 0 or below converts the PDF in
    one piece.
    """
    page_count = capped_page_count(total_pages)
    capped = page_count < total_pages
    if chunk_size <= 0:
        # When capped, restrict to the first page_count pages instead of all.
        return [(list(range(page_count)), f"(first {page_count}p)") if capped else (None, "(all pages)")]
    chunks = create_chunks(page_count, chunk_size)
    if len(chunks) == 1:
        page_range, label = chunks[0]
        return [(page_range if capped else None, label)]
    return chunks


def force_kill_executor(executor, log) -> None:
    """SIGKILL an executor's worker processes, then shut it down.

    ``ProcessPoolExecutor.shutdown()`` only asks workers to exit *after* their
    current task finishes. A worker wedged on a pathological PDF never finishes,
    so a plain shutdown leaves it running — holding its pool slot and the GPU
    indefinitely (#659). Killing the OS processes directly is the only way to
    reclaim a wedged worker. ``ProcessPoolExecutor`` doesn't expose which
    process ran a given task, which is why every slot gets its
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
            log.warning("Failed to kill a PDF child process", exc_info=True)
    try:
        executor.shutdown(wait=False, cancel_futures=True)
    except Exception:  # noqa: BLE001 - teardown is best-effort; a fresh pool follows
        log.warning("Failed to shut down a PDF child executor", exc_info=True)
    for proc in procs:
        try:
            proc.join(timeout=5)
        except Exception:  # noqa: BLE001 - a stuck join must not block the rebuild
            pass


def as_parse_memory_error(exc: BaseException) -> MemoryError | None:
    """The ``MemoryError`` a child failure stands for, or ``None``.

    Only the top-level exception *type* crosses the process pool back to the
    parent — ``concurrent.futures`` replaces the chain with a remote traceback —
    so the caller's guards see ``MemoryError`` only if the child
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


def init_child_from_file(child_init, prepared_file: str, memory_limit_mb: int, parent_pid: int) -> None:
    """A ``LocalPdfEngine`` child's initializer: tie it to its parent, read ``prepared``, run the backend's.

    ``prepared`` comes from a file and not from the pipe that started the child,
    so a child that dies reading it breaks its executor instead of blocking the
    parent's write. Tied first, so a child whose parent is already gone exits
    before loading anything.
    """
    tie_to_parent(parent_pid)
    with open(prepared_file, "rb") as file:
        prepared = pickle.load(file)
    child_init(prepared, memory_limit_mb, parent_pid)


__all__ = [
    "as_parse_memory_error",
    "capped_page_count",
    "create_chunks",
    "force_kill_executor",
    "init_child_from_file",
    "page_count",
    "plan_chunks",
]
