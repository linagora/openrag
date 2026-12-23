"""
Prometheus-compatible monitoring for OpenRAG.

Exposes request metrics (count, failures, duration histograms)
via prometheus_client.
"""

import threading
import time
from collections.abc import Mapping

from core.models.readiness import ReadinessSnapshot
from core.observability.metric_specs import INGEST_TASK_STATE_VALUES, ORPHAN_SWEEP_CLASSIFICATION_VALUES
from core.observability.metric_specs import INGEST_TASKS as INGEST_TASKS_SPEC
from core.observability.metric_specs import JOBS_OLDEST_QUEUED_SECONDS as JOBS_OLDEST_QUEUED_SECONDS_SPEC
from core.observability.metric_specs import JOBS_QUEUED as JOBS_QUEUED_SPEC
from core.observability.metric_specs import ORPHAN_SWEEP_CHUNKS as ORPHAN_SWEEP_CHUNKS_SPEC
from core.observability.metric_specs import ORPHAN_SWEEP_DELETED_CHUNKS_TOTAL as ORPHAN_SWEEP_DELETED_CHUNKS_TOTAL_SPEC
from core.observability.metric_specs import ORPHAN_SWEEP_DURATION_SECONDS as ORPHAN_SWEEP_DURATION_SECONDS_SPEC
from core.observability.metric_specs import ORPHAN_SWEEP_FAILED_PARTITIONS as ORPHAN_SWEEP_FAILED_PARTITIONS_SPEC
from core.observability.metric_specs import ORPHAN_SWEEP_LAST_ROUND_TIMESTAMP as ORPHAN_SWEEP_LAST_ROUND_TIMESTAMP_SPEC
from core.observability.metric_specs import ORPHAN_SWEEP_UNVERIFIED_FILES as ORPHAN_SWEEP_UNVERIFIED_FILES_SPEC
from core.ports.job_repo import QueueLaneStats
from prometheus_client import (
    REGISTRY,
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)

# ---------------------------------------------------------------------------
# Registry — use the default global registry so all metrics are auto-collected
# ---------------------------------------------------------------------------

# -- Request metrics --------------------------------------------------------

ORPHAN_CHUNKS_DROPPED = Counter(
    "openrag_retrieval_orphan_chunks_dropped_total",
    "Chunk-drop occurrences for files absent from the catalog; repeated retrievals can count the same chunk again",
)

STALE_CHUNKS_DROPPED = Counter(
    "openrag_retrieval_stale_chunks_dropped_total",
    "Chunk-drop occurrences where the chunk timestamp differs from the catalog version",
)

REQUEST_COUNT = Counter(
    "openrag_http_requests_total",
    "Total number of HTTP requests",
    ["method", "endpoint", "status_code"],
)

REQUEST_FAILURES = Counter(
    "openrag_http_request_failures_total",
    "Total number of failed HTTP requests (status >= 400)",
    ["method", "endpoint", "status_code"],
)

REQUEST_DURATION = Histogram(
    "openrag_http_request_duration_seconds",
    "HTTP request duration in seconds",
    ["method", "endpoint"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, float("inf")),
)


class ModelEndpointReadinessMetrics:
    """Synchronize the current bounded model-endpoint readiness series."""

    def __init__(self, registry: CollectorRegistry = REGISTRY) -> None:
        self._ready = Gauge(
            "openrag_model_endpoint_ready",
            "Whether a default or referenced model endpoint is ready",
            ["provider", "kind"],
            registry=registry,
        )
        self._discovery_up = Gauge(
            "openrag_model_endpoint_discovery_up",
            "Whether the authoritative model endpoint snapshot was read successfully",
            registry=registry,
        )
        self._published: set[tuple[str, str]] = set()
        self._lock = threading.Lock()
        self._discovery_up.set(0)

    def publish(self, snapshot: ReadinessSnapshot) -> None:
        current = {(endpoint.provider, endpoint.kind): endpoint.status for endpoint in snapshot.model_endpoints}
        with self._lock:
            for provider, kind in self._published - current.keys():
                self._ready.remove(provider, kind)
            for (provider, kind), status in current.items():
                self._ready.labels(provider=provider, kind=kind).set(status == "ok")
            self._published = set(current)
            self._discovery_up.set(snapshot.checks.get("model_endpoint_discovery") == "ok")


MODEL_ENDPOINT_READINESS_METRICS = ModelEndpointReadinessMetrics()


def record_request(method: str, path: str, status_code: int, duration: float) -> None:
    """Record metrics for a completed HTTP request."""
    sc = str(status_code)
    REQUEST_COUNT.labels(method=method, endpoint=path, status_code=sc).inc()
    if status_code >= 400:
        REQUEST_FAILURES.labels(method=method, endpoint=path, status_code=sc).inc()
    REQUEST_DURATION.labels(method=method, endpoint=path).observe(duration)


# -- Ingestion backlog ------------------------------------------------------
# Sampled at scrape time rather than maintained by hand: a gauge incremented on
# each transition would drift on every actor restart, cancellation or fenced
# task. The count comes from the durable ``jobs`` table reconciled with the
# TaskStateManager (``JobService.get_active_task_counts``). Built from the shared spec so it cannot diverge from the worker-side
# metrics in name or labels.

INGEST_TASKS = Gauge(
    INGEST_TASKS_SPEC.name,
    INGEST_TASKS_SPEC.description,
    list(INGEST_TASKS_SPEC.labels),
)


def set_ingest_task_counts(counts: Mapping[str, int]) -> None:
    """Publish the in-flight task counts.

    Only the declared states are published. ``counts`` originates from the task
    state machine, so an unexpected key would be a bug rather than an attack —
    but it would still mint a Prometheus series, and silently dropping it keeps
    that impossible by construction rather than by review.

    Every declared state is written on every call, including zeros: an absent
    series and a genuinely empty queue must not look the same on a dashboard.
    """
    for state in INGEST_TASK_STATE_VALUES:
        INGEST_TASKS.labels(state=state).set(counts.get(state, 0))


def clear_ingest_task_counts() -> None:
    """Withdraw the gauge when the count could not be read.

    Leaving the previous values in place would report a stale backlog as the
    current one, which is worse than reporting nothing: the series simply goes
    absent and the panel shows no data.
    """
    INGEST_TASKS.clear()


# -- Indexing queue ---------------------------------------------------------
# Sampled at scrape time from the ``jobs`` table, like ``openrag_ingest_tasks``:
# the queue's state lives there, so a gauge maintained by hand would drift. The
# API serves these because it is the process that is always up; a worker pool
# scaled to zero has nothing to export them.

JOBS_QUEUED = Gauge(JOBS_QUEUED_SPEC.name, JOBS_QUEUED_SPEC.description, list(JOBS_QUEUED_SPEC.labels))
JOBS_OLDEST_QUEUED_SECONDS = Gauge(
    JOBS_OLDEST_QUEUED_SECONDS_SPEC.name,
    JOBS_OLDEST_QUEUED_SECONDS_SPEC.description,
    list(JOBS_OLDEST_QUEUED_SECONDS_SPEC.labels),
)


def set_queue_lane_stats(stats: Mapping[str, QueueLaneStats]) -> None:
    """Publish each lane's depth and oldest wait.

    ``stats`` comes from ``JobService.get_queue_lane_stats``, which fills every
    lane, so a lane never goes absent because it is empty. A lane with nothing
    waiting for a worker reports an age of 0.
    """
    for lane, lane_stats in stats.items():
        JOBS_QUEUED.labels(lane=lane).set(lane_stats.queued)
        JOBS_OLDEST_QUEUED_SECONDS.labels(lane=lane).set(lane_stats.oldest_waiting_seconds or 0.0)


def clear_queue_lane_stats() -> None:
    """Withdraw both gauges when the queue could not be read.

    A stale depth or age reported as current would hold KEDA's scale-out up, or
    hide a stuck lane. The series go absent: a KEDA trigger with
    ``ignoreNullValues: "false"`` then keeps its replicas (see metrics_reference.md).
    """
    JOBS_QUEUED.clear()
    JOBS_OLDEST_QUEUED_SECONDS.clear()


# -- Orphan sweep -----------------------------------------------------------
# One API process runs the sweep, so only that one has the gauges; they are
# labelled by mode, which also keeps them absent everywhere else.


ORPHAN_SWEEP_CHUNKS = Gauge(
    ORPHAN_SWEEP_CHUNKS_SPEC.name, ORPHAN_SWEEP_CHUNKS_SPEC.description, list(ORPHAN_SWEEP_CHUNKS_SPEC.labels)
)
ORPHAN_SWEEP_UNVERIFIED_FILES = Gauge(
    ORPHAN_SWEEP_UNVERIFIED_FILES_SPEC.name,
    ORPHAN_SWEEP_UNVERIFIED_FILES_SPEC.description,
    list(ORPHAN_SWEEP_UNVERIFIED_FILES_SPEC.labels),
)
ORPHAN_SWEEP_FAILED_PARTITIONS = Gauge(
    ORPHAN_SWEEP_FAILED_PARTITIONS_SPEC.name,
    ORPHAN_SWEEP_FAILED_PARTITIONS_SPEC.description,
    list(ORPHAN_SWEEP_FAILED_PARTITIONS_SPEC.labels),
)
ORPHAN_SWEEP_DURATION_SECONDS = Gauge(
    ORPHAN_SWEEP_DURATION_SECONDS_SPEC.name,
    ORPHAN_SWEEP_DURATION_SECONDS_SPEC.description,
    list(ORPHAN_SWEEP_DURATION_SECONDS_SPEC.labels),
)
ORPHAN_SWEEP_LAST_ROUND_TIMESTAMP = Gauge(
    ORPHAN_SWEEP_LAST_ROUND_TIMESTAMP_SPEC.name,
    ORPHAN_SWEEP_LAST_ROUND_TIMESTAMP_SPEC.description,
    list(ORPHAN_SWEEP_LAST_ROUND_TIMESTAMP_SPEC.labels),
)
ORPHAN_SWEEP_DELETED_CHUNKS_TOTAL = Counter(
    ORPHAN_SWEEP_DELETED_CHUNKS_TOTAL_SPEC.name, ORPHAN_SWEEP_DELETED_CHUNKS_TOTAL_SPEC.description
)


def set_orphan_sweep_stats(totals: Mapping[str, int], *, delete: bool, duration_seconds: float) -> None:
    """Publish a finished round's counts (``OrphanSweeper.run_once``)."""
    mode = "delete" if delete else "report"
    for classification in ORPHAN_SWEEP_CLASSIFICATION_VALUES:
        ORPHAN_SWEEP_CHUNKS.labels(mode=mode, classification=classification).set(totals[f"{classification}_chunks"])
    ORPHAN_SWEEP_UNVERIFIED_FILES.labels(mode=mode).set(totals["unverified_files"])
    ORPHAN_SWEEP_FAILED_PARTITIONS.labels(mode=mode).set(totals["failed_partitions"])
    ORPHAN_SWEEP_DURATION_SECONDS.labels(mode=mode).set(duration_seconds)
    ORPHAN_SWEEP_LAST_ROUND_TIMESTAMP.labels(mode=mode).set(time.time())


def record_orphan_sweep_deleted_chunks(count: int) -> None:
    """Count chunks as they are removed, so a round that then fails still counts them."""
    ORPHAN_SWEEP_DELETED_CHUNKS_TOTAL.inc(count)


def clear_orphan_sweep_stats() -> None:
    """Withdraw the gauges when this process stops running the sweep."""
    for gauge in (
        ORPHAN_SWEEP_CHUNKS,
        ORPHAN_SWEEP_UNVERIFIED_FILES,
        ORPHAN_SWEEP_FAILED_PARTITIONS,
        ORPHAN_SWEEP_DURATION_SECONDS,
        ORPHAN_SWEEP_LAST_ROUND_TIMESTAMP,
    ):
        gauge.clear()


def get_metrics() -> bytes:
    """Return all metrics in Prometheus text exposition format."""
    return generate_latest()
