"""The object store recorders, on the ``/metrics`` backend a unit test process uses."""

from __future__ import annotations

import pytest
from core.observability import object_store_metrics
from core.observability.metric_specs import OBJECT_STORE_METHOD_VALUES, OBJECT_STORE_OUTCOME_VALUES
from core.observability.object_store_metrics import (
    record_object_store_bytes,
    record_object_store_call,
    set_object_store_temp_bytes,
    start_object_store_series,
)
from prometheus_client import REGISTRY


def sample(name: str, **labels: str) -> float | None:
    return REGISTRY.get_sample_value(name, labels)


def test_a_call_counts_its_outcome_and_its_latency():
    before = sample("openrag_object_store_requests_total", store="t1", method="stat", outcome="not_found") or 0
    durations = (
        sample("openrag_object_store_request_duration_seconds_count", store="t1", method="stat", outcome="not_found")
        or 0
    )

    record_object_store_call(store="t1", method="stat", outcome="not_found", duration_seconds=0.02)

    assert sample("openrag_object_store_requests_total", store="t1", method="stat", outcome="not_found") == before + 1
    # By outcome too: a timeout's latency is not averaged with the successes'.
    assert (
        sample("openrag_object_store_request_duration_seconds_count", store="t1", method="stat", outcome="not_found")
        == durations + 1
    )
    assert not sample(
        "openrag_object_store_request_duration_seconds_count", store="t1", method="stat", outcome="success"
    )


def test_bytes_add_up_and_nothing_is_counted_for_none():
    record_object_store_bytes(store="t2", direction="in", count=10)
    record_object_store_bytes(store="t2", direction="in", count=0)
    record_object_store_bytes(store="t2", direction="in", count=5)

    assert sample("openrag_object_store_bytes_total", store="t2", direction="in") == 15


def test_the_temporary_disk_gauge_never_goes_below_zero():
    set_object_store_temp_bytes(store="t3", count=2048)
    assert sample("openrag_object_store_temp_bytes", store="t3") == 2048
    set_object_store_temp_bytes(store="t3", count=-1)
    assert sample("openrag_object_store_temp_bytes", store="t3") == 0


def test_a_store_s_series_start_at_zero():
    start_object_store_series("t4")

    for method in OBJECT_STORE_METHOD_VALUES:
        for outcome in OBJECT_STORE_OUTCOME_VALUES:
            assert sample("openrag_object_store_requests_total", store="t4", method=method, outcome=outcome) == 0
    assert sample("openrag_object_store_bytes_total", store="t4", direction="out") == 0


@pytest.mark.parametrize(
    "record",
    [
        lambda: record_object_store_call(store="x", method="stat", outcome="success", duration_seconds=1),
        lambda: record_object_store_bytes(store="x", direction="in", count=1),
        lambda: set_object_store_temp_bytes(store="x", count=1),
        lambda: start_object_store_series("x"),
    ],
)
def test_a_broken_metric_never_fails_the_call(monkeypatch, record):
    def broken():
        raise RuntimeError("registry gone")

    monkeypatch.setattr(object_store_metrics, "_instruments", broken)

    record()
