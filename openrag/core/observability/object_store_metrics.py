"""Metrics of the store that holds uploaded files, recorded on both sides of Ray.

The API process writes uploads and serves ``/static``; the indexing workers
read their uploads, write the markdown copies and delete originals. Each
process records where it can be scraped, through the one backend it can be
scraped on (``_dual_backend``): Ray's metrics inside an actor, ``/metrics``
otherwise.

The calls are recorded by ``services/storage/instrumented_object_store.py``,
which wraps whichever store is configured, so ``fs`` and ``s3`` report the same
series. The temporary disk is the S3 store's own: the filesystem store reads
its files in place.
"""

from __future__ import annotations

from functools import lru_cache
from typing import NamedTuple

from core.observability._dual_backend import Instrument, PrometheusInstrument, RayInstrument, use_ray_backend
from core.observability._reporting import report_once
from core.observability.metric_specs import (
    OBJECT_STORE_BYTES_TOTAL,
    OBJECT_STORE_DIRECTION_VALUES,
    OBJECT_STORE_METHOD_VALUES,
    OBJECT_STORE_OUTCOME_VALUES,
    OBJECT_STORE_REQUEST_DURATION_SECONDS,
    OBJECT_STORE_REQUESTS_TOTAL,
    OBJECT_STORE_TEMP_BYTES,
    MetricSpec,
)


class _Instruments(NamedTuple):
    requests: Instrument
    duration: Instrument
    bytes: Instrument
    temp_bytes: Instrument


@lru_cache(maxsize=1)
def _instruments() -> _Instruments:
    if use_ray_backend():
        from ray.util import metrics as ray_metrics

        def counter(spec: MetricSpec) -> Instrument:
            return RayInstrument(ray_metrics.Counter(spec.name, description=spec.description, tag_keys=spec.labels))

        def histogram(spec: MetricSpec) -> Instrument:
            return RayInstrument(
                ray_metrics.Histogram(
                    spec.name, description=spec.description, boundaries=list(spec.buckets), tag_keys=spec.labels
                )
            )

        def gauge(spec: MetricSpec) -> Instrument:
            return RayInstrument(ray_metrics.Gauge(spec.name, description=spec.description, tag_keys=spec.labels))
    else:
        import prometheus_client

        def counter(spec: MetricSpec) -> Instrument:
            return PrometheusInstrument(prometheus_client.Counter(spec.name, spec.description, list(spec.labels)))

        def histogram(spec: MetricSpec) -> Instrument:
            return PrometheusInstrument(
                prometheus_client.Histogram(spec.name, spec.description, list(spec.labels), buckets=spec.buckets)
            )

        def gauge(spec: MetricSpec) -> Instrument:
            return PrometheusInstrument(prometheus_client.Gauge(spec.name, spec.description, list(spec.labels)))

    return _Instruments(
        requests=counter(OBJECT_STORE_REQUESTS_TOTAL),
        duration=histogram(OBJECT_STORE_REQUEST_DURATION_SECONDS),
        bytes=counter(OBJECT_STORE_BYTES_TOTAL),
        temp_bytes=gauge(OBJECT_STORE_TEMP_BYTES),
    )


def start_object_store_series(store: str) -> None:
    """Create ``store``'s request and byte series at 0, so a first error is a visible 0 → 1."""
    try:
        instruments = _instruments()
        for method in OBJECT_STORE_METHOD_VALUES:
            for outcome in OBJECT_STORE_OUTCOME_VALUES:
                instruments.requests.start_at_zero({"store": store, "method": method, "outcome": outcome})
        for direction in OBJECT_STORE_DIRECTION_VALUES:
            instruments.bytes.start_at_zero({"store": store, "direction": direction})
    except Exception as exc:  # noqa: BLE001 - metrics must never stop a store from being built
        report_once(OBJECT_STORE_REQUESTS_TOTAL.name, exc)


def record_object_store_call(*, store: str, method: str, outcome: str, duration_seconds: float) -> None:
    """Record one call of the port: its outcome and how long the store took."""
    try:
        instruments = _instruments()
        instruments.requests.inc(1, {"store": store, "method": method, "outcome": outcome})
        instruments.duration.observe(float(duration_seconds), {"store": store, "method": method, "outcome": outcome})
    except Exception as exc:  # noqa: BLE001 - metrics must never fail a read or a write
        report_once(OBJECT_STORE_REQUESTS_TOTAL.name, exc)


def record_object_store_bytes(*, store: str, direction: str, count: int) -> None:
    """Add ``count`` bytes written to (``in``) or read from (``out``) the store."""
    if count <= 0:
        return
    try:
        _instruments().bytes.inc(int(count), {"store": store, "direction": direction})
    except Exception as exc:  # noqa: BLE001
        report_once(OBJECT_STORE_BYTES_TOTAL.name, exc)


def set_object_store_temp_bytes(*, store: str, count: int) -> None:
    """Publish the bytes this process holds in its temporary directory for ``store``."""
    try:
        _instruments().temp_bytes.set(max(int(count), 0), {"store": store})
    except Exception as exc:  # noqa: BLE001
        report_once(OBJECT_STORE_TEMP_BYTES.name, exc)


__all__ = [
    "record_object_store_bytes",
    "record_object_store_call",
    "set_object_store_temp_bytes",
    "start_object_store_series",
]
