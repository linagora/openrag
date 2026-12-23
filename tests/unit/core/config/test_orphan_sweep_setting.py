"""``ORPHAN_SWEEP``: off by default, and removal only where the sweep sees every fence."""

from __future__ import annotations

import pytest
from core.config.indexation import LoaderConfig
from core.config.loader import load_config
from pydantic import ValidationError


def test_the_sweep_is_off_by_default():
    assert load_config().loader.orphan_sweep == "disabled"
    assert LoaderConfig().orphan_sweep == "disabled"


def test_removal_needs_postgres_fences():
    with pytest.raises(ValidationError, match="FILE_FENCES=postgres"):
        LoaderConfig(orphan_sweep="delete")

    assert LoaderConfig(orphan_sweep="delete", file_fences="postgres").orphan_sweep == "delete"
    assert LoaderConfig(orphan_sweep="report").orphan_sweep == "report"


@pytest.mark.parametrize("seconds", [0, 59, float("inf"), float("nan")])
def test_an_interval_that_would_scan_all_the_time_or_never_is_refused(seconds):
    with pytest.raises(ValidationError):
        LoaderConfig(orphan_sweep_interval_seconds=seconds)


def test_the_env_vars_set_it(monkeypatch):
    monkeypatch.setenv("FILE_FENCES", "postgres")
    monkeypatch.setenv("ORPHAN_SWEEP", "delete")
    monkeypatch.setenv("ORPHAN_SWEEP_INTERVAL_SECONDS", "3600")
    loader = load_config().loader

    assert (loader.orphan_sweep, loader.orphan_sweep_interval_seconds) == ("delete", 3600.0)
