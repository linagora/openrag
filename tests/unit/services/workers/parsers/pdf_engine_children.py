"""Stand-in child functions, run by ``LocalPdfEngine`` tests in real ``spawn`` children.

A child imports only this module, so it never loads Marker, Docling or torch. What a
conversion does is read from the JSON spec at the "PDF" path; each call records
itself in the spec's ``record_dir``, numbered across every child.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

from core.utils.child_process import tie_to_parent
from core.utils.process_limits import apply_parse_memory_limit


def init(models, memory_limit_mb: int = 0, parent_pid: int | None = None) -> None:
    if parent_pid is not None:
        tie_to_parent(parent_pid)
    models = models if isinstance(models, dict) else {}
    # As a child that loads its models here.
    time.sleep(models.get("init_delay", 0))
    # As a child that can't load them: the first ``init_failures`` children.
    if models.get("init_failures") and _call_number(Path(models["init_record_dir"])) < models["init_failures"]:
        raise RuntimeError("could not load the models")
    # As Marker's child: the engine's memory_limit_mb, as RLIMIT_DATA.
    apply_parse_memory_limit(memory_limit_mb, process="Test child", setting="memory_limit_mb", min_headroom_mb=0)


def read_shared_fd(shared) -> None:
    """Unpickled in a child: takes the descriptor the parent shared, as torch does for a CPU tensor."""
    os.close(shared.detach())


def exit_once(flag: str) -> None:
    """Unpickled in a child: the first child to read it dies there, mid-read; the next ones go on."""
    try:
        os.close(os.open(flag, os.O_CREAT | os.O_EXCL))
    except FileExistsError:
        return None
    os._exit(1)


def _call_number(record_dir: Path) -> int:
    number = 0
    while True:
        try:
            os.close(os.open(record_dir / f"call-{number}", os.O_CREAT | os.O_EXCL))
            return number
        except FileExistsError:
            number += 1


def convert(file_path: str, page_range: list[int] | None, options: dict | None = None):
    spec = json.loads(Path(file_path).read_text())
    record_dir = Path(spec["record_dir"])
    number = _call_number(record_dir)
    record = {
        "pid": os.getpid(),
        "path_type": type(file_path).__name__,
        "page_range": page_range,
        "options": options or {},
        "start": time.time(),
    }
    (record_dir / f"call-{number}.json").write_text(json.dumps(record))

    if number < spec.get("exit_calls", 0):
        os._exit(1)
    if number < spec.get("fail_calls", 0):
        raise RuntimeError(f"conversion {number} failed")
    if spec.get("memory"):
        raise MemoryError("over the parse ceiling")
    if spec.get("allocate_mb"):
        # Counted against RLIMIT_DATA once reserved, whether or not it is touched.
        bytearray(spec["allocate_mb"] << 20)
    delay = spec.get("delay", 0)
    if page_range and page_range[0] == 0:
        delay = spec.get("first_chunk_delay", delay)
    if number < spec.get("slow_calls", 0):
        delay = spec["slow_delay"]
    time.sleep(delay)

    record["end"] = time.time()
    (record_dir / f"call-{number}.json").write_text(json.dumps(record))
    first, last = (page_range[0], page_range[-1]) if page_range else (0, spec["pages"] - 1)
    return f"p{first}-{last}", {f"_page_{first}_Picture_0.jpeg": f"image {first}"}
