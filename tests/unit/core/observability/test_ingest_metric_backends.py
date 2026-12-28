"""The ingestion metrics through both backends (#1601).

Under Ray they record through ``ray.util.metrics`` in the actors; without Ray
(the queue worker) through ``prometheus_client``. Dashboards and alert rules
read one name and one label set, so both backends must be built from the same
spec: same name, same labels, same buckets.
"""

from __future__ import annotations

import threading
import time
from typing import Any

import core.observability.ray_metrics as ray_metrics
import pytest
from core.observability.metric_specs import MetricSpec
from prometheus_client import CollectorRegistry

_METRICS = {name: value for name, value in vars(ray_metrics).items() if isinstance(value, ray_metrics._Metric)}


def test_a_metric_picks_its_backend_at_its_first_write(monkeypatch: pytest.MonkeyPatch) -> None:
    """Not at import: only the process a write runs in knows which backend it is scraped through."""
    built: list[str] = []

    class _Instrument:
        def observe(self, value: float, tags: dict[str, str]) -> None:
            pass

    monkeypatch.setattr(ray_metrics, "_build", lambda spec, kind, **_: built.append(kind) or _Instrument())

    metric = ray_metrics._Metric(ray_metrics.INGEST_QUEUE_WAIT_SECONDS, "histogram")
    assert built == []

    metric.observe(1.0)
    metric.observe(2.0)
    assert built == ["histogram"]


class _RayStandIn:
    """Records what a ``ray.util.metrics`` constructor was given."""

    built: list[dict[str, Any]] = []

    def __init__(self, name: str, description: str = "", tag_keys: tuple[str, ...] = (), boundaries=None) -> None:
        _RayStandIn.built.append({"name": name, "tag_keys": tuple(tag_keys), "boundaries": boundaries})


def _ray_side(monkeypatch: pytest.MonkeyPatch, spec: MetricSpec, kind: str) -> dict[str, Any]:
    from ray.util import metrics

    _RayStandIn.built = []
    for cls in ("Counter", "Histogram", "Gauge"):
        monkeypatch.setattr(metrics, cls, _RayStandIn)
    monkeypatch.setattr(ray_metrics, "use_ray_backend", lambda: True)
    instrument = ray_metrics._build(spec, kind)
    assert isinstance(instrument, ray_metrics.RayInstrument)
    (built,) = _RayStandIn.built
    return built


def _prometheus_side(monkeypatch: pytest.MonkeyPatch, spec: MetricSpec, kind: str) -> list[Any]:
    monkeypatch.setattr(ray_metrics, "use_ray_backend", lambda: False)
    registry = CollectorRegistry()
    instrument = ray_metrics._build(spec, kind, registry=registry)
    assert isinstance(instrument, ray_metrics.PrometheusInstrument)
    tags = dict.fromkeys(spec.labels, "x")
    if kind == "histogram":
        instrument.observe(1.0, tags)
    elif kind == "gauge":
        instrument.set(1.0, tags)
    else:
        instrument.inc(1, tags)
    return [sample for family in registry.collect() for sample in family.samples]


@pytest.mark.parametrize("name", sorted(_METRICS))
def test_both_backends_render_the_same_spec(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    metric = _METRICS[name]
    spec, kind = metric._spec, metric._kind

    ray = _ray_side(monkeypatch, spec, kind)
    samples = _prometheus_side(monkeypatch, spec, kind)

    assert (ray["name"], ray["tag_keys"]) == (spec.name, spec.labels)
    if kind == "histogram":
        assert ray["boundaries"] == list(spec.buckets)
        buckets = [sample for sample in samples if sample.name == f"{spec.name}_bucket"]
        assert [float(sample.labels["le"]) for sample in buckets] == [*spec.buckets, float("inf")]
        series = [sample for sample in samples if sample.name == f"{spec.name}_count"]
    else:
        series = [sample for sample in samples if sample.name == spec.name]
    assert len(series) == 1, [sample.name for sample in samples]
    assert set(series[0].labels) == set(spec.labels)


def test_a_metric_is_built_once_when_writes_race(monkeypatch: pytest.MonkeyPatch) -> None:
    """A ``prometheus_client`` metric registered twice raises: the first writes must not both build it."""
    built: list[str] = []
    gate = threading.Barrier(8)

    class _Instrument:
        def inc(self, value: float, tags: dict[str, str]) -> None:
            pass

    def build(spec: MetricSpec, kind: str, **_: Any) -> _Instrument:
        built.append(spec.name)
        time.sleep(0.05)  # long enough for every other first write to arrive
        return _Instrument()

    monkeypatch.setattr(ray_metrics, "_build", build)
    metric = ray_metrics._Metric(ray_metrics.INGEST_DOCUMENTS_TOTAL, "counter")

    def write() -> None:
        gate.wait()
        metric.inc(1, {"status": "completed"})

    threads = [threading.Thread(target=write) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert built == ["openrag_ingest_documents_total"]


def test_outside_ray_a_terminal_reaches_the_default_registry() -> None:
    """The queue worker's case: no actor, so the write lands where its ``/metrics`` reads."""
    from prometheus_client import REGISTRY

    assert ray_metrics.use_ray_backend() is False
    labels = {"status": "completed"}
    before = REGISTRY.get_sample_value("openrag_ingest_documents_total", labels) or 0.0

    ray_metrics.record_document_terminal("COMPLETED")

    assert REGISTRY.get_sample_value("openrag_ingest_documents_total", labels) == before + 1
