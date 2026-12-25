"""The indexing queue's worker in Compose: off by default, never mistaken for the API."""

import re
from pathlib import Path

import pytest
import yaml

COMPOSE_DIR = Path(__file__).resolve().parents[3] / "infra/compose"
COMPOSE = COMPOSE_DIR / "docker-compose.yaml"


def _services() -> dict:
    return yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]


WORKERS = ["indexing-worker-cpu", "indexing-worker-gpu"]


QUEUE_PROFILES = {"queue", "queue-gpu"}


def _selected(profiles: set[str]) -> set[str]:
    """The services ``docker compose --profile ...`` starts: those with no profile, or with one of ``profiles``."""
    return {
        name
        for name, service in _services().items()
        if not service.get("profiles") or set(service["profiles"]) & profiles
    }


def _uses_a_gpu(service: dict) -> bool:
    devices = ((service.get("deploy") or {}).get("resources") or {}).get("reservations", {}).get("devices") or []
    return service.get("runtime") == "nvidia" or any("gpu" in device.get("capabilities", []) for device in devices)


@pytest.mark.parametrize(
    ("name", "profiles", "lanes"),
    [
        ("indexing-worker-cpu", ["queue"], ["--lane", "cpu"]),
        ("indexing-worker-gpu", ["queue-gpu"], ["--lane", "gpu-marker", "--lane", "gpu-docling"]),
    ],
)
def test_the_worker_runs_only_under_its_queue_profile(name, profiles, lanes) -> None:
    worker = _services()[name]

    assert worker["profiles"] == profiles
    assert worker["restart"] == "on-failure"
    assert worker["command"][:5] == ["uv", "run", "--no-dev", "-m", "di.indexing_worker"]
    assert worker["command"][5 : 5 + len(lanes)] == lanes


def test_the_cpu_command_starts_nothing_that_needs_a_gpu() -> None:
    """The CPU worker's documented command, ``--profile cpu --profile queue``, must not start the GPU worker."""
    selected = _selected({"cpu", "queue"})

    assert "indexing-worker-cpu" in selected
    assert [name for name in sorted(selected) if _uses_a_gpu(_services()[name])] == []


def test_the_gpu_command_starts_both_workers() -> None:
    selected = _selected({"", "queue", "queue-gpu"})

    assert {"openrag", "indexing-worker-cpu", "indexing-worker-gpu"} <= selected


def test_the_gpu_worker_gets_the_gpu_and_keeps_the_api_s_settings() -> None:
    services = _services()
    worker, api = services["indexing-worker-gpu"], services["openrag"]

    assert worker["runtime"] == "nvidia"
    assert worker["deploy"] == api["deploy"]
    assert {key: value for key, value in worker["environment"].items() if key != "AUDIOLOADER"} == api["environment"]
    assert worker["shm_size"] == api["shm_size"]  # Marker's and Docling's children share tensors through /dev/shm


@pytest.mark.parametrize("name", WORKERS)
def test_the_worker_publishes_nothing_and_does_not_answer_for_the_api(name) -> None:
    """The template's ports and its `openrag` alias are the API's: a worker that kept them would take its traffic."""
    worker = _services()[name]

    assert worker["ports"] == []
    assert worker["networks"] == {"default": {}}


def test_prometheus_scrapes_every_worker_on_its_metrics_port_with_the_api_bearer() -> None:
    """#1601: without Ray the ingestion metrics are recorded in the worker. A scrape on another port, or without the
    bearer, leaves the ingestion panels and OpenRagIngestFailureRate reading nothing."""
    from di.indexing_worker import DEFAULT_METRICS_PORT

    config = yaml.safe_load((COMPOSE_DIR / "prometheus/prometheus.yml").read_text(encoding="utf-8"))
    jobs = {job["job_name"]: job for job in config["scrape_configs"]}
    worker = jobs["openrag-indexing-worker"]

    assert worker["authorization"] == jobs["openrag"]["authorization"]
    assert worker["dns_sd_configs"] == [{"names": list(WORKERS), "type": "A", "port": DEFAULT_METRICS_PORT}]
    for name in WORKERS:
        assert "--metrics-port" not in _services()[name]["command"]
    # OpenRagTargetDown watches job=~".*openrag.*".
    assert re.fullmatch(".*openrag.*", worker["job_name"])


@pytest.mark.parametrize("name", WORKERS)
def test_compose_waits_for_the_longest_stop_the_worker_can_take(name) -> None:
    """A job still running past --shutdown-grace is cleaned up and given back before Compose kills the worker (#1103).

    Every step of the stop is bounded, and the budget covers their sum (#1614 review): the grace; then the longest
    of a stopped job's wait for its vector write (``vectordb.timeout`` capped at MAX_VECTOR_WRITE_WAIT_SECONDS, so nothing lands after its give-back) or its
    catalog write, and a reporting job's finish window plus its wait for a report in flight and for its row after a
    lost answer; then the job's cleanup, give-back, callback and upload settlement; then the callbacks left to finish
    (and the 1 s their cancel gets), after the stage history's drain; the heartbeat's stop and the container's; and the
    exit watchdog's wait for threads left running. Raising any of these without the budget fails here.
    """
    from di.indexing_worker import CONTAINER_SHUTDOWN_TIMEOUT_SECONDS, EXIT_WATCHDOG_SECONDS
    from services.workers.indexer_actor import CATALOG_WRITE_WAIT_SECONDS
    from services.workers.indexing_worker import (
        CALLBACK_TIMEOUT_SECONDS,
        DRAIN_ABANDON_TIMEOUT_SECONDS,
        ENGINE_CLOSE_TIMEOUT_SECONDS,
        FINISH_TIMEOUT_SECONDS,
        HEARTBEAT_SECONDS,
        MAX_VECTOR_WRITE_WAIT_SECONDS,
        STAGE_WRITER_CLOSE_TIMEOUT_SECONDS,
    )
    from services.workers.jobs_task_state import REPORT_WAIT_SECONDS

    worker = _services()[name]
    command = worker["command"]
    grace = float(command[command.index("--shutdown-grace") + 1])
    stopped = max(
        MAX_VECTOR_WRITE_WAIT_SECONDS,
        CATALOG_WRITE_WAIT_SECONDS,
        # A stopped report waited for past its limit, then its row read to learn how it ended (``_ended_as_recorded``),
        # each bounded by REPORT_WAIT_SECONDS.
        FINISH_TIMEOUT_SECONDS + 2 * REPORT_WAIT_SECONDS,
    )
    # The drain's bounded wait for the stopped runs to unwind (``DRAIN_ABANDON_TIMEOUT_SECONDS`` is exactly this
    # sum); a run stuck on the database is abandoned instead of holding the stop past the budget.
    after = DRAIN_ABANDON_TIMEOUT_SECONDS
    # The engines' close after the drain (a CPU lane has none), their children's kill included: the worker waits
    # for it no longer than this (``QueueWorker._close_engines``).
    engines = ENGINE_CLOSE_TIMEOUT_SECONDS
    stage_history = STAGE_WRITER_CLOSE_TIMEOUT_SECONDS  # QueueWorker._close_stage_writer
    held_callbacks = CALLBACK_TIMEOUT_SECONDS  # QueueWorker._finish_held
    heartbeat_stop = HEARTBEAT_SECONDS + 5.0  # Heartbeat.stop's default join
    # The sweeper's drain and the pools' close, then 1 s for the tasks left once cancelled.
    container_stop = CONTAINER_SHUTDOWN_TIMEOUT_SECONDS + 1.0
    # Then a thread a cancelled run left running gets this long before the process exits anyway.
    threads_left = EXIT_WATCHDOG_SECONDS

    assert worker["stop_grace_period"].endswith("s")
    assert float(worker["stop_grace_period"][:-1]) > (
        grace
        + stopped
        + after
        + engines
        + stage_history
        + held_callbacks
        + 1.0
        + heartbeat_stop
        + container_stop
        + threads_left
    )


def test_every_queue_worker_is_in_the_s3_and_logging_overlays() -> None:
    """Ahmath on #1614: a worker the S3 overlay leaves on the filesystem can't read an upload the API stored in the
    bucket, and one the logging overlay leaves out logs plain text Alloy doesn't ship. Every queue worker service
    gets the API's store, JSON logs, and Alloy's keep rule."""
    workers = {name for name, service in _services().items() if QUEUE_PROFILES & set(service.get("profiles") or [])}
    s3 = yaml.safe_load((COMPOSE_DIR / "s3.docker-compose.yaml").read_text(encoding="utf-8"))["services"]
    logging = yaml.safe_load((COMPOSE_DIR / "logging.docker-compose.yaml").read_text(encoding="utf-8"))["services"]
    alloy = (COMPOSE_DIR / "alloy" / "config.alloy").read_text(encoding="utf-8")
    [kept] = re.findall(r'regex\s*=\s*"([^"]*openrag[^"]*)"', alloy)

    assert workers == set(WORKERS)
    for name in workers:
        assert s3[name]["environment"]["UPLOAD_STORE"] == "${UPLOAD_STORE:-s3}"
        assert "s3-bucket" in s3[name]["depends_on"]
        assert logging[name]["environment"]["LOG_FORMAT"] == "json"
        assert re.fullmatch(kept, name)


@pytest.mark.parametrize("name", WORKERS)
def test_the_worker_alone_sends_audio_to_the_speech_to_text_endpoint(name) -> None:
    """The local Whisper loader runs on Ray. Set on the worker, not in the shared env file, a Ray API keeps its own."""
    services = _services()
    worker_env = services[name]["environment"]
    api_env = services["openrag"]["environment"]

    assert worker_env["AUDIOLOADER"] == "OpenAIAudioLoader"
    assert "AUDIOLOADER" not in api_env
    # The worker keeps the env every API variant shares.
    assert {key: value for key, value in worker_env.items() if key != "AUDIOLOADER"}.items() <= api_env.items()
