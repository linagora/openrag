"""Uploaded files in a bucket on Docker Compose: an opt-in overlay, the filesystem otherwise.

The base file never sets ``UPLOAD_STORE``, so the stack keeps ``fs``.
``s3.docker-compose.yaml`` sets it on both API variants, with a bucket on the
stack's own SILO by default, created by a one-shot service the API waits for.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
COMPOSE_DIR = ROOT / "infra" / "compose"
OVERLAY = COMPOSE_DIR / "s3.docker-compose.yaml"
# Found once and called by its path: the subprocess runs with a fixed PATH.
DOCKER = shutil.which("docker")
API_SERVICES = ("openrag", "openrag-cpu")
STORE_KEYS = ("UPLOAD_STORE", "S3_BUCKET", "S3_ENDPOINT_URL", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY")


def _load(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def test_the_base_stack_keeps_the_filesystem():
    text = (COMPOSE_DIR / "docker-compose.yaml").read_text(encoding="utf-8")
    for key in STORE_KEYS:
        assert key not in text


def test_the_overlay_sets_the_store_on_both_api_variants_and_waits_for_the_bucket():
    services = _load(OVERLAY)["services"]

    for name in API_SERVICES:
        environment = services[name]["environment"]
        # s3 unless .env says fs, as it does while the files are copied.
        assert environment["UPLOAD_STORE"] == "${UPLOAD_STORE:-s3}"
        assert set(STORE_KEYS) <= set(environment)
        assert services[name]["depends_on"]["s3-bucket"]["condition"] == "service_completed_successfully"
        # The data volume stays: the migration reads it, and a rollback serves it.
        assert "volumes" not in services[name]


def test_the_bucket_service_runs_the_stacks_silo_image():
    bucket = _load(OVERLAY)["services"]["s3-bucket"]
    silo = _load(COMPOSE_DIR / "milvus" / "milvus.yaml")["services"]["minio"]

    assert bucket["image"] == silo["image"]
    assert bucket["depends_on"]["minio"] == {"condition": "service_healthy", "required": False}


def test_the_bucket_service_never_expires_uploads():
    # A queued job reads its upload under uploads/ until it settles.
    command = _load(OVERLAY)["services"]["s3-bucket"]["command"][0]
    assert '--prefix "tmp/"' in command
    assert "uploads/" not in command


def _run_bucket_setup(tmp_path: Path, failing: str) -> tuple[int, list[str]]:
    """Run the setup script with a stub mc that has no bucket and fails on ``failing``: its exit code, mc's calls."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "mc.log"
    stub = bin_dir / "mc"
    stub.write_text(
        f'#!/bin/sh\necho "$*" >> {log}\ncase "$1" in ls|{failing}) exit 1;; esac\nexit 0\n', encoding="utf-8"
    )
    stub.chmod(0o755)
    script = _load(OVERLAY)["services"]["s3-bucket"]["command"][0].replace("$$", "$")
    result = subprocess.run(
        ["/bin/sh", "-ec", script],
        env={
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "S3_ENDPOINT_URL": "http://minio:9000",
            "AWS_ACCESS_KEY_ID": "key",
            "AWS_SECRET_ACCESS_KEY": "secret",
            "S3_BUCKET": "openrag-uploads",
            "S3_REGION": "us-east-1",
        },
        check=False,
        capture_output=True,
        text=True,
    )
    return result.returncode, log.read_text(encoding="utf-8").splitlines()


def test_a_bucket_created_without_its_rule_is_removed_so_a_retry_sets_both(tmp_path):
    # A retry finds an existing bucket and changes nothing on it, so it must not find this one.
    code, calls = _run_bucket_setup(tmp_path, failing="ilm")

    assert code == 1
    assert calls[-1] == "rb target/openrag-uploads"


def test_a_bucket_created_with_its_rule_is_kept(tmp_path):
    code, calls = _run_bucket_setup(tmp_path, failing="none")

    assert code == 0
    assert [call.split()[0] for call in calls] == ["alias", "ls", "mb", "ilm"]


def _config(tmp_path: Path, extra_env: str = "") -> dict:
    env_file = tmp_path / "test.env"
    env_file.write_text(
        "MINIO_ACCESS_KEY=uploads-test\nMINIO_SECRET_KEY=uploads-test-secret\nPOSTGRES_PASSWORD=uploads-test-pg\n"
        + extra_env,
        encoding="utf-8",
    )
    command = [
        DOCKER,
        "compose",
        "--project-name",
        "uploads-overlay-test",
        "--env-file",
        str(env_file),
        "-f",
        "docker-compose.yaml",
        "-f",
        OVERLAY.name,
        "config",
        "--format",
        "json",
    ]
    result = subprocess.run(
        command,
        cwd=COMPOSE_DIR,
        env={"PATH": "/usr/bin:/bin:/usr/local/bin", "OPENRAG_ENV_FILE": str(env_file), "HOME": str(tmp_path)},
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0 and "docker: 'compose' is not a docker command" in result.stderr:
        pytest.skip("Docker Compose v2 is not installed")
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)["services"]["openrag"]


@pytest.mark.skipif(DOCKER is None, reason="Docker is not installed")
def test_compose_merges_the_overlay(tmp_path):
    api = _config(tmp_path)

    environment = api["environment"]
    assert {key: environment[key] for key in STORE_KEYS} == {
        "UPLOAD_STORE": "s3",
        "S3_BUCKET": "openrag-uploads",
        "S3_ENDPOINT_URL": "http://minio:9000",
        "AWS_ACCESS_KEY_ID": "uploads-test",
        "AWS_SECRET_ACCESS_KEY": "uploads-test-secret",
    }
    # The base file's environment is merged, not replaced.
    assert environment["NVIDIA_VISIBLE_DEVICES"] == "all"
    assert any(volume["target"] == "/app/data" for volume in api["volumes"])


@pytest.mark.skipif(DOCKER is None, reason="Docker is not installed")
def test_with_upload_store_fs_in_env_the_api_gets_the_bucket_and_keeps_the_filesystem(tmp_path):
    environment = _config(tmp_path, "UPLOAD_STORE=fs\n")["environment"]
    assert (environment["UPLOAD_STORE"], environment["S3_BUCKET"]) == ("fs", "openrag-uploads")
