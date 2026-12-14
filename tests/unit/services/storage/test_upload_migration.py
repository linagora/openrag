"""copy_uploads: the files under data_dir copied into a bucket, under the keys the S3 store reads for each row.

Against a real S3 server, as ``test_s3_object_store.py`` (its fixtures, and its
skip unless ``REQUIRE_S3_TESTS`` is set). What matters is that the S3 store,
given the same ``data_dir``, reads each row's file afterwards: the test reads it
back through the store's own mapping (``key_of``), never through a key it
builds.
"""

from __future__ import annotations

import time
from contextlib import asynccontextmanager

import pytest
from core.ports.object_store import ObjectStore
from core.utils import object_keys as keys
from core.utils.exceptions import ObjectStoreUnavailableError
from services.storage.fs_object_store import FsObjectStore
from services.storage.orphan_originals import scan_orphan_originals
from services.storage.s3_object_store import S3ObjectStore
from services.storage.upload_migration import copy_uploads
from test_s3_object_store import bucket, make_store, s3_client, s3_session  # noqa: F401 - fixtures

# botocore signs with datetime.utcnow().
pytestmark = pytest.mark.filterwarnings("ignore:datetime.datetime.utcnow:DeprecationWarning")

LEGACY_NAME = "1713700000000_a1b2_report.pdf"


class Catalog:
    """The file rows, listed a page at a time as ``DocumentRepository.list_file_locators`` lists them."""

    def __init__(self, rows: list[dict[str, str | None]]) -> None:
        self.rows = sorted(rows, key=lambda row: (row["file_id"], row["partition"]))
        self.pages = 0

    async def list_page(self, after, limit):
        self.pages += 1
        rows = [row for row in self.rows if after is None or (row["file_id"], row["partition"]) > after]
        return rows[:limit]


def row(file_id: str, *, source: str | None, object_key: str | None = None, partition: str = "p") -> dict:
    return {"file_id": file_id, "partition": partition, "object_key": object_key, "source": source}


@pytest.fixture
def data_dir(tmp_path):
    # make_store gives the S3 store tmp_path / "data" as the root of older rows' paths.
    path = tmp_path / "data"
    path.mkdir()
    return path


@pytest.fixture
def target(s3_session, bucket, tmp_path):  # noqa: F811 - fixtures
    store = make_store(s3_session, bucket, tmp_path)
    yield store
    store.close()


@pytest.fixture
async def corpus(data_dir):
    """A data_dir and catalog as a deployment on the filesystem store leaves them."""
    fs = FsObjectStore(data_dir)
    original = keys.original_key("p", "new", keys.new_upload_id(), ".pdf")
    await fs.put_bytes(original, b"new layout", {"filename": "rapport été.pdf"})
    await fs.put_bytes(keys.markdown_sidecar_key(original), b"# new layout")
    (data_dir / LEGACY_NAME).write_bytes(b"stored before the object store")
    (data_dir / f"{LEGACY_NAME}.md").write_bytes(b"# its markdown")
    (data_dir / "nested").mkdir()
    (data_dir / "nested" / "notes.txt").write_bytes(b"in a subdirectory")
    legacy = str(data_dir / LEGACY_NAME)
    rows = [
        row("new", source=fs.source_for(original), object_key=original),
        row("old", source=legacy),
        # A copy made before copies got their own object names its source's.
        row("old-copy", source=legacy, partition="q"),
        row("nested", source=str(data_dir / "nested" / "notes.txt")),
        # An index_url download once kept under /tmp, and a file of an earlier DATA_DIR.
        row("url", source="/tmp/index_url_download.pdf"),
        row("moved", source="/srv/old-data/1713700000001_beef_x.pdf"),
        # An originals/ key built for another file names nothing.
        row("forged", source=None, object_key=original, partition="other"),
        row("bare", source=None),
        # SAVE_UPLOADED_FILES=false: deleted once indexed.
        row("transient", source=None, object_key=keys.upload_key(keys.new_upload_id(), ".pdf")),
        row("gone", source=str(data_dir / "1713700000002_cafe_gone.pdf")),
    ]
    return fs, original, Catalog(rows)


async def run(catalog: Catalog, source: FsObjectStore, target: S3ObjectStore, **kwargs) -> list[dict]:
    return [event async for event in copy_uploads(catalog.list_page, source, target, page_size=3, **kwargs)]


async def read(store: ObjectStore, key: str) -> bytes:
    async with store.open_stream(key) as stream:
        return b"".join([chunk async for chunk in stream])


async def test_each_row_reads_its_file_from_the_bucket_afterwards(corpus, target):
    fs, original, catalog = corpus

    events = await run(catalog, fs, target)

    for entry in catalog.rows:
        key = target.key_of(entry, partition=entry["partition"], file_id=entry["file_id"])
        if entry["file_id"] in {"new", "old", "old-copy", "nested"}:
            assert await read(target, key) == await read(fs, key), entry["file_id"]
    # The new layout keeps its key, a file directly under data_dir goes under legacy/.
    assert target.key_of(row("old", source=str(fs.root / LEGACY_NAME))) == keys.legacy_key(LEGACY_NAME)
    assert target.key_of(row("nested", source=str(fs.root / "nested" / "notes.txt"))) == keys.legacy_key(
        "nested/notes.txt"
    )
    assert (await target.stat(original)).metadata == {"filename": "rapport été.pdf"}
    # The markdown copies go along.
    assert await read(target, keys.markdown_sidecar_key(original)) == b"# new layout"
    assert await read(target, keys.legacy_key(f"{LEGACY_NAME}.md")) == b"# its markdown"

    copied = sorted(event["key"] for event in events if event["type"] == "copied")
    assert copied == sorted(
        [
            original,
            keys.markdown_sidecar_key(original),
            keys.legacy_key(LEGACY_NAME),
            keys.legacy_key(f"{LEGACY_NAME}.md"),
            keys.legacy_key("nested/notes.txt"),
        ]
    )
    reported = {(e["file_id"], e["reason"]) for e in events if e["type"] == "no_object"}
    assert reported == {
        ("url", "outside_data_dir"),
        ("moved", "outside_data_dir"),
        ("forged", "invalid_object_key"),
        ("bare", "no_source"),
    }
    assert [(e["file_id"], e["key"]) for e in events if e["type"] == "missing"] == [
        ("gone", keys.legacy_key("1713700000002_cafe_gone.pdf"))
    ]
    summary = events[-1]
    assert summary | {"copied_bytes": None} == {
        "type": "summary",
        "store": f"s3://{target.bucket}",
        "data_dir": str(fs.root),
        "dry_run": False,
        "rows": 10,
        "objects": 5,
        "copied": 5,
        "copied_bytes": None,
        "present": 0,
        "differs": 0,
        "missing": 1,
        "not_kept": 1,
        "no_object": 4,
        "errors": 0,
    }
    # Listed a page at a time, up to the empty page that ends it.
    assert catalog.pages == 5


async def test_the_markdown_copy_of_an_upload_not_kept_is_copied(data_dir, target):
    # SAVE_UPLOADED_FILES=false with SAVE_MARKDOWN=true: the upload is deleted once indexed, its markdown copy stays.
    fs = FsObjectStore(data_dir)
    upload = keys.upload_key(keys.new_upload_id(), ".pdf")
    await fs.put_bytes(keys.markdown_sidecar_key(upload), b"# kept for debugging")
    catalog = Catalog([row("transient", source=None, object_key=upload)])

    events = await run(catalog, fs, target)

    assert await read(target, keys.markdown_sidecar_key(upload)) == b"# kept for debugging"
    assert [e["key"] for e in events if e["type"] == "copied"] == [keys.markdown_sidecar_key(upload)]
    assert events[-1]["not_kept"] == 1
    assert events[-1]["missing"] == 0


async def test_a_dry_run_writes_nothing(corpus, target):
    fs, original, catalog = corpus

    events = await run(catalog, fs, target, dry_run=True)

    assert len([event for event in events if event["type"] == "would_copy"]) == 5
    assert events[-1]["copied"] == 0 and events[-1]["dry_run"] is True
    assert not [listed async for listed in target.list_objects(keys.ORIGINALS)]
    assert not [listed async for listed in target.list_objects(keys.LEGACY)]


async def test_a_second_run_copies_nothing_again(corpus, target):
    fs, _, catalog = corpus
    await run(catalog, fs, target)

    events = await run(catalog, fs, target)

    assert not [event for event in events if event["type"] in {"copied", "error"}]
    assert (events[-1]["present"], events[-1]["copied"]) == (5, 0)


async def test_a_run_stopped_midway_completes_the_rest(corpus, target):
    fs, original, catalog = corpus
    await target.put_bytes(original, b"new layout", {"filename": "rapport été.pdf"})

    events = await run(catalog, fs, target)

    assert (events[-1]["present"], events[-1]["copied"]) == (1, 4)


async def test_an_object_of_another_size_in_the_bucket_is_reported_and_kept(corpus, target):
    fs, _, catalog = corpus
    sidecar = keys.legacy_key(f"{LEGACY_NAME}.md")
    # A worker that parsed the file again after the switch wrote its own markdown.
    await target.put_bytes(sidecar, b"# a newer parse, longer")

    events = await run(catalog, fs, target)

    assert [e for e in events if e["type"] == "differs"] == [
        {
            "type": "differs",
            "key": sidecar,
            "partition": "p",
            "file_id": "old",
            "bytes": len(b"# its markdown"),
            "bucket_bytes": 23,
        }
    ]
    assert await read(target, sidecar) == b"# a newer parse, longer"


@pytest.mark.parametrize(
    ("written", "outcome"), [(b"# a newer parse, longer", "differs"), (b"# IT5 markdown", "present")]
)
async def test_an_object_written_after_the_check_is_never_replaced(data_dir, target, monkeypatch, written, outcome):
    fs = FsObjectStore(data_dir)
    (data_dir / LEGACY_NAME).write_bytes(b"# its markdown")
    key = keys.legacy_key(LEGACY_NAME)
    real_open = fs.open_stream

    @asynccontextmanager
    async def a_worker_writes_first(opened):
        await target.put_bytes(opened, written)
        async with real_open(opened) as stream:
            yield stream

    monkeypatch.setattr(fs, "open_stream", a_worker_writes_first)
    events = await run(Catalog([row("old", source=str(data_dir / LEGACY_NAME))]), fs, target)

    assert await read(target, key) == written
    assert (events[-1][outcome], events[-1]["copied"], events[-1]["errors"]) == (1, 0, 0)


@pytest.mark.parametrize(("present", "gone"), [("a", "b"), ("b", "a")])
async def test_a_missing_upload_named_like_a_markdown_copy_is_reported_in_any_order(data_dir, target, present, gone):
    # "notes.md" is also where the markdown copy of "notes" would be: looking for that copy doesn't settle its row.
    (data_dir / "notes").write_bytes(b"an upload without a suffix")
    catalog = Catalog(
        [row(present, source=str(data_dir / "notes")), row(gone, source=str(data_dir / "notes.md"))],
    )

    events = await run(catalog, FsObjectStore(data_dir), target)

    missing = [(event["key"], event["file_id"]) for event in events if event["type"] == "missing"]
    assert missing == [(keys.legacy_key("notes.md"), gone)]
    assert (events[-1]["copied"], events[-1]["missing"]) == (1, 1)


async def test_with_uploads_not_kept_an_older_upload_that_is_gone_is_only_counted(corpus, target):
    # SAVE_UPLOADED_FILES=false: before the object store, such an upload was stored directly under data_dir.
    fs, _, catalog = corpus
    catalog.rows.append(
        row("zlost", source=None, object_key=keys.original_key("p", "zlost", keys.new_upload_id(), ".pdf"))
    )

    events = await run(catalog, fs, target, uploads_kept=False)

    assert events[-1]["not_kept"] == 2
    # One under originals/ was meant to stay: it is still missing.
    assert [e["file_id"] for e in events if e["type"] == "missing"] == ["zlost"]


@pytest.mark.parametrize("uploads_kept", [True, False])
async def test_a_file_uploaded_since_the_switch_is_present(data_dir, target, uploads_kept):
    # Run again after the switch: that file is in the bucket only.
    original = keys.original_key("p", "new", keys.new_upload_id(), ".pdf")
    await target.put_bytes(original, b"uploaded to the bucket")
    catalog = Catalog([row("new", source=original, object_key=original)])

    events = await run(catalog, FsObjectStore(data_dir), target, uploads_kept=uploads_kept)

    assert len(events) == 1
    assert (events[0]["present"], events[0]["missing"]) == (1, 0)


async def test_the_copy_of_a_file_deleted_since_is_found_by_the_orphan_script(corpus, target):
    # As upgrading.md asks after the switch: the migration itself never deletes in the bucket.
    fs, original, catalog = corpus
    await run(catalog, fs, target)
    old = keys.legacy_key(LEGACY_NAME)
    catalog.rows = [entry for entry in catalog.rows if entry["file_id"] not in {"old", "old-copy"}]
    await fs.delete_many([old, keys.markdown_sidecar_key(old)])

    assert (await run(catalog, fs, target))[-1]["missing"] == 1
    assert await target.exists(old)

    class Documents:
        async def referenced_object_keys(self, sources):
            named = {entry["source"] for entry in catalog.rows} | {entry["object_key"] for entry in catalog.rows}
            return {key for key, names in sources.items() if key in named or named & set(names)}

    scan = scan_orphan_originals(Documents(), target, min_age_seconds=3600, now=time.time() + 7200)
    orphans = {event["key"] async for event in scan if event["type"] == "orphan"}
    assert orphans == {old, keys.markdown_sidecar_key(old)}


async def test_a_symlink_leaving_data_dir_is_a_row_with_no_object(data_dir, target, tmp_path):
    (tmp_path / "elsewhere.pdf").write_bytes(b"outside")
    (data_dir / LEGACY_NAME).symlink_to(tmp_path / "elsewhere.pdf")
    catalog = Catalog([row("linked", source=str(data_dir / LEGACY_NAME))])

    events = await run(catalog, FsObjectStore(data_dir), target)

    key = keys.legacy_key(LEGACY_NAME)
    assert events[:-1] == [
        {
            "type": "no_object",
            "reason": "symlink_outside_data_dir",
            "key": key,
            "partition": "p",
            "file_id": "linked",
        }
    ]
    assert (events[-1]["no_object"], events[-1]["errors"]) == (1, 0)
    assert not await target.exists(key)


async def test_a_file_changed_while_copied_is_not_kept(corpus, target, monkeypatch):
    fs, original, catalog = corpus
    real_stat = fs.stat

    async def stale_stat(key):
        info = await real_stat(key)
        return type(info)(key=info.key, size=info.size + 1, sha256=info.sha256, metadata=info.metadata)

    async def never(key):
        raise AssertionError("the migration deletes nothing in the bucket")

    monkeypatch.setattr(fs, "stat", stale_stat)
    monkeypatch.setattr(target, "delete", never)
    events = await run(catalog, fs, target)

    assert events[-1]["errors"] == 5
    assert {e["file_id"] for e in events if e["type"] == "error"} == {"new", "old", "nested"}
    assert not await target.exists(original)


async def test_a_file_that_is_not_the_one_stored_is_not_copied(data_dir, target):
    # Same size, other bytes: only the SHA-256 stored with the file tells.
    fs = FsObjectStore(data_dir)
    original = keys.original_key("p", "new", keys.new_upload_id(), ".pdf")
    await fs.put_bytes(original, b"as uploaded")
    (data_dir / original).write_bytes(b"AS UPLOADED")

    events = await run(Catalog([row("new", source=None, object_key=original)]), fs, target)

    assert events[-1]["errors"] == 1
    assert not await target.exists(original)


async def test_an_outage_stops_the_run(corpus, target, monkeypatch):
    fs, _, catalog = corpus

    async def unavailable(key):
        raise ObjectStoreUnavailableError("down", key=key)

    monkeypatch.setattr(target, "stat", unavailable)
    with pytest.raises(ObjectStoreUnavailableError):
        await run(catalog, fs, target)
