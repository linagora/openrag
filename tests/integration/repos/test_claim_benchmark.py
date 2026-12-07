"""The claim benchmark (IDX_03 "Claiming", D14), on the migrated test database.

Skipped unless ``CLAIM_BENCH=1``: it seeds 100k jobs and starts 50 claimer
processes, minutes of work. ``CLAIM_BENCH_OUT`` writes the JSON report to a
file; ``CLAIM_BENCH_SIZES``, ``CLAIM_BENCH_LIMITS`` and ``CLAIM_BENCH_CLAIMERS``
override the defaults (10k and 100k queued, claims of 1 and 4, 50 claimers).
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import urllib.parse
from pathlib import Path

import pytest

from .conftest import _TEST_DB_NAME, _admin_dsn

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(os.environ.get("CLAIM_BENCH") != "1", reason="set CLAIM_BENCH=1 to run the claim benchmark"),
]

_SCRIPT = Path(__file__).resolve().parents[2] / "load" / "claim_benchmark.py"


async def test_claim_benchmark_meets_its_targets(postgres_store):
    dsn = urllib.parse.urlparse(_admin_dsn())._replace(path=f"/{_TEST_DB_NAME}").geturl()
    command = [
        sys.executable,
        str(_SCRIPT),
        "run",
        "--dsn",
        dsn,
        "--sizes",
        os.environ.get("CLAIM_BENCH_SIZES", "10000,100000"),
        "--limits",
        os.environ.get("CLAIM_BENCH_LIMITS", "1,4"),
        "--claimers",
        os.environ.get("CLAIM_BENCH_CLAIMERS", "50"),
    ]
    if os.environ.get("CLAIM_BENCH_OUT"):
        command += ["--out", os.environ["CLAIM_BENCH_OUT"]]
    completed = await asyncio.to_thread(subprocess.run, command, capture_output=True, text=True, check=False)
    assert completed.returncode == 0, completed.stderr[-4000:]
    report = json.loads(completed.stdout[completed.stdout.index("{") :])

    for run in report["runs"]:
        print(json.dumps(run))
    assert all(not run["duplicates"] for run in report["runs"]), "a job was claimed twice"
    assert all(not run["errors"] for run in report["runs"]), [run["errors"] for run in report["runs"]]
    failing = [run for run in report["runs"] if not run["meets_target"]]
    assert not failing, failing
