"""The settings of the usage ledger: on by default, kept 30 days, both set from the environment."""

from __future__ import annotations

from pathlib import Path

import pytest
from core.config import load_config

MINIMAL = "retriever:\n  type: single\nreranker:\n  provider: infinity\nwebsearch:\n  provider: staan\n"


@pytest.fixture
def conf_dir(tmp_path, monkeypatch):
    (tmp_path / "config.yaml").write_text(MINIMAL)
    # Empty rather than unset: the loader ignores it, and load_dotenv() won't
    # replace it with a value from a developer's own .env.
    monkeypatch.setenv("USAGE_TRACKING_ENABLED", "")
    monkeypatch.setenv("USAGE_RETENTION_DAYS", "")
    return tmp_path


def test_usage_is_recorded_and_kept_thirty_days_by_default(conf_dir):
    usage = load_config(config_path=conf_dir).usage

    assert usage.enabled is True
    assert usage.retention_days == 30


def test_both_settings_come_from_the_environment(conf_dir, monkeypatch):
    monkeypatch.setenv("USAGE_TRACKING_ENABLED", "false")
    monkeypatch.setenv("USAGE_RETENTION_DAYS", "45")

    usage = load_config(config_path=conf_dir).usage

    assert usage.enabled is False
    assert usage.retention_days == 45


@pytest.mark.parametrize("days", ["0", "-3", "13"])
def test_a_retention_shorter_than_the_two_weeks_a_consumer_needs_to_catch_up_is_refused(conf_dir, monkeypatch, days):
    monkeypatch.setenv("USAGE_RETENTION_DAYS", days)

    with pytest.raises(ValueError):
        load_config(config_path=conf_dir)


def test_two_weeks_is_the_shortest_retention_accepted(conf_dir, monkeypatch):
    monkeypatch.setenv("USAGE_RETENTION_DAYS", "14")

    assert load_config(config_path=conf_dir).usage.retention_days == 14


def test_the_shipped_config_records_usage(monkeypatch):
    monkeypatch.setenv("USAGE_TRACKING_ENABLED", "")
    monkeypatch.setenv("USAGE_RETENTION_DAYS", "")
    shipped_conf_dir = Path(__file__).parents[4] / "conf"

    usage = load_config(config_path=shipped_conf_dir).usage

    assert (usage.enabled, usage.retention_days) == (True, 30)
