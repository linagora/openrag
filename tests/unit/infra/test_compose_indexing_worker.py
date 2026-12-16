"""The indexing queue's worker in Compose: off by default, never mistaken for the API."""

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


def test_compose_waits_for_the_longest_stop_the_worker_can_take() -> None:
    """A job still running past --shutdown-grace is cleaned up and given back before Compose kills the worker (#1103).

    Every step of the stop is bounded, and the budget covers their sum (#1614 review): the grace; then the longest
    of a stopped job's wait for its vector write (``vectordb.timeout``, so nothing lands after its give-back) or its
    catalog write, and a reporting job's finish window plus its wait for a report in flight and for its row after a
    lost answer; then the job's cleanup, give-back, callback and upload settlement; then the callbacks left to finish
    (and the 1 s their cancel gets), after the stage history's drain; the heartbeat's stop and the container's; and the
    exit watchdog's wait for threads left running. Raising any of these without the budget fails here.
    """
    from core.config.infrastructure import VectorDBConfig
    from di.indexing_worker import CONTAINER_SHUTDOWN_TIMEOUT_SECONDS, EXIT_WATCHDOG_SECONDS
    from services.workers.indexer_actor import CATALOG_WRITE_WAIT_SECONDS
    from services.workers.indexing_worker import (
        CALLBACK_TIMEOUT_SECONDS,
        CLEANUP_TIMEOUT_SECONDS,
        FINISH_TIMEOUT_SECONDS,
        GIVE_BACK_TIMEOUT_SECONDS,
        HEARTBEAT_SECONDS,
        SETTLE_UPLOAD_TIMEOUT_SECONDS,
        STAGE_WRITER_CLOSE_TIMEOUT_SECONDS,
    )
    from services.workers.jobs_task_state import REPORT_WAIT_SECONDS

    worker = _services()["indexing-worker-cpu"]
    command = worker["command"]
    grace = float(command[command.index("--shutdown-grace") + 1])
    stopped = max(
        VectorDBConfig.model_fields["timeout"].default,
        CATALOG_WRITE_WAIT_SECONDS,
        # A stopped report waited for past its limit, then its row read to learn how it ended (``_ended_as_recorded``),
        # each bounded by REPORT_WAIT_SECONDS.
        FINISH_TIMEOUT_SECONDS + 2 * REPORT_WAIT_SECONDS,
    )
    after = (
        CLEANUP_TIMEOUT_SECONDS + GIVE_BACK_TIMEOUT_SECONDS + CALLBACK_TIMEOUT_SECONDS + SETTLE_UPLOAD_TIMEOUT_SECONDS
    )
    stage_history = STAGE_WRITER_CLOSE_TIMEOUT_SECONDS  # QueueWorker._close_stage_writer
    held_callbacks = CALLBACK_TIMEOUT_SECONDS  # QueueWorker._finish_held
    heartbeat_stop = HEARTBEAT_SECONDS + 5.0  # Heartbeat.stop's default join
    # The sweeper's drain and the pools' close, then 1 s for the tasks left once cancelled.
    container_stop = CONTAINER_SHUTDOWN_TIMEOUT_SECONDS + 1.0
    # Then a thread a cancelled run left running gets this long before the process exits anyway.
    threads_left = EXIT_WATCHDOG_SECONDS

    assert worker["stop_grace_period"].endswith("s")
    assert float(worker["stop_grace_period"][:-1]) > (
        grace + stopped + after + stage_history + held_callbacks + 1.0 + heartbeat_stop + container_stop + threads_left
    )
