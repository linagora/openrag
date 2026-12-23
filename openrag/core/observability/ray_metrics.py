"""The ingestion metrics, recorded wherever indexing runs.

Under Ray, indexing runs in actors, where a ``prometheus_client`` counter would
be incremented into a registry nothing ever scrapes. Without Ray (the queue
worker, ``INDEXING_BACKEND=queue``) there is no actor and no Ray metrics agent,
and only ``prometheus_client`` reaches a scrape. So each metric here picks its
backend on its first write, by the rule every metric recorded on both sides of
Ray follows (``_dual_backend``): Ray's in an actor, ``prometheus_client`` in any
other process, whose ``/metrics`` serves it.

Every metric is built from :mod:`core.observability.metric_specs`, so the two
backends cannot drift in name, label set or bucket layout, and the dashboards
and alert rules read either.

**How these reach Prometheus.** Outside Ray, through the ``/metrics`` of the
process that records them: the API's, or the queue worker's own
(``di.indexing_worker --metrics-port``). Under Ray, Ray's per-node metrics agent collects from every
local actor and exposes them on the node's ``MetricsExportPort``
(``--metrics-export-port=8090``, see ``infra/charts/openrag-stack/templates/raycluster.yaml``),
scraped by the chart's ``PodMonitor``. Ray prefixes every name with ``ray_``, and
that ``PodMonitor`` strips it again: a spec named
``openrag_ingest_documents_total`` is exported as
``ray_openrag_ingest_documents_total`` and queried under its spec name, like the
API's own series.

**Querying them.** Ray attaches ``WorkerId``, ``SessionName``, ``NodeAddress``,
``Component`` and ``Version``. Always aggregate those away and always rate
before summing::

    sum without(WorkerId, SessionName, NodeAddress, Component, Version) (
        rate(openrag_ingest_documents_total[5m])
    )

Per-worker counters reset when an actor dies, and ``rate()`` only detects a
reset within a single series — ``rate(sum(...))`` silently loses those resets.
Never drop ``WorkerId`` at scrape time: it is what keeps concurrent workers'
series distinct, and collapsing them puts duplicate samples in one scrape, which
Prometheus rejects wholesale.

**Recording is best-effort, always.** Every function here swallows its own
errors. An indexing task must never fail because a metric could not be written —
and ``observe_stage_duration`` is called from a ``finally`` block, where a raise
would mask the pipeline's real exception. Failures are warned once per metric,
so a broken one is visible without flooding a log that these run against on
every document.

**A caveat on silence.** A metric recorded in a process nobody scrapes is
lost without an error, so "no series in Prometheus" and "this code never ran"
look identical from the outside. The unit tests therefore assert that each call
site is reached.
"""

from __future__ import annotations

import math
import threading
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal

from core.observability._dual_backend import Instrument, PrometheusInstrument, RayInstrument, use_ray_backend
from core.observability._reporting import report_once
from core.observability.metric_specs import (
    INGEST_CLOCK_SKEW_TOTAL,
    INGEST_DOCUMENTS_TOTAL,
    INGEST_LAST_PARSE_TIMESTAMP,
    INGEST_QUEUE_WAIT_SECONDS,
    INGEST_STAGE_DURATION_SECONDS,
    INGEST_STAGE_EVENT_DROP_REASONS,
    INGEST_STAGE_EVENT_DROPPED_TOTAL,
    INGEST_STAGE_EVENT_QUEUE_SIZE,
    INGEST_STAGE_EVENT_WRITE_RESULTS,
    INGEST_STAGE_EVENT_WRITE_SECONDS,
    INGEST_STAGE_EVENT_WRITE_TOTAL,
    INGEST_STAGE_HISTORY_INCOMPLETE,
    INGEST_STAGE_HISTORY_PENDING,
    INGEST_STATUS_VALUES,
    MetricSpec,
)

if TYPE_CHECKING:
    from prometheus_client import CollectorRegistry

_Kind = Literal["counter", "histogram", "gauge"]


def _build(spec: MetricSpec, kind: _Kind, *, registry: CollectorRegistry | None = None) -> Instrument:
    """``spec``'s instrument, on the backend this process is scraped through.

    ``registry`` is for tests; a process records into the default one, which
    ``/metrics`` serves.
    """
    if use_ray_backend():
        from ray.util import metrics

        if kind == "counter":
            return RayInstrument(metrics.Counter(spec.name, description=spec.description, tag_keys=spec.labels))
        if kind == "histogram":
            return RayInstrument(
                metrics.Histogram(
                    spec.name, description=spec.description, boundaries=list(spec.buckets or ()), tag_keys=spec.labels
                )
            )
        return RayInstrument(metrics.Gauge(spec.name, description=spec.description, tag_keys=spec.labels))

    import prometheus_client

    labels = list(spec.labels)
    target = registry if registry is not None else prometheus_client.REGISTRY
    if kind == "counter":
        return PrometheusInstrument(prometheus_client.Counter(spec.name, spec.description, labels, registry=target))
    if kind == "histogram":
        return PrometheusInstrument(
            prometheus_client.Histogram(
                spec.name, spec.description, labels, buckets=spec.buckets or (), registry=target
            )
        )
    return PrometheusInstrument(prometheus_client.Gauge(spec.name, spec.description, labels, registry=target))


class _Metric:
    """One spec's instrument, built on its first write rather than at import.

    Importing this module must not pick a backend: it is imported in the API
    process, in Ray actors and in the queue worker, and only a write knows which
    process it runs in. Built once, under a lock: a ``prometheus_client``
    metric registered twice raises.
    """

    def __init__(self, spec: MetricSpec, kind: _Kind) -> None:
        self._spec = spec
        self._kind = kind
        self._instrument: Instrument | None = None
        self._lock = threading.Lock()

    def _get(self) -> Instrument:
        if self._instrument is None:
            with self._lock:
                if self._instrument is None:
                    self._instrument = _build(self._spec, self._kind)
        return self._instrument

    def inc(self, value: float = 1, tags: dict[str, str] | None = None) -> None:
        self._get().inc(value, tags or {})

    def observe(self, value: float, tags: dict[str, str] | None = None) -> None:
        self._get().observe(value, tags or {})

    def set(self, value: float, tags: dict[str, str] | None = None) -> None:
        self._get().set(value, tags or {})

    def start_at_zero(self, tags: dict[str, str] | None = None) -> None:
        self._get().start_at_zero(tags or {})


def _counter(spec: MetricSpec) -> _Metric:
    return _Metric(spec, "counter")


def _histogram(spec: MetricSpec) -> _Metric:
    return _Metric(spec, "histogram")


def _gauge(spec: MetricSpec) -> _Metric:
    return _Metric(spec, "gauge")


_DOCUMENTS_TOTAL = _counter(INGEST_DOCUMENTS_TOTAL)
_STAGE_DURATION = _histogram(INGEST_STAGE_DURATION_SECONDS)
_QUEUE_WAIT = _histogram(INGEST_QUEUE_WAIT_SECONDS)
_CLOCK_SKEW_TOTAL = _counter(INGEST_CLOCK_SKEW_TOTAL)
_LAST_PARSE_TIMESTAMP = _gauge(INGEST_LAST_PARSE_TIMESTAMP)
_STAGE_EVENT_QUEUE_SIZE = _gauge(INGEST_STAGE_EVENT_QUEUE_SIZE)
_STAGE_EVENT_DROPPED_TOTAL = _counter(INGEST_STAGE_EVENT_DROPPED_TOTAL)
_STAGE_EVENT_WRITE_TOTAL = _counter(INGEST_STAGE_EVENT_WRITE_TOTAL)
_STAGE_EVENT_WRITE_SECONDS = _histogram(INGEST_STAGE_EVENT_WRITE_SECONDS)
_STAGE_HISTORY_PENDING = _gauge(INGEST_STAGE_HISTORY_PENDING)
_STAGE_HISTORY_INCOMPLETE = _gauge(INGEST_STAGE_HISTORY_INCOMPLETE)


def initialize_ingest_counters() -> None:
    """Start the ingest counters at 0 in the process that will record them.

    Called when the TaskStateManager starts, and when a queue worker or an API
    process on the queue backend does. Without it each status series first
    appears at 1, which ``increase()`` does not count: the first failure after
    every restart was missing from the failure ratio
    ``OpenRagIngestFailureRate`` reads.
    """
    try:
        for status in INGEST_STATUS_VALUES:
            _DOCUMENTS_TOTAL.start_at_zero({"status": status})
        _CLOCK_SKEW_TOTAL.start_at_zero()
    except Exception as exc:  # noqa: BLE001 - metrics must never stop the actor starting
        report_once(INGEST_DOCUMENTS_TOTAL.name, exc)


def initialize_stage_writer_counters() -> None:
    """Expose zero-valued stage-writer counters in each process that writes stage history."""
    try:
        for reason in INGEST_STAGE_EVENT_DROP_REASONS:
            _STAGE_EVENT_DROPPED_TOTAL.start_at_zero({"reason": reason})
        for result in INGEST_STAGE_EVENT_WRITE_RESULTS:
            _STAGE_EVENT_WRITE_TOTAL.start_at_zero({"result": result})
    except Exception as exc:  # noqa: BLE001 - metrics must never stop an actor starting
        report_once(INGEST_STAGE_EVENT_DROPPED_TOTAL.name, exc)


def set_stage_event_queue_size(size: int) -> None:
    try:
        _STAGE_EVENT_QUEUE_SIZE.set(max(0, int(size)))
    except Exception as exc:  # noqa: BLE001 - metrics must never fail indexing
        report_once(INGEST_STAGE_EVENT_QUEUE_SIZE.name, exc)


def record_stage_event_drop(reason: str, count: int = 1) -> None:
    selected = reason if reason in INGEST_STAGE_EVENT_DROP_REASONS else "shutdown"
    try:
        increment = int(count)
        if increment <= 0:
            return
        _STAGE_EVENT_DROPPED_TOTAL.inc(increment, tags={"reason": selected})
    except Exception as exc:  # noqa: BLE001 - metrics must never fail indexing
        report_once(INGEST_STAGE_EVENT_DROPPED_TOTAL.name, exc)


def record_stage_event_write(result: str, seconds: float) -> None:
    selected = result if result in INGEST_STAGE_EVENT_WRITE_RESULTS else "failure"
    try:
        _STAGE_EVENT_WRITE_TOTAL.inc(1, tags={"result": selected})
        if math.isfinite(seconds) and seconds >= 0:
            _STAGE_EVENT_WRITE_SECONDS.observe(float(seconds))
    except Exception as exc:  # noqa: BLE001 - metrics must never fail indexing
        report_once(INGEST_STAGE_EVENT_WRITE_TOTAL.name, exc)


def set_stage_history_counts(*, pending: int, incomplete: int) -> None:
    try:
        _STAGE_HISTORY_PENDING.set(max(0, int(pending)))
        _STAGE_HISTORY_INCOMPLETE.set(max(0, int(incomplete)))
    except Exception as exc:  # noqa: BLE001 - metrics must never fail indexing
        report_once(INGEST_STAGE_HISTORY_PENDING.name, exc)


def record_stage_live_snapshot_failure() -> None:
    try:
        _STAGE_EVENT_DROPPED_TOTAL.inc(1, tags={"reason": "live_snapshot_failed"})
    except Exception as exc:  # noqa: BLE001 - metrics must never fail indexing
        report_once(INGEST_STAGE_EVENT_DROPPED_TOTAL.name, exc)


def record_document_terminal(status: str) -> None:
    """Count one document reaching a terminal indexing state.

    ``status`` is lowercased so the label matches ``INGEST_STATUS_VALUES``
    whichever casing the caller's state machine uses.

    Callers must invoke this only on an actual *transition* into a terminal
    state. The TaskStateManager's setters are re-entrant — a retried actor call
    can set ``FAILED`` on an already-failed task — and counting the write rather
    than the transition would inflate the failure rate that S3-4 alerts on.
    """
    try:
        _DOCUMENTS_TOTAL.inc(1, tags={"status": str(status).lower()})
    except Exception as exc:  # noqa: BLE001 - metrics must never break indexing
        report_once(INGEST_DOCUMENTS_TOTAL.name, exc)


def observe_stage_duration(stage: str, seconds: float) -> None:
    """Record how long one pipeline stage took.

    ``pipeline_builder`` measures in milliseconds internally; this takes
    seconds, which is the Prometheus base unit the metric is named for.
    """
    try:
        _STAGE_DURATION.observe(float(seconds), tags={"stage": stage})
    except Exception as exc:  # noqa: BLE001
        report_once(INGEST_STAGE_DURATION_SECONDS.name, exc)


def observe_queue_wait_from(created_at: str | None, *, now: datetime | None = None) -> None:
    """Record admission-to-processing latency, given the ISO ``created_at``.

    The two timestamps are taken in different processes — ``created_at`` by the
    dispatcher in the API process, ``now`` by whichever actor observes the
    transition — which under Kubernetes means different nodes and therefore
    unsynchronised clocks.

    A negative interval is physically impossible, so it can only mean skew. It
    is clamped to zero and counted separately rather than dropped: dropping it
    would quietly bias the histogram, and folding it into the zero bucket
    without a counter would make a skewed fleet look like an idle queue. The
    named counter turns "our clocks disagree" into something a dashboard can
    say out loud.

    A missing or unparseable ``created_at`` records nothing at all — an absent
    observation is honest, a zero would be a lie that drags the p50 down.
    """
    if not isinstance(created_at, str):
        return
    try:
        created = datetime.fromisoformat(created_at)
    except ValueError:
        return
    if created.tzinfo is None:
        created = created.replace(tzinfo=UTC)

    reference = now or datetime.now(UTC)
    if reference.tzinfo is None:
        reference = reference.replace(tzinfo=UTC)

    waited = (reference - created).total_seconds()
    try:
        if waited < 0:
            _CLOCK_SKEW_TOTAL.inc(1)
            waited = 0.0
        _QUEUE_WAIT.observe(waited)
    except Exception as exc:  # noqa: BLE001
        report_once(INGEST_QUEUE_WAIT_SECONDS.name, exc)


def record_parse_completion(pool: str, *, at: float | None = None) -> bool:
    """Stamp the time a parse finished, per parser backend.

    Exports a *timestamp*, not an age. An age gauge has to be rewritten
    continuously to stay truthful and reads as zero whenever nothing updates
    it — which is exactly the wedged-pool condition the watchdog exists to
    detect (a pool whose workers are busy but completing nothing stops updating
    the metric, so a "seconds since" value would freeze rather than climb).

    Exporting the completion time instead lets the alert compute the age at
    evaluation, which climbs on its own while the pool is stuck::

        time() - max without(WorkerId, SessionName, NodeAddress, Component, Version) (
            openrag_ingest_last_parse_completion_timestamp_seconds
        ) > 300

    Returns whether the stamp was written; a failure is reported, never raised.
    """
    try:
        _LAST_PARSE_TIMESTAMP.set(float(at if at is not None else time.time()), tags={"pool": pool})
    except Exception as exc:  # noqa: BLE001
        report_once(INGEST_LAST_PARSE_TIMESTAMP.name, exc)
        return False
    return True


_WATCHDOG_SEEDED: set[str] = set()


def seed_parse_watchdog(pool: str) -> None:
    """Stamp a pool's first use in this process, once.

    ``record_parse_completion`` stamps successes only, so a pool that fails from
    its very first parse never produces the series, and an alert computing
    ``time() - max(<stamp>)`` has nothing to evaluate: the stall that starts at
    boot is the one it cannot see. Seeding at first use gives the stamp a start,
    and a pool that then completes nothing ages from there like any other.

    Marked seeded only once the stamp is written: a failed write would
    otherwise use up the one seed, and a pool that also never completes would
    be left without a series again.
    """
    if pool in _WATCHDOG_SEEDED:
        return
    if record_parse_completion(pool):
        _WATCHDOG_SEEDED.add(pool)


__all__ = [
    "observe_queue_wait_from",
    "observe_stage_duration",
    "initialize_stage_writer_counters",
    "record_document_terminal",
    "record_parse_completion",
    "record_stage_event_drop",
    "record_stage_event_write",
    "record_stage_live_snapshot_failure",
    "seed_parse_watchdog",
    "set_stage_event_queue_size",
    "set_stage_history_counts",
]
