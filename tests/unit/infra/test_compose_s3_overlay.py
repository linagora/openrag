"""Uploaded files in a bucket on Docker Compose: an opt-in overlay, the filesystem otherwise.

The base file never sets ``UPLOAD_STORE``, so the stack keeps ``fs``.
``s3.docker-compose.yaml`` sets it on both API variants, with a bucket on the
stack's own SILO by default, created by a one-shot service the API waits for.
"""

from __future__ import annotations

import json
import os
import shlex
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
# The queue worker reads the uploads the API stores, so it gets the same store.
STORE_SERVICES = (*API_SERVICES, "indexing-worker-cpu")
STORE_KEYS = ("UPLOAD_STORE", "S3_BUCKET", "S3_ENDPOINT_URL", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY")


def _load(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def test_the_base_stack_keeps_the_filesystem():
    text = (COMPOSE_DIR / "docker-compose.yaml").read_text(encoding="utf-8")
    for key in STORE_KEYS:
        assert key not in text


def test_the_overlay_sets_the_store_on_both_api_variants_and_waits_for_the_bucket():
    services = _load(OVERLAY)["services"]

    for name in STORE_SERVICES:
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
    # Compose refuses a dependency on a service a Milvus without the bundled SILO doesn't define.
    assert "depends_on" not in bucket


def test_the_bucket_service_never_expires_uploads():
    # A queued job reads its upload under uploads/ until it settles.
    command = _load(OVERLAY)["services"]["s3-bucket"]["command"][0]
    assert '--prefix "tmp/"' in command
    assert "uploads/" not in command


def _run_bucket_setup(
    tmp_path: Path,
    failing: str,
    *,
    starts_after: int = 0,
    secret: str = "secret",
    stalling: str = "none",
    style: str = "path",
    exists: bool = False,
    creates: bool = False,
    ls_refusal: str = "",
    refusals: int = 1000,
) -> tuple[int, list[str], str]:
    """Run the setup script with a stub mc that fails on ``failing``: exit code, mc's calls, errors.

    The store has the bucket when it ``exists``, or once ``mb`` was asked for
    it when ``creates`` is set, even by an ``mb`` that fails or stalls. It
    refuses everything until the script has slept ``starts_after`` times,
    never answers the command ``stalling``, and answers the first ``refusals``
    ``ls`` with ``ls_refusal``.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log, slept, bucket = tmp_path / "mc.log", tmp_path / "slept", tmp_path / "bucket"
    slept.touch()
    if exists:
        bucket.touch()
    stubs = {
        "mc": f"""echo "$*" >> {shlex.quote(str(log))}
if [ "$(wc -l < {shlex.quote(str(slept))})" -lt {starts_after} ]; then echo "store is down"; exit 1; fi
if [ "$1" = mb ] && {str(creates).lower()}; then touch {shlex.quote(str(bucket))}; fi
case "$1" in {stalling}) exec /bin/sleep 60;; {failing}) echo "$1 refused"; exit 1;; esac
if [ "$1" = ls ]; then
  if [ -n "{ls_refusal}" ] && [ "$(grep -c '^ls' {shlex.quote(str(log))})" -le {refusals} ]; then
    echo "mc: <ERROR> Unable to list folder. {ls_refusal}"; exit 1
  fi
  if [ ! -e {shlex.quote(str(bucket))} ]; then
    echo 'mc: <ERROR> Unable to list folder. Bucket `openrag-uploads` does not exist.'; exit 1
  fi
fi""",
        # The real one, cut short: the time it was told to wait passes on the stub clock.
        "timeout": f"""seconds=$1; shift
/usr/bin/timeout 0.5 "$@"; code=$?
if [ $code -eq 124 ]; then for _ in $(seq $((seconds / 2))); do echo >> {shlex.quote(str(slept))}; done; fi
exit $code""",
        "sleep": f"echo >> {shlex.quote(str(slept))}",
        # Two seconds pass at each sleep.
        "date": f"echo $(($(wc -l < {shlex.quote(str(slept))}) * 2))",
    }
    for name, body in stubs.items():
        stub = bin_dir / name
        stub.write_text(f"#!/bin/sh\n{body}\nexit 0\n", encoding="utf-8")
        stub.chmod(0o755)
    script = _load(OVERLAY)["services"]["s3-bucket"]["command"][0].replace("$$", "$")
    result = subprocess.run(
        ["/bin/sh", "-ec", script],
        env={
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "S3_ENDPOINT_URL": "http://minio:9000",
            "AWS_ACCESS_KEY_ID": "key",
            "AWS_SECRET_ACCESS_KEY": secret,
            "S3_BUCKET": "openrag-uploads",
            "S3_REGION": "us-east-1",
            "S3_ADDRESSING_STYLE": style,
        },
        check=False,
        capture_output=True,
        text=True,
    )
    calls = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    return result.returncode, calls, result.stderr


def test_a_bucket_created_without_its_rule_is_removed_so_a_retry_sets_both(tmp_path):
    # A retry finds an existing bucket and changes nothing on it, so it must not find this one.
    code, calls, errors = _run_bucket_setup(tmp_path, failing="ilm")

    assert code == 1
    assert calls[-1] == "rb target/openrag-uploads"
    assert "which was removed: start again" in errors


def test_a_bucket_left_without_its_rule_is_not_said_to_be_removed(tmp_path):
    # The next start would accept the bucket as it is: the operator has to act first.
    code, _, errors = _run_bucket_setup(tmp_path, failing="ilm|rb")

    assert code == 1
    assert "which was removed" not in errors
    assert "couldn't be removed: remove it, or add the rule, before starting again" in errors


def test_the_setup_waits_for_a_store_still_starting(tmp_path):
    code, calls, _ = _run_bucket_setup(tmp_path, failing="none", starts_after=3)

    assert code == 0
    assert [call.split()[0] for call in calls] == ["alias"] * 4 + ["ls", "mb", "ilm"]


def test_the_setup_gives_up_on_a_store_that_never_answers(tmp_path):
    code, calls, errors = _run_bucket_setup(tmp_path, failing="none", starts_after=1000)

    assert code == 1
    # Every two seconds, up to the deadline a minute after the start.
    assert len(calls) == 31
    assert "store is down" in errors and "check S3_ENDPOINT_URL and the credentials" in errors


@pytest.mark.parametrize("command", ["alias", "ls"])
def test_the_setup_gives_up_on_a_store_that_accepts_and_says_nothing(tmp_path, command):
    code, calls, errors = _run_bucket_setup(tmp_path, failing="none", stalling=command)

    assert code == 1
    # Ten seconds each, and two before the next: five tries, then the sixth ends past the minute.
    assert [call.split()[0] for call in calls].count(command) == 6
    # Nothing said that the bucket is missing.
    assert not any(call.startswith("mb") for call in calls)
    assert "No answer from http://minio:9000" in errors


@pytest.mark.parametrize("lost", [{"failing": "mb"}, {"failing": "none", "stalling": "mb"}])
def test_a_bucket_whose_creation_lost_its_answer_still_gets_its_rule(tmp_path, lost):
    # mc asks again by itself when the answer is lost, and then fails: the bucket is already there.
    code, calls, _ = _run_bucket_setup(tmp_path, creates=True, **lost)

    assert code == 0
    assert [call.split()[0] for call in calls] == ["alias", "ls", "mb", "alias", "ls", "ilm"]


def test_a_bucket_that_cannot_be_created_says_what_to_check_before_the_next_start(tmp_path):
    # The next start would accept a bucket created meanwhile as it is.
    code, _, errors = _run_bucket_setup(tmp_path, failing="mb")

    assert code == 1
    assert "mb refused" in errors and "can't be created: create it" in errors
    assert "if it exists now, remove it, or add the tmp/ expiry rule, before starting again" in errors


def test_nothing_is_changed_on_a_bucket_that_exists(tmp_path):
    # Even when the store, still starting, first answers something else.
    code, calls, _ = _run_bucket_setup(
        tmp_path, failing="none", exists=True, ls_refusal="Server not initialized yet, please try again.", refusals=2
    )

    assert code == 0
    assert [call.split()[0] for call in calls] == ["alias", "ls"] * 3


def test_a_bucket_is_not_created_when_the_store_refuses_to_say_whether_it_exists(tmp_path):
    code, calls, errors = _run_bucket_setup(tmp_path, failing="none", ls_refusal="Access Denied.")

    assert code == 1
    assert not any(call.startswith("mb") for call in calls)
    assert "Access Denied." in errors and "if it exists now" not in errors


@pytest.mark.parametrize(("style", "path"), [("path", "on"), ("virtual", "off"), ("auto", "auto")])
def test_the_setup_addresses_the_bucket_as_the_api_does(tmp_path, style, path):
    _, calls, _ = _run_bucket_setup(tmp_path, failing="none", style=style)

    assert f"--path {path} target http://minio:9000" in calls[0]


def test_the_setup_says_when_there_are_no_credentials(tmp_path):
    code, calls, errors = _run_bucket_setup(tmp_path, failing="none", secret="")

    assert (code, calls) == (1, [])
    assert "AWS_SECRET_ACCESS_KEY" in errors


def test_a_bucket_created_with_its_rule_is_kept(tmp_path):
    code, calls, _ = _run_bucket_setup(tmp_path, failing="none")

    assert code == 0
    assert [call.split()[0] for call in calls] == ["alias", "ls", "mb", "ilm"]


def _has_compose() -> bool:
    """Whether docker has its compose plugin."""
    if DOCKER is None:
        return False
    return subprocess.run([DOCKER, "compose", "version"], check=False, capture_output=True).returncode == 0


# Where docker looks for a Compose installed for one user, whatever HOME the test sets.
DOCKER_CONFIG = os.environ.get("DOCKER_CONFIG") or str(Path.home() / ".docker")
needs_compose = pytest.mark.skipif(not _has_compose(), reason="Docker Compose v2 is not installed")

SILO_KEYS = "MINIO_ACCESS_KEY=uploads-test\nMINIO_SECRET_KEY=uploads-test-secret\n"


def _config(
    tmp_path: Path, extra_env: str = "", *, keys: str = SILO_KEYS, service: str = "openrag", profiles: tuple = ()
) -> dict:
    env_file = tmp_path / "test.env"
    env_file.write_text(f"POSTGRES_PASSWORD=uploads-test-pg\n{keys}{extra_env}", encoding="utf-8")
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
        *(arg for profile in profiles for arg in ("--profile", profile)),
        "config",
        "--format",
        "json",
    ]
    result = subprocess.run(
        command,
        cwd=COMPOSE_DIR,
        env={
            "PATH": "/usr/bin:/bin:/usr/local/bin",
            "OPENRAG_ENV_FILE": str(env_file),
            "HOME": str(tmp_path),
            "DOCKER_CONFIG": DOCKER_CONFIG,
        },
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)["services"][service]


@needs_compose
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


@needs_compose
def test_compose_gives_the_queue_worker_the_apis_store_and_keeps_its_own_dependencies(tmp_path):
    """CodeRabbit on #1614: a worker left on the filesystem couldn't read an upload the API stored in the bucket."""
    worker = _config(tmp_path, service="indexing-worker-cpu", profiles=("cpu", "queue"))

    assert worker["environment"]["UPLOAD_STORE"] == "s3"
    assert worker["environment"]["S3_BUCKET"] == "openrag-uploads"
    assert set(worker["depends_on"]) >= {"rdb", "milvus", "s3-bucket"}
    assert worker["depends_on"]["s3-bucket"]["condition"] == "service_completed_successfully"


@needs_compose
def test_with_upload_store_fs_in_env_the_api_gets_the_bucket_and_keeps_the_filesystem(tmp_path):
    environment = _config(tmp_path, "UPLOAD_STORE=fs\n")["environment"]
    assert (environment["UPLOAD_STORE"], environment["S3_BUCKET"]) == ("fs", "openrag-uploads")


@needs_compose
def test_the_overlay_works_with_a_milvus_that_has_no_silo(tmp_path):
    milvus = tmp_path / "milvus.yaml"
    milvus.write_text(
        'services: {milvus: {image: "milvusdb/milvus", healthcheck: {test: ["CMD", "true"]}}}\n', encoding="utf-8"
    )
    aws = "AWS_ACCESS_KEY_ID=aws-test\nAWS_SECRET_ACCESS_KEY=aws-test-secret\n"
    environment = _config(tmp_path, f"MILVUS_COMPOSE={milvus}\n", keys=aws)["environment"]
    assert (environment["AWS_ACCESS_KEY_ID"], environment["AWS_SECRET_ACCESS_KEY"]) == ("aws-test", "aws-test-secret")
