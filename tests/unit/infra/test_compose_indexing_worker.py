"""The indexing queue's worker in Compose: off by default, never mistaken for the API (IDX_03, 3c)."""

from pathlib import Path

import yaml

COMPOSE = Path(__file__).resolve().parents[3] / "infra/compose/docker-compose.yaml"


def _services() -> dict:
    return yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]


def test_the_worker_runs_only_under_the_queue_profile() -> None:
    worker = _services()["indexing-worker-cpu"]

    assert worker["profiles"] == ["queue"]
    assert worker["restart"] == "on-failure"
    assert worker["command"][:5] == ["uv", "run", "--no-dev", "-m", "di.indexing_worker"]
    assert worker["command"][5:7] == ["--lane", "cpu"]


def test_the_worker_publishes_nothing_and_does_not_answer_for_the_api() -> None:
    """The template's ports and its `openrag` alias are the API's: a worker that kept them would take its traffic."""
    worker = _services()["indexing-worker-cpu"]

    assert worker["ports"] == []
    assert worker["networks"] == {"default": {}}


def test_compose_waits_for_the_grace_then_a_write_in_flight_then_the_cleanup_and_the_give_back() -> None:
    """A job still running past --shutdown-grace is cleaned up and given back before Compose kills the worker (#1103).

    Stopped during a vector write, the job first waits for that write, up to ``vectordb.timeout``, so nothing lands
    after its give-back (#1614 review): the budget covers that wait too.
    """
    from core.config.infrastructure import VectorDBConfig
    from services.workers.indexing_worker import (
        CLEANUP_TIMEOUT_SECONDS,
        FINISH_TIMEOUT_SECONDS,
        GIVE_BACK_TIMEOUT_SECONDS,
    )

    worker = _services()["indexing-worker-cpu"]
    command = worker["command"]
    grace = float(command[command.index("--shutdown-grace") + 1])
    # A stopped job's write and a reporting job's finish run alongside: the longer one counts.
    write = max(VectorDBConfig.model_fields["timeout"].default, FINISH_TIMEOUT_SECONDS)

    assert worker["stop_grace_period"].endswith("s")
    assert float(worker["stop_grace_period"][:-1]) > grace + write + CLEANUP_TIMEOUT_SECONDS + GIVE_BACK_TIMEOUT_SECONDS
