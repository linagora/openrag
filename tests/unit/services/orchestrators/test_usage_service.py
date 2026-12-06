"""What the usage API asks of the ledger, and how it chains one page to the next."""

from __future__ import annotations

from collections.abc import Sequence

import pytest
from core.ports.usage_repo import UsageRepository
from core.usage import ClosedUsage, UsageDelta, UsagePosition, UsageRow, decode_cursor, encode_cursor
from core.utils.exceptions import InvalidUsageCursorError
from services.orchestrators.usage_service import UsageService

CLOSED_BEFORE = 1_796_631_240  # 2026-12-07T08:14:00Z
MINUTE = 1_796_631_060


def row(row_id: str, bucket_start: int = MINUTE) -> UsageRow:
    return UsageRow(
        id=row_id,
        bucket_start=bucket_start,
        operation="question",
        end_user="instance:alice.twake.app",
        partition="alice.twake.app",
        model="m",
        input_tokens=10,
        output_tokens=2,
        units=None,
        unit=None,
    )


class FakeRepo(UsageRepository):
    def __init__(self, page: ClosedUsage) -> None:
        self.page = page
        self.calls: list[dict] = []

    async def add(self, deltas: Sequence[UsageDelta]) -> None:  # pragma: no cover - not used here
        raise NotImplementedError

    async def list_closed(self, *, user_id, after, since, limit) -> ClosedUsage:
        self.calls.append({"user_id": user_id, "after": after, "since": since, "limit": limit})
        return self.page

    async def purge(self, *, retention_days: int) -> int:  # pragma: no cover - not used here
        raise NotImplementedError


def service_for(rows: list[UsageRow], *, has_more: bool = False) -> tuple[UsageService, FakeRepo]:
    repo = FakeRepo(ClosedUsage(rows=rows, has_more=has_more, closed_before=CLOSED_BEFORE))
    return UsageService(repo), repo


async def test_a_page_that_was_cut_leads_to_the_row_that_follows_its_last():
    service, _ = service_for([row("or-a"), row("or-b")], has_more=True)

    page = await service.list_records(user_id=3, after=None, since=None, limit=2)

    assert page.has_more is True
    assert decode_cursor(page.next_cursor) == UsagePosition(MINUTE, "or-b")


async def test_a_page_that_reached_the_end_leads_to_the_first_minute_that_is_not_closed():
    service, _ = service_for([row("or-a")])

    page = await service.list_records(user_id=3, after=None, since=None, limit=10)

    assert page.has_more is False
    assert decode_cursor(page.next_cursor) == UsagePosition(CLOSED_BEFORE, "")
    assert page.closed_before == CLOSED_BEFORE


async def test_an_empty_page_still_gives_a_cursor_to_ask_again_with():
    service, _ = service_for([])

    page = await service.list_records(user_id=3, after=None, since=None, limit=10)

    assert page.rows == []
    assert page.has_more is False
    assert decode_cursor(page.next_cursor) == UsagePosition(CLOSED_BEFORE, "")


async def test_the_cursor_that_was_given_is_decoded_and_passed_on_with_the_other_parameters():
    service, repo = service_for([])
    after = encode_cursor(UsagePosition(MINUTE, "or-a"))

    await service.list_records(user_id=3, after=after, since=1_796_000_000, limit=25)

    assert repo.calls == [{"user_id": 3, "after": UsagePosition(MINUTE, "or-a"), "since": 1_796_000_000, "limit": 25}]


async def test_a_cursor_that_this_api_did_not_give_is_refused_before_the_ledger_is_read():
    service, repo = service_for([])

    with pytest.raises(InvalidUsageCursorError):
        await service.list_records(user_id=3, after="not-a-cursor", since=None, limit=10)

    assert repo.calls == []


async def test_a_cursor_never_moves_back():
    service, _ = service_for([])
    ahead = UsagePosition(CLOSED_BEFORE + 600, "or-z")

    page = await service.list_records(user_id=3, after=encode_cursor(ahead), since=None, limit=10)

    assert decode_cursor(page.next_cursor) == ahead


async def test_the_rows_are_served_as_the_ledger_gave_them():
    rows = [row("or-a"), row("or-b")]
    service, _ = service_for(rows)

    page = await service.list_records(user_id=3, after=None, since=None, limit=10)

    assert page.rows == rows


async def test_the_caller_reads_the_rows_of_its_own_user_only():
    service, repo = service_for([])

    await service.list_records(user_id=7, after=None, since=None, limit=10)

    assert [call["user_id"] for call in repo.calls] == [7]
