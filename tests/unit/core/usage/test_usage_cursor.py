"""The cursor of the usage API: opaque to the caller, and never trusted when it comes back."""

from __future__ import annotations

import base64
import json

import pytest
from core.usage import UsagePosition, decode_cursor, encode_cursor
from core.utils.exceptions import InvalidUsageCursorError

POSITION = UsagePosition(bucket_start=1_796_631_000, row_id="or-5c3d9a71e0b84f26a1c2d3e4")


def test_a_cursor_leads_back_to_the_position_it_was_made_from():
    assert decode_cursor(encode_cursor(POSITION)) == POSITION


def test_the_position_that_starts_a_minute_has_no_row_id():
    position = UsagePosition(bucket_start=1_796_631_060, row_id="")

    assert decode_cursor(encode_cursor(position)) == position


def test_a_cursor_fits_in_a_query_string_whatever_the_row_id():
    cursor = encode_cursor(UsagePosition(bucket_start=1_796_631_000, row_id="or-" + "a" * 197))

    assert len(cursor) <= 512
    assert all(char.isalnum() or char in "._-" for char in cursor)


def test_the_last_second_of_year_9999_is_the_furthest_position_that_a_cursor_may_name():
    furthest = UsagePosition(bucket_start=253_402_300_799, row_id="")

    assert decode_cursor(encode_cursor(furthest)) == furthest


def _forged(payload: object, *, version: str = "u1") -> str:
    raw = json.dumps(payload).encode()
    return f"{version}." + base64.urlsafe_b64encode(raw).decode().rstrip("=")


@pytest.mark.parametrize(
    "cursor",
    [
        "",
        "garbage",
        "u1.",
        "u1.!!!not-base64!!!",
        "u1." + base64.urlsafe_b64encode(b"not json").decode(),
        _forged([1_796_631_000]),
        _forged([1_796_631_000, "or-x", "extra"]),
        _forged({"bucket_start": 1_796_631_000, "row_id": "or-x"}),
        _forged(["1796631000", "or-x"]),
        _forged([1_796_631_000.5, "or-x"]),
        _forged([True, "or-x"]),
        _forged([-60, "or-x"]),
        # Past the last instant that the database and the API can both name: such a
        # position would decode, then fail in the query as a server error.
        _forged([253_402_300_800, "or-x"]),
        _forged([2**63, "or-x"]),
        _forged([10**30, "or-x"]),
        _forged([1_796_631_000, 12]),
        _forged([1_796_631_000, "has space"]),
        _forged([1_796_631_000, "x" * 201]),
        _forged([1_796_631_000, "or-x"], version="u2"),
    ],
)
def test_a_cursor_this_api_did_not_give_is_refused(cursor):
    with pytest.raises(InvalidUsageCursorError) as refused:
        decode_cursor(cursor)

    assert refused.value.status_code == 400
    assert refused.value.code == "INVALID_CURSOR"
