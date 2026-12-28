"""The claim benchmark (IDX_03 "Claiming", D18), as a test with its targets.

Runs only with ``CLAIM_BENCH_DSN`` set to a Postgres database it may fill: it
seeds 100k jobs and starts 50 claimer processes, minutes of work. The harness
creates the database if needed and migrates it (``--migrate``). It lives under
``tests/load``, outside the repos suite, whose CI job fails on any skipped test.

    CLAIM_BENCH_DSN=postgresql://user:pass@localhost:5432/claim_bench \\
        uv run pytest tests/load/test_claim_benchmark.py -s

``CLAIM_BENCH_OUT`` writes the JSON report to a file; ``CLAIM_BENCH_SIZES``,
``CLAIM_BENCH_LIMITS`` and ``CLAIM_BENCH_CLAIMERS`` override the defaults (10k
and 100k queued, claims of 1 and 4, 50 claimers). ``CLAIM_BENCH_FENCES=none``
seeds the jobs without their fences (the claim's slowest path) instead of as
enqueue leaves them.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = [
    pytest.mark.slow,
    pytest.mark.skipif(not os.environ.get("CLAIM_BENCH_DSN"), reason="set CLAIM_BENCH_DSN to run the claim benchmark"),
]

_SCRIPT = Path(__file__).resolve().parent / "claim_benchmark.py"


def test_claim_benchmark_meets_its_targets():
    command = [
        sys.executable,
        str(_SCRIPT),
        "run",
        "--migrate",
        "--dsn",
        os.environ["CLAIM_BENCH_DSN"],
        "--sizes",
        os.environ.get("CLAIM_BENCH_SIZES", "10000,100000"),
        "--limits",
        os.environ.get("CLAIM_BENCH_LIMITS", "1,4"),
        "--claimers",
        os.environ.get("CLAIM_BENCH_CLAIMERS", "50"),
        "--fences",
        os.environ.get("CLAIM_BENCH_FENCES", "enqueue"),
    ]
    if os.environ.get("CLAIM_BENCH_OUT"):
        command += ["--out", os.environ["CLAIM_BENCH_OUT"]]
    completed = subprocess.run(command, capture_output=True, text=True, check=False)
    assert completed.returncode == 0, completed.stderr[-4000:]
    report = json.loads(completed.stdout[completed.stdout.index("{") :])

    for run in report["runs"]:
        print(json.dumps(run))
    assert all(run["claimed"] for run in report["runs"]), "a run claimed nothing"
    assert all(not run["duplicates"] for run in report["runs"]), "a job was claimed twice"
    assert all(not run["errors"] for run in report["runs"]), [run["errors"] for run in report["runs"]]
    failing = [run for run in report["runs"] if not run["meets_target"]]
    assert not failing, failing
