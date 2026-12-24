"""The bundled PostgreSQL runs a pinned image, never the sub-chart's `latest` (#1545).

`latest` follows each new PostgreSQL release, majors included, and PostgreSQL
refuses to start on a data directory another major initialised. The static
checks read values.yaml and run anywhere; the rendered one runs the chart with
the postgresql archive (`helm dependency build`) and skips without it.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
CHART_DIR = ROOT / "infra" / "charts" / "openrag-stack"
HELM = os.environ.get("HELM_BIN") or shutil.which("helm")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
#: The major the existing volumes were initialised with. Changing it is a dump
#: and restore, not a values change: update this only alongside that procedure.
PINNED_MAJOR = "18"


def _image() -> dict:
    values = yaml.safe_load((CHART_DIR / "values.yaml").read_text(encoding="utf-8"))
    return values["postgresql"]["image"]


def _archive() -> Path | None:
    return next(iter(sorted((CHART_DIR / "charts").glob("postgresql-[0-9]*.tgz"))), None)


def test_postgresql_image_is_pinned_by_digest() -> None:
    image = _image()
    assert DIGEST.fullmatch(image.get("digest") or ""), "postgresql.image.digest must pin a sha256 digest"
    # The sub-chart's default registry and repository: anything else trips its
    # image check unless global.security.allowInsecureImages is set.
    assert image["registry"] == "registry-1.docker.io"
    assert image["repository"] == "bitnami/postgresql"


def test_pinned_major_is_stated_next_to_the_digest() -> None:
    """The digest says nothing about the version; the comment above it must."""
    values = (CHART_DIR / "values.yaml").read_text(encoding="utf-8")
    block = values[values.index("\npostgresql:") : values.index(_image()["digest"])]
    assert f"PostgreSQL {PINNED_MAJOR}." in block
    assert "dump and restore" in block


@pytest.mark.skipif(
    HELM is None or _archive() is None,
    reason="needs Helm and the postgresql archive (helm dependency build)",
)
def test_rendered_statefulset_runs_the_pinned_image(tmp_path: Path) -> None:
    chart = tmp_path / "openrag-stack"
    shutil.copytree(CHART_DIR / "templates", chart / "templates")
    shutil.copytree(CHART_DIR / "dashboards", chart / "dashboards")
    shutil.copytree(CHART_DIR / "rules", chart / "rules")
    shutil.copy(CHART_DIR / "values.yaml", chart / "values.yaml")
    meta = yaml.safe_load((CHART_DIR / "Chart.yaml").read_text(encoding="utf-8"))
    meta["dependencies"] = [d for d in meta["dependencies"] if d["name"] == "postgresql"]
    (chart / "Chart.yaml").write_text(yaml.safe_dump(meta), encoding="utf-8")
    (chart / "charts").mkdir()
    shutil.copy(_archive(), chart / "charts")

    assert HELM is not None
    result = subprocess.run(
        [
            HELM,
            "template",
            "openrag",
            str(chart),
            "--namespace",
            "rag",
            "--set",
            "env.secrets.AUTH_TOKEN=or-unit-test-token-0123",
            "--set",
            "postgresql.auth.password=unit-test-password-0123",
            "--set",
            "minioCredentials.accessKey=unit-test-minio",
            "--set",
            "minioCredentials.secretKey=unit-test-minio-secret-0123",
            "--set",
            "env.secrets.INDEXING_SECRETS_KEY=unit-test-fernet-key",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr

    statefulsets = [
        doc
        for doc in yaml.safe_load_all(result.stdout)
        if doc and doc["kind"] == "StatefulSet" and doc["metadata"]["name"] == "openrag-postgresql"
    ]
    assert len(statefulsets) == 1
    pod = statefulsets[0]["spec"]["template"]["spec"]
    images = [c["image"] for c in pod["containers"] + (pod.get("initContainers") or [])]

    image = _image()
    pinned = f"{image['registry']}/{image['repository']}@{image['digest']}"
    assert images == [pinned]
    assert not any(":latest" in i for i in images)
