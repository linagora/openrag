"""The orphan sweep's metrics: a finished round's counts, only where the sweep runs."""

from __future__ import annotations

import pytest
from core.observability import monitoring

_TOTALS = {
    "partitions": 3,
    "failed_partitions": 1,
    "orphan_chunks": 5,
    "replaced_chunks": 4,
    "provisional_chunks": 0,
    "newer_chunks": 2,
    "unverified_files": 6,
    "deleted_chunks": 0,
}


@pytest.fixture(autouse=True)
def _reset_gauges():
    monitoring.clear_orphan_sweep_stats()
    yield
    monitoring.clear_orphan_sweep_stats()


def _exported() -> list[str]:
    return [line for line in monitoring.get_metrics().decode().splitlines() if line.startswith("openrag_orphan_sweep_")]


def _gauges() -> list[str]:
    return [line for line in _exported() if not line.startswith("openrag_orphan_sweep_deleted_chunks")]


def test_a_process_that_runs_no_sweep_exports_no_gauge() -> None:
    """A zero would read as "nothing left over", and a zero timestamp as a stuck sweep."""
    assert _gauges() == []


def test_a_round_publishes_its_counts_under_its_mode(monkeypatch) -> None:
    monkeypatch.setattr(monitoring.time, "time", lambda: 1000.0)

    monitoring.set_orphan_sweep_stats(_TOTALS, delete=False, duration_seconds=12.5)

    assert sorted(_gauges()) == [
        'openrag_orphan_sweep_chunks{classification="newer",mode="report"} 2.0',
        'openrag_orphan_sweep_chunks{classification="orphan",mode="report"} 5.0',
        'openrag_orphan_sweep_chunks{classification="provisional",mode="report"} 0.0',
        'openrag_orphan_sweep_chunks{classification="replaced",mode="report"} 4.0',
        'openrag_orphan_sweep_duration_seconds{mode="report"} 12.5',
        'openrag_orphan_sweep_failed_partitions{mode="report"} 1.0',
        'openrag_orphan_sweep_last_round_timestamp_seconds{mode="report"} 1000.0',
        'openrag_orphan_sweep_unverified_files{mode="report"} 6.0',
    ]

    monitoring.clear_orphan_sweep_stats()
    assert _gauges() == []


def test_removed_chunks_are_counted() -> None:
    def total() -> float:
        (line,) = [x for x in _exported() if x.startswith("openrag_orphan_sweep_deleted_chunks_total")]
        return float(line.split()[-1])

    before = total()
    monitoring.record_orphan_sweep_deleted_chunks(7)
    assert total() == before + 7
