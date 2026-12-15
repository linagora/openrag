"""Keep the repository from citing design documents readers cannot open.

The indexing refactor's design documents (``IDX_…``) are not public. A comment,
a docstring or a doc page that cites one sends the reader to nothing, so it
cites the public issue instead, or says in words what it means.

The files in KNOWN_REFERENCES cited them before this check, each with how many
times. The list only shrinks: a file citing more than its entry fails, and so
does one citing fewer, until its entry is lowered or removed. The check reads
the list as the change leaves it, so a raised or an added entry passes it:
review refuses that.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

#: A design document's name: ``IDX_`` and a digit, or the internal plan.
REFERENCE = re.compile(r"\bIDX_(?:\d|PLAN)")

#: This check names the pattern it looks for.
EXEMPT = frozenset({"scripts/check_private_doc_refs.py"})

#: The citations already on ``develop`` when the check landed, by file. Lower an
#: entry when a change removes citations; never raise one.
KNOWN_REFERENCES: dict[str, int] = {
    "CLAUDE.md": 1,
    "docs/content/docs/documentation/data_model.md": 1,
    "openrag/core/config/infrastructure.py": 1,
    "openrag/core/models/catalog.py": 1,
    "openrag/core/ports/document_repo.py": 1,
    "openrag/core/ports/job_repo.py": 3,
    "openrag/core/utils/exceptions.py": 2,
    "openrag/core/utils/failure_kind.py": 4,
    "openrag/di/container.py": 1,
    "openrag/services/persistence/document_repo.py": 2,
    "openrag/services/persistence/file_fence_repo.py": 1,
    "openrag/services/persistence/job_repo.py": 4,
    "openrag/services/persistence/migrations/alembic/versions/293276cf64bc_add_queue_recovery_columns.py": 1,
    "openrag/services/persistence/migrations/alembic/versions/ab304ea03541_add_superseded_upload_cleanup.py": 1,
    "openrag/services/persistence/schema.py": 2,
    "openrag/services/persistence/user_repo.py": 1,
    "openrag/services/storage/milvus_store.py": 1,
    "openrag/services/workers/indexing_callback.py": 1,
    "openrag/services/workers/queue_sweeper.py": 2,
    "openrag/services/workers/stages/store.py": 1,
    "tests/integration/repos/test_job_claim_guards.py": 2,
    "tests/integration/repos/test_job_claim_r1.py": 1,
    "tests/integration/repos/test_job_enqueue.py": 3,
    "tests/integration/repos/test_job_recovery.py": 1,
    "tests/integration/repos/test_milvus_store_integration.py": 1,
    "tests/load/claim_benchmark.py": 1,
    "tests/load/test_claim_benchmark.py": 1,
    "tests/unit/core/utils/test_failure_kind.py": 1,
    "tests/unit/di/test_container.py": 1,
    "tests/unit/services/workers/test_queue_sweeper.py": 1,
}


def tracked_files(root: Path) -> list[str]:
    """The files git tracks under *root*, as paths relative to it."""
    listing = subprocess.run(["git", "-C", str(root), "ls-files", "-z"], capture_output=True, check=True)
    return [name for name in listing.stdout.decode().split("\0") if name]


def count_references(root: Path, names: list[str]) -> dict[str, int]:
    """How many citations each text file holds; files without any are left out."""
    counts: dict[str, int] = {}
    for name in names:
        path = root / name
        if name in EXEMPT or not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        found = len(REFERENCE.findall(text))
        if found:
            counts[name] = found
    return counts


def problems(counts: dict[str, int], known: dict[str, int]) -> list[str]:
    """What to fix, one line per file."""
    lines = []
    for name in sorted(counts.keys() | known.keys()):
        found, allowed = counts.get(name, 0), known.get(name, 0)
        if found > allowed:
            lines.append(
                f"{name}: {found} citation(s) of a design document that is not public, {allowed} allowed. "
                "Cite the public issue instead, or say what it means in words."
            )
        elif found < allowed:
            lines.append(
                f"{name}: {found} citation(s), {allowed} listed. Lower its entry in KNOWN_REFERENCES"
                f" ({Path(__file__).name}), or remove it at 0."
            )
    return lines


def main(root: Path = ROOT) -> int:
    found = problems(count_references(root, tracked_files(root)), KNOWN_REFERENCES)
    for line in found:
        print(line)
    if found:
        return 1
    print("private doc references: OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
