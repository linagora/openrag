"""Usage accounting: what a question and an indexed document consume shows on GET /usage/records.

A row is served once its minute is closed: 30 seconds after the minute ended, and a
process writes what it recorded every 5 seconds. The test that waits for the rows
is given more time than the 120 seconds the suite allows a test.
"""

import re
import time
import uuid

import conftest
import httpx
import pytest
from conftest import wait_for_indexing

INSTANT = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
MINUTE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:00Z$")
ROW_ID = re.compile(r"^or-[0-9a-f]{24}$")

# 90 seconds after the start of its minute, a row is served; a flush adds 5 more.
ROWS_SERVED_WITHIN_SECONDS = 150

ROW_FIELDS = {
    "id",
    "bucket_start",
    "operation",
    "end_user",
    "partition",
    "model",
    "input_tokens",
    "output_tokens",
    "units",
    "unit",
}


def read_usage(client, **params):
    """Every closed row that a key can read, page after page.

    Returns the rows and the cursor of the last answer, as a quota service would keep it.
    """
    rows: list[dict] = []
    cursor = None
    while True:
        query = {**params, **({"after": cursor} if cursor else {})}
        response = client.get("/usage/records", params=query)
        assert response.status_code == 200, response.text
        page = response.json()
        assert set(page) == {"items", "next_cursor", "has_more", "closed_before"}
        assert INSTANT.match(page["closed_before"]), page["closed_before"]
        assert page["next_cursor"], "the cursor is always there, also on an empty page"
        rows += page["items"]
        cursor = page["next_cursor"]
        if not page["has_more"]:
            return rows, cursor


def wait_for_rows(client, wanted, timeout=ROWS_SERVED_WITHIN_SECONDS):
    """Read what *client*'s key can read until a row satisfies *wanted*, or the time is up."""
    deadline = time.time() + timeout
    while True:
        rows, cursor = read_usage(client)
        found = [row for row in rows if wanted(row)]
        if found or time.time() > deadline:
            return rows, found, cursor
        time.sleep(5)


@pytest.fixture
def usage_run(api_client, user_client, created_user, tmp_path):
    """An administrator indexes a document, a regular user asks a question about it.

    The calls are made with two different keys, so that each key's own rows can be
    told from the other's.
    """
    partition = f"test-usage-{uuid.uuid4().hex[:8]}"
    end_user = f"instance:{partition}.twake.app"

    response = api_client.post(f"/partition/{partition}")
    assert response.status_code in [200, 201], f"Failed to create partition: {response.text}"

    file_path = tmp_path / "usage.txt"
    file_path.write_text("Machine learning is a subset of artificial intelligence.\n")
    with open(file_path, "rb") as f:
        response = api_client.post(
            f"/indexer/partition/{partition}/file/usage-doc",
            files={"file": ("usage.txt", f, "text/plain")},
            data={"metadata": "{}"},
        )
    assert response.status_code in [200, 201, 202], response.text
    wait_for_indexing(api_client, response.json())

    response = api_client.post(f"/partition/{partition}/users", data={"user_id": created_user["id"], "role": "viewer"})
    assert response.status_code in [200, 201], response.text

    response = user_client.post(
        "/v1/chat/completions",
        json={
            "model": f"openrag-{partition}",
            "messages": [{"role": "user", "content": "What is machine learning?"}],
            "user": end_user,
        },
    )
    assert response.status_code == 200, response.text

    yield {"partition": partition, "end_user": end_user}

    try:
        api_client.delete(f"/partition/{partition}")
    except Exception:
        pass


class TestUsageRecords:
    @pytest.mark.timeout(300)
    def test_a_question_and_an_indexed_document_show_for_their_partition_and_user(
        self, api_client, user_client, usage_run
    ):
        partition, end_user = usage_run["partition"], usage_run["end_user"]

        user_rows, questions, user_cursor = wait_for_rows(user_client, lambda row: row["end_user"] == end_user)
        admin_rows, indexing, _ = wait_for_rows(
            api_client, lambda row: row["partition"] == partition and row["operation"] == "indexing"
        )

        assert questions, f"no row for {end_user} after {ROWS_SERVED_WITHIN_SECONDS}s: {user_rows}"
        assert all(row["operation"] == "question" and row["partition"] == partition for row in questions)
        assert sum(row["input_tokens"] for row in questions) > 0

        assert indexing, f"no indexing row for {partition} after {ROWS_SERVED_WITHIN_SECONDS}s: {admin_rows}"
        assert all(row["end_user"] == f"partition:{partition}" for row in indexing)
        assert sum(row["input_tokens"] for row in indexing) > 0

        for row in questions + indexing:
            assert set(row) == ROW_FIELDS
            assert ROW_ID.match(row["id"]), row["id"]
            assert MINUTE.match(row["bucket_start"]), row["bucket_start"]
            assert row["model"]
            assert (row["unit"], row["units"]) == (None, None), "these rows count tokens"

        # A key reads only its own calls, whatever its role: the question was asked
        # with the user's key and the document was indexed with the administrator's.
        assert not [row for row in user_rows if row["partition"] == partition and row["operation"] == "indexing"]
        assert not [row for row in admin_rows if row["end_user"] == end_user]

        # A caller that keeps the cursor it was given reads nothing twice and misses nothing.
        # A minute may close between two reads, so what was read first is a prefix of what is read next.
        paged, _ = read_usage(user_client, limit=1)
        read_ids = [row["id"] for row in user_rows]
        assert [row["id"] for row in paged][: len(read_ids)] == read_ids
        assert len({row["id"] for row in paged}) == len(paged)
        assert [(row["bucket_start"], row["id"]) for row in paged] == sorted(
            (row["bucket_start"], row["id"]) for row in paged
        )
        again, _ = read_usage(user_client, after=user_cursor)
        assert not {row["id"] for row in again} & set(read_ids)

    def test_a_user_with_no_calls_reads_nothing(self, user_client):
        rows, cursor = read_usage(user_client)

        assert rows == []
        assert cursor

    def test_a_cursor_that_this_api_did_not_give_is_refused(self, api_client):
        response = api_client.get("/usage/records", params={"after": "not-a-cursor"})

        assert response.status_code == 400
        assert "INVALID_CURSOR" in response.json()["detail"]

    @pytest.mark.parametrize("limit", [0, 5001])
    def test_a_page_is_between_1_and_5000_rows(self, api_client, limit):
        assert api_client.get("/usage/records", params={"limit": limit}).status_code == 422

    def test_since_is_an_instant_in_utc_with_whole_seconds(self, api_client):
        assert api_client.get("/usage/records", params={"since": "2026-12-07T08:10:00Z"}).status_code == 200
        assert api_client.get("/usage/records", params={"since": "yesterday"}).status_code == 422

    def test_a_request_without_a_key_reads_nothing(self):
        if not conftest.is_auth_enabled():
            pytest.skip("Authentication is disabled")

        response = httpx.get(f"{conftest.API_BASE_URL}/usage/records", timeout=30.0)

        assert response.status_code in (401, 403)
