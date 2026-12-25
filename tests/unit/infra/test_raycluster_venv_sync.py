"""The RayCluster's venv sync and the Ray containers agree on the venv.

The head's init container builds the shared ``/app/.venv`` that the Ray
containers and the OpenRAG pods then run on. Built for another interpreter than
the Ray containers' ``uv`` picks, it is replaced by their first ``uv run``, and
``.ready`` with it; the next sync then has to clean a directory that isn't a
venv, hidden entries included, or ``uv sync`` refuses it.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
CHART_DIR = ROOT / "infra" / "charts" / "openrag-stack"
HELM = os.environ.get("HELM_BIN") or shutil.which("helm")
requires_helm = pytest.mark.skipif(HELM is None, reason="Helm is not installed")

RAY = (
    "--set",
    "ray.enabled=true",
    "--set",
    "env.config.RAY_ADDRESS=ray://openrag-raycluster-head-svc:10001",
    "--set",
    "env.secrets.AUTH_TOKEN=or-unit-test-token-0123",
    "--set",
    "postgresql.auth.password=unit-test-password-0123",
    "--set",
    "minioCredentials.accessKey=unit-test-minio",
    "--set",
    "minioCredentials.secretKey=unit-test-minio-secret-0123",
)


def _raycluster(tmp_path: Path) -> dict:
    chart = tmp_path / "openrag-stack"
    shutil.copytree(CHART_DIR, chart, ignore=shutil.ignore_patterns("charts", "Chart.lock"))
    meta = yaml.safe_load((chart / "Chart.yaml").read_text(encoding="utf-8"))
    meta.pop("dependencies", None)
    (chart / "Chart.yaml").write_text(yaml.safe_dump(meta), encoding="utf-8")
    assert HELM is not None
    result = subprocess.run(
        [HELM, "template", "test", str(chart), "--show-only", "templates/raycluster.yaml", *RAY],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    return yaml.safe_load(result.stdout)


def _head(tmp_path: Path) -> dict:
    return _raycluster(tmp_path)["spec"]["headGroupSpec"]["template"]["spec"]


def _sync(head: dict) -> dict:
    return next(c for c in head["initContainers"] if c["name"] == "init-venv-sync")


@requires_helm
def test_the_sync_runs_uv_with_the_ray_containers_env(tmp_path: Path) -> None:
    head = _head(tmp_path)
    ray_head = next(c for c in head["containers"] if c["name"] == "ray-head")
    assert _sync(head)["envFrom"] == ray_head["envFrom"]


@requires_helm
def test_the_sync_cleans_hidden_entries_before_it_syncs(tmp_path: Path) -> None:
    script = _sync(_head(tmp_path))["command"][-1]
    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True)
    for name in (".gitignore", ".lock", "pyvenv.cfg", "bin/python"):
        (venv / name).write_text("stale", encoding="utf-8")
    stub = tmp_path / "stub"
    stub.mkdir()
    # Stands in for `uv sync`, which refuses a non-empty directory that isn't a venv.
    (stub / "uv").write_text(f'#!/bin/sh\n[ -z "$(ls -A {venv})" ] || exit 7\n', encoding="utf-8")
    (stub / "uv").chmod(0o755)
    result = subprocess.run(
        ["sh", "-c", script.replace("/app/.venv", str(venv))],
        check=False,
        capture_output=True,
        text=True,
        env={"PATH": f"{stub}:{os.environ['PATH']}"},
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert sorted(p.name for p in venv.iterdir()) == [".ready"]
    assert venv.is_dir()
