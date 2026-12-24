"""Direct chunk reads keep a file's committed version only (``drop_stale_rows``)."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from loguru import logger
from prometheus_client import REGISTRY
from services.storage import catalog_searcher
from services.storage.committed_chunks import drop_stale_rows

_OLD = datetime(2026, 12, 1, tzinfo=UTC)
_COMMITTED = datetime(2026, 12, 2, tzinfo=UTC)
_METRIC = "openrag_retrieval_stale_chunks_dropped_total"


def _row(chunk_id: int, file_id: str, stamp: datetime | None) -> dict:
    marked = {"_openrag_indexing_task_id": "task", "indexed_at": stamp.isoformat()} if stamp else {}
    return {"_id": chunk_id, "partition": "p", "file_id": file_id, **marked}


def _catalog(indexed: dict) -> AsyncMock:
    repo = AsyncMock()
    repo.get_indexed_documents.return_value = indexed
    return repo


async def test_only_another_version_is_dropped():
    rows = [_row(1, "f", _OLD), _row(2, "f", _COMMITTED), _row(3, "f", None)]

    kept = await drop_stale_rows(_catalog({("p", "f"): _COMMITTED}), rows, partition="p")

    assert [row["_id"] for row in kept] == [2, 3]


async def test_rows_of_a_file_the_catalog_does_not_list_are_kept():
    """They are not a stale version: what to do with them isn't decided by this check."""
    rows = [_row(1, "gone", _OLD), _row(2, "f", _OLD)]
    before = REGISTRY.get_sample_value(_METRIC)

    kept = await drop_stale_rows(_catalog({("p", "f"): _COMMITTED}), rows, partition="p")

    assert [row["_id"] for row in kept] == [1]
    assert REGISTRY.get_sample_value(_METRIC) - before == 1


async def test_a_short_file_is_read_again_without_counting_anything_as_stale():
    repo = _catalog({("p", "f"): _COMMITTED})
    repo.get_indexed_versions.return_value = {("p", "f"): (_COMMITTED, 2)}
    reread = AsyncMock(return_value=[_row(1, "f", _COMMITTED), _row(2, "f", _COMMITTED)])
    before = REGISTRY.get_sample_value(_METRIC)

    kept = await drop_stale_rows(repo, [_row(1, "f", _COMMITTED)], partition="p", reread=reread)

    assert [row["_id"] for row in kept] == [1, 2]
    reread.assert_awaited_once_with(["f"])
    assert REGISTRY.get_sample_value(_METRIC) == before


async def test_a_catalog_failure_propagates():
    """Showing the rows unchecked could show a version that was replaced."""
    repo = AsyncMock()
    repo.get_indexed_documents.side_effect = ConnectionError("catalog down")

    with pytest.raises(ConnectionError):
        await drop_stale_rows(repo, [_row(1, "f", _COMMITTED)], partition="p")


async def test_dropped_rows_are_counted_and_logged_with_their_file(monkeypatch):
    monkeypatch.setattr(catalog_searcher, "_next_stale_warning_at", 0.0)
    records = []
    sink = logger.add(lambda message: records.append(message.record), level="WARNING")
    before = REGISTRY.get_sample_value(_METRIC)
    try:
        for _ in range(2):
            rows = [_row(1, "f", _OLD), _row(2, "f", _OLD)]
            assert await drop_stale_rows(_catalog({("p", "f"): _COMMITTED}), rows, partition="p") == []
    finally:
        logger.remove(sink)

    assert REGISTRY.get_sample_value(_METRIC) - before == 4
    # The same once-a-minute budget as search: the second drop is counted, not logged.
    [record] = records
    assert record["extra"]["stale_files_sample"] == [{"partition": "p", "file_id": "f"}]
    assert record["extra"]["dropped_chunks"] == 2
