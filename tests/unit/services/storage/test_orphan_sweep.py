from datetime import UTC, datetime, timedelta

import pytest
from core.ports.document_repo import SweepFileState
from services.storage import orphan_sweep
from services.storage.orphan_sweep import sweep_partition

NOW = datetime(2026, 12, 15, 12, tzinfo=UTC)
OLD = NOW - timedelta(days=1)
OLDER = OLD - timedelta(days=1)


class Catalog:
    """Answers ``get_sweep_states`` from a dict of file id to (indexed_at, busy[, stale_fence])."""

    def __init__(self, files=None, *, partition="a"):
        self.files = dict(files or {})
        self.partition = partition
        self.calls = []

    async def get_sweep_states(self, keys, *, stale_fence_seconds, drop_stale_fences=False):
        self.calls.append((set(keys), stale_fence_seconds, drop_stale_fences))
        states = {}
        for partition, file_id in keys:
            indexed_at, busy, *stale = (
                self.files.get(file_id, (None, False)) if partition == self.partition else (None, False)
            )
            states[partition, file_id] = SweepFileState(
                indexed_at=indexed_at, busy=busy, stale_fence=bool(stale and stale[0])
            )
        return states


class Vectors:
    def __init__(self, rows):
        self.rows = rows
        self.deleted = []
        self.metadata_reads = 0
        self.closed = 0
        self.collection = True

    async def collection_exists(self, name):
        return self.collection

    async def iter_chunk_metadata(self, collection, *, partition, file_ids=None, batch_size=500):
        self.metadata_reads += 1
        rows = [r for r in self.rows if r["partition"] == partition and (file_ids is None or r["file_id"] in file_ids)]
        try:
            for offset in range(0, len(rows), batch_size):
                yield rows[offset : offset + batch_size]
        finally:
            self.closed += 1

    async def delete(self, ids, collection):
        self.deleted.extend(ids)
        return len(ids)


def row(id, file_id, timestamp=OLD, partition="a"):
    return {
        "_id": id,
        "file_id": file_id,
        "partition": partition,
        "indexed_at": timestamp.isoformat() if isinstance(timestamp, datetime) else timestamp,
    }


async def sweep(catalog, vectors, *, delete=True, page_size=2, **kwargs):
    events = [
        event
        async for event in sweep_partition(
            catalog, vectors, "collection", "a", delete=delete, now=NOW, page_size=page_size, **kwargs
        )
    ]
    return events, events[-1]


def chunk_ids(events, kind):
    return [c["chunk_id"] for e in events if e["type"] == kind for c in e["chunks"]]


async def test_an_aged_orphan_is_removed_by_the_ids_read():
    vectors = Vectors([row(1, "orphan"), row(2, "orphan")])

    events, summary = await sweep(Catalog(), vectors)

    assert vectors.deleted == ["1", "2"]
    assert chunk_ids(events, "sweep_orphan_chunks") == ["1", "2"]
    assert summary["orphan_chunks"] == 2
    assert summary["deleted_chunks"] == 2


async def test_young_and_unaged_chunks_are_never_judged():
    vectors = Vectors([row(1, "orphan", NOW - timedelta(minutes=5)), row(2, "orphan", None), row(3, "orphan", "bad")])
    catalog = Catalog()

    _, summary = await sweep(catalog, vectors)

    assert vectors.deleted == []
    assert summary["recent_chunks_skipped"] == 1
    assert summary["unaged_chunks"] == 2
    assert catalog.calls == []


async def test_the_chunks_of_a_busy_file_stay_whatever_they_are():
    catalog = Catalog({"orphan": (None, True), "replaced": (OLD, True)})
    vectors = Vectors([row(1, "orphan"), row(2, "replaced", OLDER), row(3, "replaced")])

    _, summary = await sweep(catalog, vectors)

    assert vectors.deleted == []
    assert summary["busy_chunks_skipped"] == 3


async def test_a_file_the_catalog_doesnt_answer_for_is_left_alone():
    class Silent(Catalog):
        async def get_sweep_states(self, keys, *, stale_fence_seconds, drop_stale_fences=False):
            return {}

    vectors = Vectors([row(1, "orphan")])

    _, summary = await sweep(Silent(), vectors)

    assert vectors.deleted == []
    assert summary["busy_chunks_skipped"] == 1


async def test_chunks_a_replace_left_are_removed_and_the_current_ones_stay():
    catalog = Catalog({"f": (OLD, False)})
    vectors = Vectors([row(1, "f", OLDER), row(2, "f"), row(3, "f", OLDER)])

    events, summary = await sweep(catalog, vectors)

    assert sorted(vectors.deleted) == ["1", "3"]
    assert sorted(chunk_ids(events, "sweep_replaced_chunks")) == ["1", "3"]
    assert summary["replaced_chunks"] == 2


async def test_a_chunk_newer_than_the_catalog_stays_and_its_file_is_reported_once():
    """A replace stores its chunks before it commits: they may be about to become the file's."""
    catalog = Catalog({"f": (OLDER, False)})
    vectors = Vectors([row(1, "f", OLDER), row(2, "f", OLD), row(3, "f", OLD), row(4, "f", OLD)])

    events, summary = await sweep(catalog, vectors)

    assert vectors.deleted == []
    assert summary["replaced_chunks"] == 0
    assert summary["newer_chunks"] == 3
    assert [e["file_ids"] for e in events if e["type"] == "sweep_newer_files"] == [["f"]]


async def test_a_file_with_no_chunk_at_its_catalog_time_is_only_reported():
    """A backfilled ``indexed_at`` or an old copy: nothing tells which chunks are current."""
    catalog = Catalog({"legacy": (OLD, False)})
    vectors = Vectors([row(1, "legacy", OLDER), row(2, "legacy", OLDER), row(3, "legacy", OLDER)])

    events, summary = await sweep(catalog, vectors)

    assert vectors.deleted == []
    assert [e["file_ids"] for e in events if e["type"] == "sweep_unverified_files"] == [["legacy"]]
    assert summary["unverified_files"] == 1


async def test_a_catalog_row_younger_than_the_grace_keeps_the_older_chunks():
    catalog = Catalog({"f": (NOW - timedelta(minutes=5), False)})
    vectors = Vectors([row(1, "f", OLDER), row(2, "f", NOW - timedelta(minutes=5))])

    _, summary = await sweep(catalog, vectors)

    assert vectors.deleted == []
    assert summary["replaced_chunks"] == 0
    assert summary["recent_chunks_skipped"] == 2


async def test_a_file_spanning_pages_is_checked_once():
    catalog = Catalog({"f": (OLD, False)})
    vectors = Vectors([row(1, "f", OLDER), row(2, "f", OLDER), row(3, "f", OLDER), row(4, "f")])

    _, summary = await sweep(catalog, vectors, page_size=2)

    assert sorted(vectors.deleted) == ["1", "2", "3"]
    # The partition's scan, then one check of the file's current chunks.
    assert vectors.metadata_reads == 2


async def test_without_delete_it_only_reports():
    catalog = Catalog({"f": (OLD, False)})
    vectors = Vectors([row(1, "orphan"), row(2, "f", OLDER), row(3, "f")])

    events, summary = await sweep(catalog, vectors, delete=False)

    assert vectors.deleted == []
    assert chunk_ids(events, "sweep_orphan_chunks") == ["1"]
    assert chunk_ids(events, "sweep_replaced_chunks") == ["2"]
    assert summary["delete"] is False
    assert summary["deleted_chunks"] == 0


async def test_the_grace_is_also_the_stale_fence_age():
    catalog = Catalog()
    await sweep(catalog, Vectors([row(1, "orphan", NOW - timedelta(hours=3))]), grace_seconds=7200)

    assert catalog.calls == [({("a", "orphan")}, 7200, True)]


async def test_only_a_sweep_that_deletes_removes_stale_fences():
    catalog = Catalog()
    await sweep(catalog, Vectors([row(1, "orphan")]), delete=False)

    assert [drop for _, _, drop in catalog.calls] == [False]


async def test_a_file_seen_again_after_being_forgotten_is_checked_again(monkeypatch):
    """Past ``REMEMBERED_FILES`` the oldest verdict goes: a second check, the same outcome."""
    monkeypatch.setattr(orphan_sweep, "REMEMBERED_FILES", 1)
    catalog = Catalog({"f": (OLD, False), "g": (OLD, False)})
    vectors = Vectors([row(1, "f", OLDER), row(2, "g", OLDER), row(3, "f", OLDER), row(4, "f"), row(5, "g")])

    _, summary = await sweep(catalog, vectors, page_size=1)

    assert sorted(vectors.deleted) == ["1", "2", "3"]
    assert summary["replaced_chunks"] == 3
    # The scan, then f, g and f again.
    assert vectors.metadata_reads == 4


async def test_other_partitions_are_not_read():
    vectors = Vectors([row(1, "orphan", partition="b")])

    _, summary = await sweep(Catalog(), vectors)

    assert summary["scanned_chunks"] == 0
    assert vectors.deleted == []


async def test_a_preview_reports_what_a_stale_fence_was_ignored_for_as_provisional():
    """The stale fence's holder may be committing: the removal would wait for it and see its row."""
    catalog = Catalog({"copying": (None, False, True), "f": (OLD, False, True)})
    vectors = Vectors([row(1, "orphan"), row(2, "copying"), row(3, "f", OLDER), row(4, "f")])

    events, summary = await sweep(catalog, vectors, delete=False, page_size=10)

    assert vectors.deleted == []
    assert chunk_ids(events, "sweep_orphan_chunks") == ["1"]
    assert chunk_ids(events, "sweep_replaced_chunks") == []
    assert sorted(chunk_ids(events, "sweep_provisional_chunks")) == ["2", "3"]
    assert (summary["orphan_chunks"], summary["replaced_chunks"], summary["provisional_chunks"]) == (1, 0, 2)


async def test_a_catalog_failure_stops_before_deleting_and_closes_the_scan():
    class Down(Catalog):
        async def get_sweep_states(self, keys, *, stale_fence_seconds, drop_stale_fences=False):
            raise RuntimeError("catalog down")

    vectors = Vectors([row(1, "orphan")])

    with pytest.raises(RuntimeError, match="catalog down"):
        await sweep(Down(), vectors)
    assert vectors.deleted == []
    assert vectors.closed == 1


@pytest.mark.parametrize(
    "options", [{"page_size": 0}, {"page_size": 1001}, {"grace_seconds": -1}, {"partition": "all"}, {"partition": ""}]
)
async def test_rejects_invalid_options(options):
    args = {"partition": "a", "page_size": 2, **options}
    with pytest.raises(ValueError):
        _ = [e async for e in sweep_partition(Catalog(), Vectors([]), "collection", now=NOW, **args)]


async def test_the_live_partitions_come_first_then_every_page_of_deleted_ones():
    from services.storage.orphan_sweep import partitions_to_sweep

    class Partitions:
        async def list_partitions(self):
            return [{"partition": "live-1"}, {"partition": "live-2"}]

    class Jobs:
        def __init__(self):
            self.calls = []

        async def list_deleted_partitions(self, *, after=None, limit=1000):
            self.calls.append(after)
            names = ["gone-1", "gone-2", "gone-3"]
            start = 0 if after is None else names.index(after) + 1
            return names[start : start + limit]

    jobs = Jobs()

    names = [name async for name in partitions_to_sweep(Partitions(), jobs, page_size=2)]

    assert names == ["live-1", "live-2", "gone-1", "gone-2", "gone-3"]
    assert jobs.calls == [None, "gone-2"]


class _Partitions:
    def __init__(self, *names):
        self.names = names

    async def list_partitions(self):
        return [{"partition": name} for name in self.names]


class _Jobs:
    def __init__(self, *deleted):
        self.deleted = list(deleted)

    async def list_deleted_partitions(self, *, after=None, limit=1000):
        return [] if after else self.deleted[:limit]


async def test_a_round_reports_every_live_and_deleted_partition_and_removes_nothing():
    from services.storage.orphan_sweep import OrphanSweeper

    old = datetime.now(UTC) - timedelta(days=1)
    catalog = Catalog({"f": (old, False), "copying": (None, False, True), "unverified": (old, False)})
    vectors = Vectors(
        [
            row(1, "f", old - timedelta(days=1)),
            row(2, "f", old),
            row(3, "orphan", old),
            row(4, "left", old, partition="gone"),
            row(5, "copying", old),
            row(6, "f", old + timedelta(hours=1)),
            row(7, "unverified", old - timedelta(days=1)),
        ]
    )
    sweeper = OrphanSweeper(catalog, _Partitions("a"), _Jobs("gone"), vectors, "collection")

    totals = await sweeper.run_once()

    assert totals == {
        "partitions": 2,
        "failed_partitions": 0,
        "orphan_chunks": 2,
        "replaced_chunks": 1,
        "provisional_chunks": 1,
        "newer_chunks": 1,
        "unverified_files": 1,
        "deleted_chunks": 0,
    }
    assert vectors.deleted == []


async def test_a_partition_that_fails_doesnt_stop_the_round():
    from services.storage.orphan_sweep import OrphanSweeper

    class Flaky(Vectors):
        async def iter_chunk_metadata(self, collection, *, partition, file_ids=None, batch_size=500):
            if partition == "broken":
                raise RuntimeError("milvus down")
                yield  # pragma: no cover - makes this an async generator
            async for page in super().iter_chunk_metadata(
                collection, partition=partition, file_ids=file_ids, batch_size=batch_size
            ):
                yield page

    old = datetime.now(UTC) - timedelta(days=1)
    vectors = Flaky([row(1, "orphan", old)])
    sweeper = OrphanSweeper(Catalog(), _Partitions("broken", "a"), _Jobs(), vectors, "collection")

    totals = await sweeper.run_once()

    assert totals == {
        "partitions": 2,
        "failed_partitions": 1,
        "orphan_chunks": 1,
        "replaced_chunks": 0,
        "provisional_chunks": 0,
        "newer_chunks": 0,
        "unverified_files": 0,
        "deleted_chunks": 0,
    }
    assert vectors.deleted == []


async def test_a_deployment_that_indexed_nothing_yet_has_no_failed_partition():
    from services.storage.orphan_sweep import OrphanSweeper

    vectors = Vectors([])
    vectors.collection = False

    totals = await OrphanSweeper(Catalog(), _Partitions("a"), _Jobs(), vectors, "collection").run_once()

    assert set(totals.values()) == {0}
    assert vectors.metadata_reads == 0


async def test_a_deleting_round_counts_what_it_removed_even_in_a_partition_that_then_fails(monkeypatch):
    from services.storage.orphan_sweep import OrphanSweeper

    class FailsAfterOnePage(Vectors):
        async def iter_chunk_metadata(self, collection, *, partition, file_ids=None, batch_size=500):
            async for page in super().iter_chunk_metadata(
                collection, partition=partition, file_ids=file_ids, batch_size=batch_size
            ):
                yield page
                if partition == "broken":
                    raise RuntimeError("milvus down")

    counted = []
    monkeypatch.setattr(orphan_sweep, "record_orphan_sweep_deleted_chunks", counted.append)
    old = datetime.now(UTC) - timedelta(days=1)
    vectors = FailsAfterOnePage([row(1, "orphan", old, partition="broken"), row(2, "orphan", old)])
    sweeper = OrphanSweeper(Catalog(), _Partitions("broken", "a"), _Jobs(), vectors, "collection", delete=True)

    totals = await sweeper.run_once()

    assert vectors.deleted == ["1", "2"]
    assert (totals["failed_partitions"], totals["orphan_chunks"], totals["deleted_chunks"]) == (1, 1, 2)
    assert counted == [1, 1]
