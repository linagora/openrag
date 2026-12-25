"""entrypoint.sh runs one-off commands after the privilege drop (#1066).

`docker compose run --rm openrag uv run ...` must reach the command as the
non-root app user with umask 002: bypassing the entrypoint ran `uv` as root and
left root-owned files in the openrag_venv volume.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
ENTRYPOINT = ROOT / "infra" / "scripts" / "entrypoint.sh"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")


def _shim(directory: Path, name: str, body: str) -> None:
    path = directory / name
    path.write_text(f"#!/bin/bash\n{body}\n")
    path.chmod(0o755)


def _run(args: list[str], path_prefix: Path | None = None, extra_env: dict | None = None):
    env = {"PATH": os.environ["PATH"], "APP_UID": "4242"}
    if path_prefix is not None:
        env["PATH"] = f"{path_prefix}:{env['PATH']}"
    env.update(extra_env or {})
    return subprocess.run(
        ["bash", str(ENTRYPOINT), *args], env=env, capture_output=True, text=True, timeout=30, check=False
    )


@pytest.mark.skipif(os.geteuid() == 0, reason="the root branch touches /app")
def test_command_runs_with_group_writable_umask() -> None:
    result = _run(["sh", "-c", "umask; echo ran"])

    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == ["0002", "ran"]


def test_command_runs_only_after_dropping_root(tmp_path: Path) -> None:
    # Fake `id` reports root until the fake `setpriv` has "dropped" privileges,
    # then re-runs the real script the way the image's /app/entrypoint.sh would.
    state = tmp_path / "dropped"
    _shim(tmp_path, "id", f'[ -e "{state}" ] && echo "$APP_UID" || echo 0')
    _shim(
        tmp_path,
        "setpriv",
        f'echo "setpriv $*" >> "{tmp_path}/log"; touch "{state}"; shift 6; exec bash "{ENTRYPOINT}" "$@"',
    )
    _shim(tmp_path, "mkdir", "true")
    _shim(tmp_path, "chgrp", "true")
    _shim(tmp_path, "chmod", "true")

    result = _run(["sh", "-c", f'echo "cmd as $(id -u)" >> "{tmp_path}/log"'], path_prefix=tmp_path)

    assert result.returncode == 0, result.stderr
    assert (tmp_path / "log").read_text().splitlines() == [
        "setpriv --reuid 4242 --regid 0 --clear-groups /app/entrypoint.sh sh -c "
        f'echo "cmd as $(id -u)" >> "{tmp_path}/log"',
        "cmd as 4242",
    ]


_FAKE_UV = 'echo "uv $*" >> "$UV_LOG"; [ "$1" != sync ] || sleep "${UV_SYNC_SECONDS:-0}"; echo "end $1" >> "$UV_LOG"'


@pytest.mark.skipif(os.geteuid() == 0, reason="the root branch touches /app")
@pytest.mark.skipif(shutil.which("flock") is None, reason="needs flock")
def test_containers_started_together_fill_the_shared_venv_one_at_a_time(tmp_path: Path) -> None:
    """The API and the queue worker start together on an empty volume, where two `uv run` that create the
    environment at once can stop one of them with an error (#1590)."""
    _shim(tmp_path, "uv", _FAKE_UV)
    log = tmp_path / "log"
    env = {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "UV_LOG": str(log),
        "UV_SYNC_SECONDS": "0.5",
        "VENV_SYNC_LOCK": str(tmp_path / "lock"),
    }
    commands = ([], ["uv", "run", "--no-dev", "-m", "di.indexing_worker"])
    started = [
        subprocess.Popen(["bash", str(ENTRYPOINT), *args], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        for args in commands
    ]
    for process in started:
        _, stderr = process.communicate(timeout=30)
        assert process.returncode == 0, stderr

    lines = log.read_text().splitlines()
    syncs = [line for line in lines if line in ("uv sync --no-dev --inexact", "end sync")]
    assert syncs == ["uv sync --no-dev --inexact", "end sync"] * 2
    # Each one runs its own command, after its own sync.
    assert lines.index("end sync") < min(i for i, line in enumerate(lines) if line.startswith("uv run"))
    assert "uv run --no-dev -m di.indexing_worker" in lines
    assert any("uvicorn api.main:app" in line for line in lines)


@pytest.mark.skipif(os.geteuid() == 0, reason="the root branch touches /app")
@pytest.mark.parametrize("command", [["uv", "run", "--no-sync", "x"], ["uv", "--version"], ["sh", "-c", "true"]])
def test_other_commands_do_not_sync_the_venv(tmp_path: Path, command: list[str]) -> None:
    _shim(tmp_path, "uv", _FAKE_UV)
    log = tmp_path / "log"
    log.touch()

    result = _run(command, tmp_path, {"UV_LOG": str(log), "VENV_SYNC_LOCK": str(tmp_path / "lock")})

    assert result.returncode == 0, result.stderr
    assert "sync" not in log.read_text().replace("--no-sync", "")


@pytest.mark.skipif(os.geteuid() == 0, reason="the root branch touches /app")
def test_a_venv_something_else_synced_is_left_alone(tmp_path: Path) -> None:
    """The chart sets UV_NO_SYNC: its init container synced the volume, maybe for a newer image than this one."""
    _shim(tmp_path, "uv", _FAKE_UV)
    log = tmp_path / "log"

    result = _run(
        ["uv", "run", "x"], tmp_path, {"UV_LOG": str(log), "VENV_SYNC_LOCK": str(tmp_path / "lock"), "UV_NO_SYNC": "1"}
    )

    assert result.returncode == 0, result.stderr
    assert log.read_text().splitlines() == ["uv run x", "end run"]


@pytest.mark.skipif(os.geteuid() == 0, reason="the root branch touches /app")
def test_without_a_lock_file_the_command_still_runs(tmp_path: Path) -> None:
    """A read-only model weights volume: `uv run` installs the packages, as before."""
    _shim(tmp_path, "uv", _FAKE_UV)
    log = tmp_path / "log"

    result = _run(["uv", "run", "x"], tmp_path, {"UV_LOG": str(log), "VENV_SYNC_LOCK": str(tmp_path / "no" / "lock")})

    assert result.returncode == 0, result.stderr
    assert "uv run x" in log.read_text().splitlines()


def test_api_image_passes_run_arguments_to_entrypoint() -> None:
    # The shell form (`ENTRYPOINT ../entrypoint.sh`) silently drops the command
    # given to `docker run` / `docker compose run`.
    dockerfile = (ROOT / "infra" / "docker" / "api.Dockerfile").read_text()
    entrypoints = re.findall(r"^ENTRYPOINT (.+)$", dockerfile, re.MULTILINE)

    assert entrypoints == ['["/app/entrypoint.sh"]']


@pytest.mark.parametrize(
    "path",
    [
        "docs/content/docs/documentation/milvus_migration.mdx",
        "docs/content/docs/documentation/sql_migration.mdx",
        *sorted(
            str(p.relative_to(ROOT)) for p in (ROOT / "openrag/services/persistence/migrations/milvus").glob("*.py")
        ),
    ],
)
def test_documented_commands_keep_the_entrypoint(path: str) -> None:
    # Inline `code` in prose may name the flag (to warn against it); commands
    # live in code blocks and docstrings.
    text = re.sub(r"(?<!`)`[^`\n]+`(?!`)", "", (ROOT / path).read_text())

    assert not re.search(r'--entrypoint\s+"(?:"|uv run)', text), (
        f"{path}: overriding the entrypoint runs uv as root (see #1066)"
    )
    # `docker compose exec` skips the entrypoint and starts as root, so it must
    # call it explicitly before anything that runs Python from the venv, or (for
    # images up to 2.3.5, whose entrypoint ignores its arguments) do what it does:
    # run as the app user with umask 002.
    commands = re.sub(r"\\\n\s*", " ", text).splitlines()
    for command in commands:
        if re.search(r"\bexec\b.*\b(?:uv run|alembic)\b", command) and "compose exec" in command:
            as_app_user = "--user" in command and "umask 002" in command
            assert "/app/entrypoint.sh" in command or as_app_user, (
                f"{path}: `{command.strip()}` runs as root (see #1066)"
            )
