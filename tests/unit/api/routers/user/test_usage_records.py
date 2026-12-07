"""GET /usage/records: what a caller's key reads of its own usage.

The route is transport only: it checks the parameters, takes the caller from
its key and never from the request, and shapes the service's page into the
rows the quota service reads (UTC minutes, whole pages, null for what there
is none of).
"""

from __future__ import annotations

import json
import re

import httpx
import pytest
from api.dependencies.auth import current_user
from api.error_handlers import register_error_handlers
from api.routers.user import usage
from core.usage import UsagePage, UsagePosition, UsageRow, encode_cursor
from core.utils.exceptions import InvalidUsageCursorError
from di.providers import get_usage_service
from fastapi import FastAPI

INSTANT = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")
MINUTE = 1_796_631_000  # 2026-12-07T08:10:00Z
CLOSED_BEFORE = 1_796_631_180  # 2026-12-07T08:13:00Z


def tokens_row(row_id: str = "or-a", **changes) -> UsageRow:
    values = {
        "id": row_id,
        "bucket_start": MINUTE,
        "operation": "question",
        "end_user": "instance:alice.twake.app",
        "partition": "alice.twake.app",
        "model": "Mistral-Small-3.1-24B-Instruct-2503",
        "input_tokens": 5400,
        "output_tokens": 620,
        "units": None,
        "unit": None,
    }
    return UsageRow(**{**values, **changes})


class RecordingService:
    def __init__(self, rows: list[UsageRow] | None = None, *, has_more: bool = False) -> None:
        self.rows = rows or []
        self.has_more = has_more
        self.calls: list[dict] = []
        self.error: Exception | None = None

    async def list_records(self, **kwargs) -> UsagePage:
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return UsagePage(
            rows=self.rows,
            next_cursor=encode_cursor(UsagePosition(CLOSED_BEFORE, "")),
            has_more=self.has_more,
            closed_before=CLOSED_BEFORE,
        )


@pytest.fixture
def service() -> RecordingService:
    return RecordingService()


@pytest.fixture
def app(service) -> FastAPI:
    app = FastAPI()
    register_error_handlers(app)
    app.include_router(usage.router, prefix="/usage")
    app.dependency_overrides[current_user] = lambda: {"id": 7, "is_admin": False}
    app.dependency_overrides[get_usage_service] = lambda: service
    return app


@pytest.fixture
def client(app, async_client_factory):
    return async_client_factory(app)


async def get(client, path="/usage/records", **params):
    async with client:
        return await client.get(path, params=params)


async def test_a_page_is_served_in_the_shape_the_quota_service_reads(client, service):
    service.rows = [tokens_row()]

    response = await get(client)

    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {"items", "next_cursor", "has_more", "closed_before"}
    assert body["items"] == [
        {
            "id": "or-a",
            "bucket_start": "2026-12-07T08:10:00Z",
            "operation": "question",
            "end_user": "instance:alice.twake.app",
            "partition": "alice.twake.app",
            "model": "Mistral-Small-3.1-24B-Instruct-2503",
            "input_tokens": 5400,
            "output_tokens": 620,
            "units": None,
            "unit": None,
        }
    ]
    assert body["has_more"] is False
    assert body["closed_before"] == "2026-12-07T08:13:00Z"
    assert 1 <= len(body["next_cursor"]) <= 512


async def test_pages_are_served_as_a_whole_number_and_seconds_as_a_number(client, service):
    service.rows = [
        tokens_row(
            "or-p", operation="indexing", model="marker", input_tokens=0, output_tokens=0, units=12, unit="page"
        ),
        tokens_row("or-s", model="whisper-1", input_tokens=0, output_tokens=0, units=2.5, unit="second"),
    ]

    response = await get(client)

    # What the quota service validates is the JSON token: 12, not 12.0.
    body = json.loads(response.text, parse_int=lambda s: ("int", s), parse_float=lambda s: ("float", s))
    pages, seconds = body["items"]
    assert (pages["units"], pages["unit"]) == (("int", "12"), "page")
    assert (seconds["units"], seconds["unit"]) == (("float", "2.5"), "second")


async def test_what_there_is_none_of_is_null(client, service):
    service.rows = [tokens_row(end_user=None, partition=None)]

    (item,) = (await get(client)).json()["items"]

    assert item["end_user"] is None
    assert item["partition"] is None


async def test_every_instant_has_whole_seconds_in_utc(client, service):
    service.rows = [tokens_row(bucket_start=MINUTE + 60)]

    body = (await get(client)).json()

    assert INSTANT.fullmatch(body["items"][0]["bucket_start"])
    assert body["items"][0]["bucket_start"].endswith(":00Z")
    assert INSTANT.fullmatch(body["closed_before"])


async def test_the_caller_is_the_user_of_its_key_and_nobody_else(client, service):
    await get(client, user_id="1", user="1", owner="admin")

    assert [call["user_id"] for call in service.calls] == [7]


async def test_without_a_key_nothing_is_served(service):
    app = FastAPI()
    register_error_handlers(app)
    app.include_router(usage.router, prefix="/usage")
    app.dependency_overrides[get_usage_service] = lambda: service
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        response = await client.get("/usage/records")

    assert response.status_code == 401
    assert service.calls == []


async def test_a_first_call_asks_for_five_hundred_rows_from_the_start(client, service):
    await get(client)

    assert service.calls == [{"user_id": 7, "after": None, "since": None, "limit": 500}]


async def test_the_parameters_are_passed_to_the_service(client, service):
    cursor = encode_cursor(UsagePosition(MINUTE, "or-a"))

    await get(client, after=cursor, since="2026-12-07T08:00:00Z", limit=25)

    assert service.calls == [{"user_id": 7, "after": cursor, "since": 1_796_630_400, "limit": 25}]


@pytest.mark.parametrize("limit", [1, 5000])
async def test_the_limit_may_be_as_small_as_one_and_as_large_as_five_thousand(client, limit):
    assert (await get(client, limit=limit)).status_code == 200


@pytest.mark.parametrize("limit", [0, -1, 5001, "many"])
async def test_a_limit_out_of_range_is_refused(client, service, limit):
    response = await get(client, limit=limit)

    assert response.status_code == 422
    assert service.calls == []


@pytest.mark.parametrize(
    "since",
    ["yesterday", "12", "2026-12-07", "2026-12-07T08:00:00", "2026-12-07T08:00:00+01:00", "2026-13-45T00:00:00Z"],
)
async def test_a_since_that_is_not_an_instant_in_utc_is_refused(client, service, since):
    response = await get(client, since=since)

    assert response.status_code == 422
    assert service.calls == []


@pytest.mark.parametrize("after", ["", "x" * 513])
async def test_a_cursor_of_the_wrong_length_is_refused(client, service, after):
    response = await get(client, after=after)

    assert response.status_code == 422
    assert service.calls == []


async def test_a_cursor_this_api_did_not_give_is_a_bad_request(client, service):
    service.error = InvalidUsageCursorError()

    response = await get(client, after="garbage")

    assert response.status_code == 400
    assert response.json()["detail"].startswith("[INVALID_CURSOR]")
