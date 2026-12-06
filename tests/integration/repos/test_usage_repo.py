"""The usage ledger against a real Postgres: sums that add up, and rows that never change once served.

Every clock here is the database's: the rows' minutes and the two grace periods
(``core.usage.timing``) are read from ``clock_timestamp()`` by the statements
themselves. Tests that need the margins to be wide build a repository with
longer ones instead of waiting for real time to pass.
"""

from __future__ import annotations

import asyncio
import re

import pytest
import pytest_asyncio
from core.usage import UsageDelta, UsageKey, UsagePosition, UsageTotals
from services.persistence.usage_repo import PgUsageRepository

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="session")]

ROW_ID = re.compile(r"or-[0-9a-f]{24}")


@pytest_asyncio.fixture(loop_scope="session")
async def repo(postgres_store) -> PgUsageRepository:
    return postgres_store.usage_repo


@pytest.fixture
def pool(postgres_store):
    return postgres_store.pool


def _delta(
    *,
    user_id: int = 1,
    bucket: int,
    operation: str = "question",
    end_user: str = "instance:alice.twake.app",
    partition: str = "alice.twake.app",
    model: str = "model-a",
    unit: str = "",
    input_tokens: int = 0,
    output_tokens: int = 0,
    cached_input_tokens: int = 0,
    reasoning_tokens: int = 0,
    units: float = 0.0,
) -> UsageDelta:
    key = UsageKey(
        user_id=user_id,
        bucket_start=bucket,
        operation=operation,
        end_user=end_user,
        partition=partition,
        model=model,
        unit=unit,
    )
    totals = UsageTotals(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cached_input_tokens=cached_input_tokens,
        reasoning_tokens=reasoning_tokens,
        units=units,
    )
    return UsageDelta(key, totals)


async def _db_minute(pool, *, minutes_ago: int = 0, seconds_ago: float = 0.0) -> int:
    """Epoch seconds of a minute start on the database's clock."""
    return await pool.fetchval(
        "SELECT extract(epoch FROM date_trunc('minute', clock_timestamp() - make_interval(mins => $1, secs => $2)))::bigint",
        minutes_ago,
        seconds_ago,
    )


async def _ledger(pool) -> list[dict]:
    rows = await pool.fetch(
        "SELECT *, extract(epoch FROM bucket_start)::bigint AS bucket FROM usage_ledger ORDER BY bucket_start, row_id"
    )
    return [dict(row) for row in rows]


async def _seed(pool, *, bucket: int, row_id: str, user_id: int = 1, **columns) -> None:
    """A row written as it would be, without going through the clock rules."""
    values = {
        "operation": "question",
        "end_user": "instance:alice.twake.app",
        "partition": "alice.twake.app",
        "model": "model-a",
        "unit": "",
        "input_tokens": 1,
        "output_tokens": 1,
        "units": 0.0,
        **columns,
    }
    await pool.execute(
        """
        INSERT INTO usage_ledger (user_id, bucket_start, operation, end_user, partition, model, unit, row_id,
                                  input_tokens, output_tokens, units)
        VALUES ($1, to_timestamp($2), $3, $4, $5, $6, $7, $8, $9, $10, $11)
        """,
        user_id,
        bucket,
        values["operation"],
        values["end_user"],
        values["partition"],
        values["model"],
        values["unit"],
        row_id,
        values["input_tokens"],
        values["output_tokens"],
        values["units"],
    )


# ── Adding ───────────────────────────────────────────────────────────


async def test_a_sum_is_added_to_the_one_already_there(repo, pool):
    minute = await _db_minute(pool)

    await repo.add([_delta(bucket=minute, input_tokens=10, output_tokens=2, cached_input_tokens=4)])
    await repo.add([_delta(bucket=minute, input_tokens=5, output_tokens=1, reasoning_tokens=3)])

    (row,) = await _ledger(pool)
    assert (row["input_tokens"], row["output_tokens"]) == (15, 3)
    assert (row["cached_input_tokens"], row["reasoning_tokens"]) == (4, 3)


async def test_adds_from_many_processes_at_once_lose_nothing(postgres_store, pool):
    # A generous statement timeout: what is tested is that nothing is lost, not how
    # fast forty writers to one row get through on a busy machine.
    repo = PgUsageRepository(lambda: postgres_store.pool, flush_timeout_seconds=30, close_grace_seconds=60)
    minute = await _db_minute(pool)

    await asyncio.gather(*(repo.add([_delta(bucket=minute, input_tokens=1, output_tokens=2)]) for _ in range(40)))

    (row,) = await _ledger(pool)
    assert (row["input_tokens"], row["output_tokens"]) == (40, 80)


async def test_every_kind_of_quantity_has_its_own_row(repo, pool):
    minute = await _db_minute(pool)

    await repo.add(
        [
            _delta(bucket=minute, input_tokens=7, output_tokens=1),
            _delta(bucket=minute, model="marker", unit="page", units=12),
            _delta(bucket=minute, model="whisper-1", unit="second", units=2.5),
            _delta(bucket=minute, operation="indexing", end_user="partition:alice.twake.app", input_tokens=3),
        ]
    )

    rows = await _ledger(pool)
    assert sorted((r["operation"], r["model"], r["unit"]) for r in rows) == [
        ("indexing", "model-a", ""),
        ("question", "marker", "page"),
        ("question", "model-a", ""),
        ("question", "whisper-1", "second"),
    ]


async def test_no_delta_writes_nothing(repo, pool):
    await repo.add([])

    assert await _ledger(pool) == []


async def test_a_quantity_flushed_late_is_added_to_a_minute_that_is_still_open(postgres_store, pool):
    repo = PgUsageRepository(lambda: postgres_store.pool, write_grace_seconds=600, close_grace_seconds=900)
    fresh = await _db_minute(pool, minutes_ago=5)
    stale = await _db_minute(pool, minutes_ago=20)
    earliest_before = await _db_minute(pool, seconds_ago=600)

    await repo.add([_delta(bucket=fresh, input_tokens=1), _delta(bucket=stale, input_tokens=2)])

    earliest_after = await _db_minute(pool, seconds_ago=600)
    rows = await _ledger(pool)
    assert [r["bucket"] for r in rows if r["input_tokens"] == 1] == [fresh]
    (late,) = [r["bucket"] for r in rows if r["input_tokens"] == 2]
    assert earliest_before <= late <= earliest_after
    assert late != stale


async def test_quantities_flushed_late_for_different_minutes_become_one_row(repo, pool):
    first = await _db_minute(pool, minutes_ago=30)
    second = await _db_minute(pool, minutes_ago=20)

    await repo.add([_delta(bucket=first, input_tokens=1, output_tokens=10), _delta(bucket=second, input_tokens=2)])

    (row,) = await _ledger(pool)
    assert (row["input_tokens"], row["output_tokens"]) == (3, 10)


async def test_a_quantity_from_a_clock_that_runs_ahead_is_added_to_the_minute_that_is_open(repo, pool):
    # A process whose clock is ten minutes fast: its minute does not exist yet on
    # the database's clock, and booked there it would be served ten minutes late.
    ahead = await _db_minute(pool, minutes_ago=-10)
    before = await _db_minute(pool)

    await repo.add([_delta(bucket=ahead, input_tokens=1)])

    after = await _db_minute(pool)
    (row,) = await _ledger(pool)
    assert before <= row["bucket"] <= after


async def test_a_served_row_never_changes_when_the_same_key_is_added_late(repo, pool):
    closed = await _db_minute(pool, minutes_ago=5)
    await _seed(pool, bucket=closed, row_id="or-" + "0" * 24, input_tokens=100, output_tokens=50)
    served = await repo.list_closed(user_id=1, after=None, since=None, limit=10)
    assert [row.input_tokens for row in served.rows] == [100]

    await repo.add([_delta(bucket=closed, input_tokens=7, output_tokens=7)])

    again = await repo.list_closed(user_id=1, after=None, since=None, limit=10)
    assert again.rows == served.rows
    rows = await _ledger(pool)
    assert sorted((r["input_tokens"], r["bucket"] != closed) for r in rows) == [(7, True), (100, False)]


# ── Row ids ──────────────────────────────────────────────────────────


async def test_a_row_id_is_made_from_what_the_row_stands_for(repo, pool):
    minute = await _db_minute(pool)

    await repo.add([_delta(bucket=minute, input_tokens=1)])
    (first,) = await _ledger(pool)
    await repo.add([_delta(bucket=minute, input_tokens=1)])
    (again,) = await _ledger(pool)

    assert ROW_ID.fullmatch(first["row_id"])
    assert again["row_id"] == first["row_id"]


async def test_rows_that_differ_in_any_field_have_different_ids(repo, pool):
    minute = await _db_minute(pool)
    base = {"bucket": minute, "input_tokens": 1}

    await repo.add(
        [
            _delta(**base),
            _delta(**base, user_id=2),
            _delta(**base, operation="indexing"),
            _delta(**base, end_user="instance:bob.twake.app"),
            _delta(**base, partition="bob.twake.app"),
            _delta(**base, model="model-b"),
            _delta(bucket=minute, unit="page", units=1),
        ]
    )

    rows = await _ledger(pool)
    assert len(rows) == 7
    assert len({row["row_id"] for row in rows}) == 7


# ── Reading ──────────────────────────────────────────────────────────


async def test_only_closed_minutes_are_served(repo, pool):
    old = await _db_minute(pool, minutes_ago=5)
    now = await _db_minute(pool)
    await _seed(pool, bucket=old, row_id="or-" + "1" * 24)
    await _seed(pool, bucket=now, row_id="or-" + "2" * 24)
    closed_before_low = await _db_minute(pool, seconds_ago=30)

    page = await repo.list_closed(user_id=1, after=None, since=None, limit=10)

    closed_before_high = await _db_minute(pool, seconds_ago=30)
    assert [row.id for row in page.rows] == ["or-" + "1" * 24]
    assert closed_before_low <= page.closed_before <= closed_before_high
    assert page.has_more is False


async def test_a_minute_is_served_once_it_ended_longer_ago_than_the_close_grace(postgres_store, pool):
    repo = PgUsageRepository(lambda: postgres_store.pool, write_grace_seconds=100, close_grace_seconds=600)
    still_open = await _db_minute(pool, minutes_ago=5)
    closed = await _db_minute(pool, minutes_ago=12)
    await _seed(pool, bucket=still_open, row_id="or-" + "1" * 24)
    await _seed(pool, bucket=closed, row_id="or-" + "2" * 24)

    page = await repo.list_closed(user_id=1, after=None, since=None, limit=10)

    assert [row.id for row in page.rows] == ["or-" + "2" * 24]


async def test_a_key_reads_only_its_own_users_rows(repo, pool):
    minute = await _db_minute(pool, minutes_ago=5)
    await _seed(pool, user_id=1, bucket=minute, row_id="or-" + "1" * 24)
    await _seed(pool, user_id=2, bucket=minute, row_id="or-" + "2" * 24, input_tokens=99)

    mine = await repo.list_closed(user_id=1, after=None, since=None, limit=10)
    theirs = await repo.list_closed(user_id=2, after=None, since=None, limit=10)
    nobody = await repo.list_closed(user_id=3, after=None, since=None, limit=10)

    assert [row.id for row in mine.rows] == ["or-" + "1" * 24]
    assert [row.id for row in theirs.rows] == ["or-" + "2" * 24]
    assert nobody.rows == []


async def test_a_page_says_where_the_closed_minutes_end_even_when_it_is_empty(repo, pool):
    before = await _db_minute(pool, seconds_ago=30)

    page = await repo.list_closed(user_id=1, after=None, since=None, limit=10)

    after = await _db_minute(pool, seconds_ago=30)
    assert page.rows == []
    assert page.has_more is False
    assert before <= page.closed_before <= after


async def test_rows_come_oldest_first_then_by_id(repo, pool):
    first, second = await _db_minute(pool, minutes_ago=9), await _db_minute(pool, minutes_ago=8)
    await _seed(pool, bucket=second, row_id="or-" + "a" * 24, model="m1")
    await _seed(pool, bucket=first, row_id="or-" + "c" * 24, model="m2")
    await _seed(pool, bucket=first, row_id="or-" + "b" * 24, model="m3")

    page = await repo.list_closed(user_id=1, after=None, since=None, limit=10)

    assert [(row.bucket_start, row.id) for row in page.rows] == [
        (first, "or-" + "b" * 24),
        (first, "or-" + "c" * 24),
        (second, "or-" + "a" * 24),
    ]


async def _seven_rows(pool) -> list[tuple[int, str]]:
    expected = []
    for index in range(7):
        minute = await _db_minute(pool, minutes_ago=20 - index // 3)
        row_id = f"or-{index:024d}"
        await _seed(pool, bucket=minute, row_id=row_id, model=f"model-{index}")
        expected.append((minute, row_id))
    return sorted(expected)


async def test_pages_follow_one_another_without_gap_or_repeat(repo, pool):
    expected = await _seven_rows(pool)

    seen, pages, after = [], [], None
    while True:
        page = await repo.list_closed(user_id=1, after=after, since=None, limit=3)
        pages.append((len(page.rows), page.has_more))
        seen.extend((row.bucket_start, row.id) for row in page.rows)
        if not page.has_more:
            break
        last = page.rows[-1]
        after = UsagePosition(bucket_start=last.bucket_start, row_id=last.id)

    assert seen == expected
    assert pages == [(3, True), (3, True), (1, False)]


@pytest.mark.parametrize(("limit", "has_more"), [(6, True), (7, False), (8, False)])
async def test_has_more_is_true_only_when_rows_remain_beyond_the_limit(repo, pool, limit, has_more):
    await _seven_rows(pool)

    page = await repo.list_closed(user_id=1, after=None, since=None, limit=limit)

    assert page.has_more is has_more
    assert len(page.rows) == min(limit, 7)


async def test_since_starts_at_the_first_minute_wanted(repo, pool):
    expected = await _seven_rows(pool)
    wanted = expected[3][0]

    page = await repo.list_closed(user_id=1, after=None, since=wanted, limit=10)

    assert [(row.bucket_start, row.id) for row in page.rows] == [pair for pair in expected if pair[0] >= wanted]


async def test_after_wins_over_since(repo, pool):
    expected = await _seven_rows(pool)
    after = UsagePosition(bucket_start=expected[4][0], row_id=expected[4][1])

    page = await repo.list_closed(user_id=1, after=after, since=expected[0][0], limit=10)

    assert [(row.bucket_start, row.id) for row in page.rows] == expected[5:]


async def test_the_position_that_starts_a_minute_leads_to_every_row_of_that_minute(repo, pool):
    expected = await _seven_rows(pool)
    minute = expected[3][0]

    page = await repo.list_closed(user_id=1, after=UsagePosition(minute, ""), since=None, limit=10)

    assert [(row.bucket_start, row.id) for row in page.rows] == [pair for pair in expected if pair[0] >= minute]


# ── What a row is served as ──────────────────────────────────────────


async def test_a_row_of_tokens_is_served_without_units(repo, pool):
    minute = await _db_minute(pool, minutes_ago=5)
    await _seed(pool, bucket=minute, row_id="or-" + "1" * 24, input_tokens=5400, output_tokens=620)

    (row,) = (await repo.list_closed(user_id=1, after=None, since=None, limit=10)).rows

    assert (row.input_tokens, row.output_tokens, row.units, row.unit) == (5400, 620, None, None)
    assert (row.operation, row.end_user, row.partition, row.model) == (
        "question",
        "instance:alice.twake.app",
        "alice.twake.app",
        "model-a",
    )


async def test_a_row_of_pages_is_served_with_a_whole_number_of_pages(repo, pool):
    minute = await _db_minute(pool, minutes_ago=5)
    await _seed(
        pool,
        bucket=minute,
        row_id="or-" + "1" * 24,
        operation="indexing",
        unit="page",
        model="marker",
        input_tokens=0,
        output_tokens=0,
        units=12.0,
    )

    (row,) = (await repo.list_closed(user_id=1, after=None, since=None, limit=10)).rows

    assert row.units == 12
    assert isinstance(row.units, int)
    assert (row.unit, row.input_tokens, row.output_tokens) == ("page", 0, 0)


async def test_a_row_of_seconds_is_served_to_the_millisecond(repo, pool):
    minute = await _db_minute(pool)
    for _ in range(3):
        await repo.add([_delta(bucket=minute, model="whisper-1", unit="second", units=0.1)])
    await pool.execute("UPDATE usage_ledger SET bucket_start = bucket_start - interval '5 minutes'")

    (row,) = (await repo.list_closed(user_id=1, after=None, since=None, limit=10)).rows

    assert row.units == 0.3
    assert row.unit == "second"


async def test_what_there_is_none_of_is_served_as_null(repo, pool):
    minute = await _db_minute(pool, minutes_ago=5)
    await _seed(pool, bucket=minute, row_id="or-" + "1" * 24, end_user="", partition="")

    (row,) = (await repo.list_closed(user_id=1, after=None, since=None, limit=10)).rows

    assert row.end_user is None
    assert row.partition is None


# ── Keeping ──────────────────────────────────────────────────────────


async def test_purge_deletes_what_is_older_than_the_retention(repo, pool):
    kept, gone = await _db_minute(pool, minutes_ago=24 * 60), await _db_minute(pool, minutes_ago=40 * 24 * 60)
    await _seed(pool, bucket=kept, row_id="or-" + "1" * 24)
    await _seed(pool, bucket=gone, row_id="or-" + "2" * 24)

    deleted = await repo.purge(retention_days=30)

    assert deleted == 1
    assert [row["row_id"] for row in await _ledger(pool)] == ["or-" + "1" * 24]


async def test_purge_with_nothing_old_deletes_nothing(repo, pool):
    await _seed(pool, bucket=await _db_minute(pool), row_id="or-" + "1" * 24)

    assert await repo.purge(retention_days=30) == 0


# ── Configuration ────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("write_grace", "close_grace"),
    [(20, 20), (20, 24), (30, 20)],
)
async def test_graces_that_would_let_a_served_row_change_are_refused(postgres_store, write_grace, close_grace):
    with pytest.raises(ValueError, match="close"):
        PgUsageRepository(
            lambda: postgres_store.pool,
            write_grace_seconds=write_grace,
            close_grace_seconds=close_grace,
            flush_timeout_seconds=5.0,
        )
