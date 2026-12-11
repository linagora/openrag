"""OriginalsCleaner: what it deletes, what it keeps, and that it raises only when asked."""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from core.utils import object_keys
from core.utils.exceptions import ObjectStoreError
from services.storage.fs_object_store import FsObjectStore
from services.storage.originals import OriginalsCleaner, originals_cleaner_for


def markdown_sidecar_path(source_path) -> Path:
    """Where a release before the object store wrote the ``SAVE_MARKDOWN`` copy of an upload."""
    return Path(f"{source_path}.md")


class FakeDocumentRepo:
    """Answers ``referenced_object_keys`` from a set of keys and sources, and records each call.

    A key in the set stands for a row naming it by ``object_key``; a source,
    for a row written before keys were recorded.
    """

    def __init__(self, referenced: set[str] | None = None, *, fail: bool = False) -> None:
        self.referenced = referenced or set()
        self.fail = fail
        self.calls: list[list[str]] = []

    async def referenced_object_keys(self, sources_by_key):
        self.calls.append(list(sources_by_key))
        if self.fail:
            raise ConnectionError("catalog down")
        return {
            key
            for key, sources in sources_by_key.items()
            if key in self.referenced or any(source in self.referenced for source in sources)
        }


@pytest.fixture
def data_dir(tmp_path) -> Path:
    path = tmp_path / "data"
    path.mkdir()
    return path


def upload(data_dir: Path, name: str, *, sidecar: bool = False) -> str:
    """A file stored before the object store; returns its path, a row's ``source``."""
    path = data_dir / name
    path.write_bytes(b"content")
    if sidecar:
        markdown_sidecar_path(path).write_text("# parsed")
    return str(path.resolve())


def key(source: str) -> str:
    """The ``legacy/`` key of a file ``upload`` stored."""
    return f"legacy/{Path(source).name}"


async def test_deletes_an_unreferenced_original_and_its_sidecar(data_dir):
    source = upload(data_dir, "1713700000000_a1b2_report.pdf", sidecar=True)
    cleaner = OriginalsCleaner(FakeDocumentRepo(), FsObjectStore(data_dir))
    assert await cleaner.delete_unreferenced([key(source)]) == 1
    assert list(data_dir.iterdir()) == []


async def test_keeps_an_original_a_copy_still_references(data_dir):
    source = upload(data_dir, "1713700000000_a1b2_report.pdf", sidecar=True)
    cleaner = OriginalsCleaner(FakeDocumentRepo(referenced={source}), FsObjectStore(data_dir))
    assert await cleaner.delete_unreferenced([key(source)]) == 0
    assert Path(source).exists() and markdown_sidecar_path(source).exists()


async def test_keeps_a_sidecar_a_row_references_while_its_original_goes(data_dir):
    source = upload(data_dir, "1713700000000_a1b2_report.pdf", sidecar=True)
    sidecar = str(markdown_sidecar_path(source))
    cleaner = OriginalsCleaner(FakeDocumentRepo(referenced={sidecar}), FsObjectStore(data_dir))
    assert await cleaner.delete_unreferenced([key(source)]) == 1
    assert not Path(source).exists() and Path(sidecar).exists()


async def test_exact_targets_leave_the_sidecar(data_dir):
    source = upload(data_dir, "1713700000000_a1b2_report.pdf", sidecar=True)
    cleaner = OriginalsCleaner(FakeDocumentRepo(), FsObjectStore(data_dir))
    assert await cleaner.delete_unreferenced([key(source)], with_sidecars=False) == 1
    assert not Path(source).exists() and markdown_sidecar_path(source).exists()


@pytest.mark.parametrize("with_sidecars", [True, False])
async def test_an_md_copy_stays_while_its_upload_is_referenced(data_dir, with_sidecars):
    source = upload(data_dir, "1713700000000_a1b2_report.pdf", sidecar=True)
    sidecar = str(markdown_sidecar_path(source))
    cleaner = OriginalsCleaner(FakeDocumentRepo(referenced={source}), FsObjectStore(data_dir))
    assert await cleaner.delete_unreferenced([key(sidecar)], with_sidecars=with_sidecars) == 0
    assert Path(sidecar).exists()


async def test_a_markdown_upload_and_its_sidecar_both_go(data_dir):
    source = upload(data_dir, "1713700000000_a1b2_notes.md", sidecar=True)
    assert markdown_sidecar_path(source).name == "1713700000000_a1b2_notes.md.md"
    assert await OriginalsCleaner(FakeDocumentRepo(), FsObjectStore(data_dir)).delete_unreferenced([key(source)]) == 1
    assert list(data_dir.iterdir()) == []


async def test_a_leftover_sidecar_goes_even_when_the_original_is_gone(data_dir):
    source = upload(data_dir, "1713700000000_a1b2_report.pdf", sidecar=True)
    Path(source).unlink()
    # The store doesn't tell a missing object from one it deleted: gone either way.
    assert await OriginalsCleaner(FakeDocumentRepo(), FsObjectStore(data_dir)).delete_unreferenced([key(source)]) == 1
    assert list(data_dir.iterdir()) == []


async def test_a_missing_original_is_not_an_error(data_dir):
    cleaner = OriginalsCleaner(FakeDocumentRepo(), FsObjectStore(data_dir))
    assert await cleaner.delete_unreferenced(["legacy/gone.pdf"]) == 1


# --- objects the store wrote ------------------------------------------------------------


def _files(root: Path) -> list[str]:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())


async def test_an_original_goes_with_its_sidecar_metadata_and_directories(data_dir):
    store = FsObjectStore(data_dir)
    original = object_keys.original_key("docs", "report", object_keys.new_upload_id(), ".pdf")
    await store.put_bytes(original, b"%PDF")
    await store.put_bytes(object_keys.markdown_sidecar_key(original), b"# parsed")
    neighbour = object_keys.original_key("docs", "other", object_keys.new_upload_id(), ".pdf")
    await store.put_bytes(neighbour, b"%PDF")

    assert await OriginalsCleaner(FakeDocumentRepo(), store).delete_unreferenced([original]) == 1

    # The store's hidden metadata files and the file's directory go too.
    left = _files(data_dir)
    assert left == sorted([neighbour, str(Path(neighbour).parent / f".{Path(neighbour).name}.meta")])


async def test_a_store_whose_sources_are_keys(memory_object_store):
    # As with S3: the row's source is the key itself.
    key = object_keys.original_key("docs", "report", object_keys.new_upload_id(), ".pdf")
    await memory_object_store.put_bytes(key, b"%PDF")
    await memory_object_store.put_bytes(f"{key}.md", b"# parsed")
    kept = object_keys.original_key("docs", "kept", object_keys.new_upload_id(), ".pdf")
    await memory_object_store.put_bytes(kept, b"%PDF")
    repo = FakeDocumentRepo(referenced={kept})

    deleted = await OriginalsCleaner(repo, memory_object_store).delete_unreferenced([key, kept])

    assert deleted == 1
    assert set(memory_object_store.objects) == {kept}
    assert repo.calls == [[key, kept, f"{key}.md", f"{kept}.md"]]


async def test_an_object_without_a_suffix_goes_with_its_sidecar(memory_object_store):
    # An index_url download of "https://host/notes": stored as {upload_id}.
    key = object_keys.original_key("docs", "notes", object_keys.new_upload_id())
    kept = object_keys.original_key("docs", "kept", object_keys.new_upload_id())
    for stored in (key, kept):
        await memory_object_store.put_bytes(stored, b"text")
        await memory_object_store.put_bytes(object_keys.markdown_sidecar_key(stored), b"# parsed")
    repo = FakeDocumentRepo(referenced={kept})

    assert await OriginalsCleaner(repo, memory_object_store).delete_unreferenced([key, kept]) == 1

    assert set(memory_object_store.objects) == {kept, f"{kept}.md"}


async def test_a_store_that_fails_keeps_the_originals_and_raises_nothing(memory_object_store):
    key = object_keys.original_key("docs", "report", object_keys.new_upload_id(), ".pdf")
    await memory_object_store.put_bytes(key, b"%PDF")

    async def failing(keys):
        raise ObjectStoreError("Could not delete 1 of 2 objects.", keys=[key])

    memory_object_store.delete_many = failing
    assert await OriginalsCleaner(FakeDocumentRepo(), memory_object_store).delete_unreferenced([key]) == 0
    assert key in memory_object_store.objects


# --- the data directory is a boundary ------------------------------------------------


async def test_never_deletes_what_no_key_names(data_dir, tmp_path):
    outside = tmp_path / "earlier_data_dir_upload.pdf"
    outside.write_bytes(b"content")
    repo = FakeDocumentRepo()
    cleaner = OriginalsCleaner(repo, FsObjectStore(data_dir))
    assert await cleaner.delete_unreferenced([str(outside), str(data_dir), "legacy/../x.pdf", "originals/x"]) == 0
    assert outside.exists() and data_dir.is_dir()
    assert repo.calls == []


async def test_a_symlinked_directory_cannot_lead_out_of_the_data_directory(data_dir, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.pdf").write_bytes(b"secret")
    (data_dir / "escape").symlink_to(outside, target_is_directory=True)
    cleaner = OriginalsCleaner(FakeDocumentRepo(), FsObjectStore(data_dir))
    assert await cleaner.delete_unreferenced(["legacy/escape/secret.pdf"]) == 0
    assert (outside / "secret.pdf").exists()


async def test_a_symlink_loop_is_skipped_and_the_others_still_go(data_dir):
    loop = data_dir / "1_loop.pdf"
    loop.symlink_to(loop)
    free = upload(data_dir, "2_report.pdf")
    cleaner = OriginalsCleaner(FakeDocumentRepo(), FsObjectStore(data_dir))
    assert await cleaner.delete_unreferenced(["legacy/1_loop.pdf", key(free)]) == 1
    assert loop.is_symlink() and not Path(free).exists()


async def test_a_relative_data_directory_is_resolved(data_dir, monkeypatch):
    monkeypatch.chdir(data_dir.parent)
    source = upload(data_dir, "1713700000000_a1b2_report.pdf")
    assert await OriginalsCleaner(FakeDocumentRepo(), FsObjectStore("data")).delete_unreferenced([key(source)]) == 1


# --- best effort ------------------------------------------------------------------------


async def test_a_failed_reference_check_keeps_the_whole_batch(data_dir):
    sources = [upload(data_dir, f"{i}_report.pdf") for i in range(3)]
    cleaner = OriginalsCleaner(FakeDocumentRepo(fail=True), FsObjectStore(data_dir))
    assert await cleaner.delete_unreferenced([key(source) for source in sources]) == 0
    assert all(Path(source).exists() for source in sources)


async def test_strict_raises_a_failed_check_once_the_batches_before_it_are_gone(data_dir):
    sources = [upload(data_dir, f"{i}_report.pdf") for i in range(3)]

    class DownAfterTheFirstBatch(FakeDocumentRepo):
        async def referenced_object_keys(self, sources_by_key):
            self.fail = bool(self.calls)
            return await super().referenced_object_keys(sources_by_key)

    cleaner = OriginalsCleaner(DownAfterTheFirstBatch(), FsObjectStore(data_dir), batch_size=2)
    with pytest.raises(ConnectionError):
        await cleaner.delete_unreferenced([key(source) for source in sources], strict=True)
    assert [Path(source).exists() for source in sources] == [False, False, True]


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
async def test_a_file_that_cannot_be_deleted_does_not_stop_the_others(data_dir):
    locked_dir = data_dir / "locked"
    locked_dir.mkdir()
    locked = locked_dir / "1_report.pdf"
    locked.write_bytes(b"x")
    free = upload(data_dir, "2_report.pdf")
    locked_dir.chmod(0o500)
    try:
        cleaner = OriginalsCleaner(FakeDocumentRepo(), FsObjectStore(data_dir))
        assert await cleaner.delete_unreferenced(["legacy/locked/1_report.pdf", key(free)]) == 1
    finally:
        locked_dir.chmod(0o700)
    assert locked.exists() and not Path(free).exists()


# --- batches -------------------------------------------------------------------------------


async def test_checks_references_in_batches_without_repeats_or_blanks(data_dir):
    sources = [upload(data_dir, f"{i}_report.pdf") for i in range(5)]
    repo = FakeDocumentRepo(referenced={sources[1]})
    cleaner = OriginalsCleaner(repo, FsObjectStore(data_dir), batch_size=2)
    keys = [key(source) for source in sources]
    deleted = await cleaner.delete_unreferenced([*keys, keys[0], None, ""])
    assert deleted == 4
    # Each batch is checked with its sidecars, in one query.
    assert repo.calls == [[*batch, *(f"{k}.md" for k in batch)] for batch in (keys[0:2], keys[2:4], keys[4:5])]
    assert [Path(s).exists() for s in sources] == [False, True, False, False, False]


async def test_nothing_to_delete_asks_nothing(data_dir):
    repo = FakeDocumentRepo()
    assert await OriginalsCleaner(repo, FsObjectStore(data_dir)).delete_unreferenced([None, ""]) == 0
    assert repo.calls == []


def test_batch_size_must_be_positive(data_dir):
    with pytest.raises(ValueError):
        OriginalsCleaner(FakeDocumentRepo(), FsObjectStore(data_dir), batch_size=0)


# --- original_of ----------------------------------------------------------------------------


class MetadataRepo(FakeDocumentRepo):
    def __init__(self, metadata=None, *, fail_read: bool = False):
        super().__init__()
        self.metadata = metadata
        self.fail_read = fail_read

    async def get_file_metadata(self, file_id, partition):
        if self.fail_read:
            raise ConnectionError("catalog down")
        return self.metadata


KEY = "originals/ZG9jcw/ZjE/0123456789abcdef0123456789abcdef.pdf"


@pytest.mark.parametrize(
    ("metadata", "expected"),
    [
        # The row's key, wherever its source points (a moved volume).
        ({"object_key": KEY, "source": "/old/mount/x.pdf"}, KEY),
        # A row written before keys were recorded: its source, read as a key.
        ({"source": "{data_dir}/1_report.pdf", "filename": "report.pdf"}, "legacy/1_report.pdf"),
        (None, None),
        ({"filename": "report.pdf"}, None),
        ({"source": ""}, None),
        ({"source": 42}, None),
        ({"source": "/elsewhere/1_report.pdf"}, None),
        ({"object_key": "../x"}, None),
        # Another file's original (partition "docs", file "f2") is not this file's to delete.
        ({"object_key": "originals/ZG9jcw/ZjI/0123456789abcdef0123456789abcdef.pdf"}, None),
    ],
    ids=["key", "source", "no-row", "nothing", "empty", "not-a-string", "outside", "invalid-key", "other-file"],
)
async def test_original_of(data_dir, metadata, expected):
    if metadata and isinstance(metadata.get("source"), str):
        metadata = {**metadata, "source": metadata["source"].format(data_dir=data_dir.resolve())}
    cleaner = OriginalsCleaner(MetadataRepo(metadata), FsObjectStore(data_dir))
    assert await cleaner.original_of("f1", "docs") == expected


async def test_original_of_a_row_that_cannot_be_read_is_none(data_dir):
    cleaner = OriginalsCleaner(MetadataRepo(fail_read=True), FsObjectStore(data_dir))
    assert await cleaner.original_of("f1", "docs") is None


# --- originals_in_partition -------------------------------------------------------------


class ListingRepo(FakeDocumentRepo):
    def __init__(self, rows=(), *, fail_read: bool = False):
        super().__init__()
        self.rows = list(rows)
        self.fail_read = fail_read

    async def list_partition_originals(self, partition):
        if self.fail_read:
            raise ConnectionError("catalog down")
        return list(self.rows)


async def test_originals_in_partition(data_dir):
    rows = [
        {"object_key": KEY, "source": "/old/mount/x.pdf"},
        {"object_key": None, "source": f"{data_dir.resolve()}/2_b.pdf"},
        # A copy made before copies got their own object: the same key.
        {"object_key": KEY, "source": f"{data_dir.resolve()}/x.pdf"},
        {"object_key": None, "source": "/elsewhere/3_c.pdf"},
    ]
    cleaner = OriginalsCleaner(ListingRepo(rows), FsObjectStore(data_dir))
    assert await cleaner.originals_in_partition("docs") == [KEY, "legacy/2_b.pdf"]


async def test_originals_in_partition_that_cannot_be_read_are_none(data_dir):
    cleaner = OriginalsCleaner(ListingRepo(fail_read=True), FsObjectStore(data_dir))
    assert await cleaner.originals_in_partition("docs") == []


async def test_originals_in_partition_on_a_connection_the_caller_holds(data_dir):
    repo = ListingRepo(fail_read=True)
    asked: list[str] = []

    async def on_held_connection(partition):
        asked.append(partition)
        return [{"object_key": KEY, "source": None}]

    cleaner = OriginalsCleaner(repo, FsObjectStore(data_dir))
    assert await cleaner.originals_in_partition("docs", on_held_connection) == [KEY]
    assert asked == ["docs"]


async def test_originals_on_a_held_connection_that_cannot_be_read_are_none(data_dir):
    async def failing(partition):
        raise ConnectionError("lock connection lost")

    cleaner = OriginalsCleaner(ListingRepo(), FsObjectStore(data_dir))
    assert await cleaner.originals_in_partition("docs", failing) == []


# --- originals_cleaner_for ----------------------------------------------------------------


@pytest.mark.parametrize("file_fences", ["ray", "postgres"])
def test_a_cleaner_only_with_postgres_fences(data_dir, file_fences):
    settings = SimpleNamespace(
        loader=SimpleNamespace(file_fences=file_fences), paths=SimpleNamespace(data_dir=data_dir)
    )
    repo = FakeDocumentRepo()
    store = FsObjectStore(data_dir)
    cleaner = originals_cleaner_for(settings, repo, store)
    if file_fences == "ray":
        assert cleaner is None
    else:
        assert cleaner._store is store and cleaner._document_repo is repo


def _named_by_its_old_path_too(store, monkeypatch, data_dir="/data"):
    """``store`` names each object by its key or by the data_dir path it was copied from, as S3 does."""
    by_key = store.key_for_source
    monkeypatch.setattr(store, "sources_for", lambda key: [key, str(object_keys.path_for_key(key, data_dir))])
    monkeypatch.setattr(
        store,
        "key_for_source",
        lambda source: object_keys.key_for_path(source, data_dir) if source.startswith(data_dir) else by_key(source),
    )


async def test_keeps_an_object_a_row_names_by_another_of_its_sources(memory_object_store, monkeypatch):
    store = memory_object_store
    _named_by_its_old_path_too(store, monkeypatch)
    key = object_keys.legacy_key("1713700000000_a1b2_report.pdf")
    sidecar = object_keys.markdown_sidecar_key(key)
    await store.put_bytes(key, b"x")
    await store.put_bytes(sidecar, b"# parsed")
    old_path = "/data/1713700000000_a1b2_report.pdf"

    kept = OriginalsCleaner(FakeDocumentRepo(referenced={old_path}), store)
    assert await kept.delete_unreferenced([key]) == 0
    assert await store.exists(key) and await store.exists(sidecar)

    # Its .md copy too: a row names the copy by its old path.
    only_original = OriginalsCleaner(FakeDocumentRepo(referenced={f"{old_path}.md"}), store)
    assert await only_original.delete_unreferenced([key]) == 1
    assert not await store.exists(key) and await store.exists(sidecar)
