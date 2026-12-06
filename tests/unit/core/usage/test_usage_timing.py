"""The margins that keep a served row from ever changing (see ``core.usage.timing``)."""

from __future__ import annotations

from core.usage import timing


def test_a_minute_is_served_later_than_a_flush_can_still_write_into_it():
    # Otherwise a flush whose statement is still committing could land in a minute
    # the API has just started serving.
    margin = timing.CLOSE_GRACE_SECONDS - timing.WRITE_GRACE_SECONDS

    assert margin > timing.FLUSH_TIMEOUT_SECONDS


def test_a_flush_on_time_always_writes_into_the_minute_it_earned():
    # What a process added up in a minute is written at the latest one interval
    # (plus the time its statement takes) after the minute ended.
    assert timing.WRITE_GRACE_SECONDS > timing.FLUSH_INTERVAL_SECONDS + timing.FLUSH_TIMEOUT_SECONDS


def test_a_row_is_served_within_the_two_minutes_the_quota_service_allows():
    assert timing.BUCKET_SECONDS + timing.CLOSE_GRACE_SECONDS < 120
