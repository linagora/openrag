"""What a Marker conversion needs, without Ray.

The converter settings, the models, the child process's initializer and
conversion function, and the memory ceiling; the page count, chunking and the
force-kill of a wedged child come from ``pdf_runtime``. ``MarkerWorker`` and
``MarkerPool`` run them in Ray actors; an engine running in its own process
imports them from here without Ray.
"""

from __future__ import annotations

import gc
import os
from typing import Any

import torch
from core.utils.child_process import tie_to_parent
from core.utils.logging import get_logger
from core.utils.process_limits import apply_parse_memory_limit
from marker.converters.pdf import PdfConverter

from .pdf_runtime import _as_parse_memory_error

logger = get_logger()

#: Marker ends each page with ``{N}`` and this separator (``paginate_output``).
PAGE_SEP = "[PAGE_SEP]"


#: Headroom the ceiling must leave above the child's baseline ``VmData`` before a
#: parse has room to work. Below this the limit is far more likely to be a
#: misconfiguration than a tight budget, so it is reported rather than left to
#: surface as a 100% Marker failure rate.
_MIN_PARSE_HEADROOM_MB = 256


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


def convert_in_child(file_path, config):
    """Convert *file_path* in a slot's child process, with the models ``init_child`` stored."""
    global worker_model_dict

    page_range = config.get("page_range")
    if page_range is not None:
        label = f"[p{page_range[0]}-{page_range[-1]}]"
    else:
        label = "(all pages)"

    try:
        logger.debug("Processing PDF", path=file_path, label=label)
        converter = PdfConverter(
            artifact_dict=worker_model_dict,
            config=config,
        )
        render = converter(file_path)
        return render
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


__all__ = [
    "PAGE_SEP",
    "convert_in_child",
    "converter_config",
    "init_child",
    "join_chunks",
    "load_models",
]
