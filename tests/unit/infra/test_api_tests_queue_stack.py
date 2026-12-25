"""The stack of the api-tests jobs, and its check that nothing runs Ray (#1602)."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
API_RUN = ROOT / "tests/integration/api/api_run"

_TCP_HEADER = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
_API_TOP = "UID   PID   CMD\n10001 4242  /app/.venv/bin/python uvicorn api.main:app --host 0.0.0.0 --port 8080\n"


def _socket(address: str, state: str = "0A") -> str:
    return f"   0: {address} 00000000:0000 {state} 00000000:00000000 00:00000000 00000000 10001 0 1 1 0 100 0 0 10 0\n"


API_SOCKETS = _TCP_HEADER + _socket("00000000:1F90")


@pytest.fixture(scope="module")
def check():
    spec = importlib.util.spec_from_file_location("check_no_ray", API_RUN / "scripts/check_no_ray.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_an_api_on_its_one_port_passes(check):
    # Docker's resolver, and a connection to Postgres.
    others = _socket("0B00007F:8D3B") + _socket("0200A8C0:C350", state="01")

    assert check.problems("openrag", _API_TOP, API_SOCKETS + others) == []


@pytest.mark.parametrize(
    "process",
    [
        "/app/.venv/lib/python3.12/site-packages/ray/core/src/ray/raylet/raylet --raylet_socket_name=/tmp/ray",
        "/app/.venv/lib/python3.12/site-packages/ray/core/src/ray/gcs/gcs_server --log_dir=/tmp/ray",
        "ray::TaskStateManager",
    ],
)
def test_a_ray_process_is_found(check, process):
    [problem] = check.problems("openrag", f"{_API_TOP}10001 4300  {process}\n", API_SOCKETS)

    assert "Ray process" in problem


def test_a_port_that_is_not_the_services_is_found_whatever_its_address(check):
    dashboard_on_loopback = _socket("0100007F:2049")

    [problem] = check.problems("openrag", _API_TOP, API_SOCKETS + dashboard_on_loopback)

    assert "8265" in problem


def test_a_service_that_does_not_run_is_not_a_pass(check):
    assert len(check.problems("indexing-worker-cpu", "", "")) == 2


def test_the_worker_gets_the_api_settings_and_starts_with_it():
    services = yaml.safe_load((API_RUN / "docker-compose.yaml").read_text(encoding="utf-8"))["services"]
    api, worker = services["openrag"], services["indexing-worker-cpu"]

    assert "profiles" not in worker
    # The api-tests-ray-* jobs start it too.
    assert "--exit-on-ray" in worker["command"]
    assert (worker["image"], worker["environment"]) == (api["image"], api["environment"])
    # Where the API stores the uploads.
    assert "test_data:/app/data" in worker["volumes"]


@pytest.mark.parametrize(
    ("job", "backend", "fences"),
    [
        ("api-tests", "queue", "postgres"),
        ("api-tests-ray-backend", "ray", "postgres"),
        ("api-tests-ray-fences", "ray", "ray"),
    ],
)
def test_each_job_configures_a_stack_the_api_accepts(monkeypatch, job, backend, fences):
    """The stack's env as Compose reads it in the job, through the app's loader and its startup check."""
    from core.config import load_config
    from core.config.indexing_backend import check_indexing_backend

    jobs = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))["jobs"]
    job_env = jobs[job].get("env", {})
    api = yaml.safe_load((API_RUN / "docker-compose.yaml").read_text(encoding="utf-8"))["services"]["openrag"]
    stack = dict(entry.split("=", 1) for entry in api["environment"])
    for name in ("INDEXING_BACKEND", "FILE_FENCES"):
        assert stack[name].startswith(f"${{{name}:-"), name
        monkeypatch.setenv(name, job_env.get(name) or stack[name].removeprefix(f"${{{name}:-").removesuffix("}"))
    assert set(job_env) <= {"INDEXING_BACKEND", "FILE_FENCES"}
    monkeypatch.setenv("INDEXING_SECRETS_KEY", stack["INDEXING_SECRETS_KEY"])
    for name in ("ENABLE_RAY_SERVE", "RAY_ADDRESS", "AUDIOLOADER"):
        monkeypatch.delenv(name, raising=False)

    settings = load_config(overrides={})

    assert (settings.loader.indexing_backend, settings.loader.file_fences) == (backend, fences)
    check_indexing_backend(settings)
