"""OriginalsCleaner: what it deletes, what it keeps, and that it raises only when asked."""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from core.utils import object_keys
from core.utils.exceptions import ObjectStoreError
from services.storage.fs_object_store import FsObjectStore
from services.storage.originals import OriginalsCleaner, markdown_sidecar_path, originals_cleaner_for


class FakeDocumentRepo:
    """Answers ``referenced_sources`` from a set, and records each call."""

    def __init__(self, referenced: set[str] | None = None, *, fail: bool = False) -> None:
        self.referenced = referenced or set()
        self.fail = fail
        self.calls: list[list[str]] = []

    async def referenced_sources(self, sources):
        batch = list(sources)
        self.calls.append(batch)
        if self.fail:
            raise ConnectionError("catalog down")
        return {source for source in batch if source in self.referenced}


@pytest.fixture
def data_dir(tmp_path) -> Path:
    path = tmp_path / "data"
    path.mkdir()
    return path


def upload(data_dir: Path, name: str, *, sidecar: bool = False) -> str:
    path = data_dir / name
    path.write_bytes(b"content")
    if sidecar:
        markdown_sidecar_path(path).write_text("# parsed")
    return str(path.resolve())


async def test_deletes_an_unreferenced_original_and_its_sidecar(data_dir):
    source = upload(data_dir, "1713700000000_a1b2_report.pdf", sidecar=True)
    cleaner = OriginalsCleaner(FakeDocumentRepo(), FsObjectStore(data_dir))
    assert await cleaner.delete_unreferenced([source]) == 1
    assert list(data_dir.iterdir()) == []


async def test_keeps_an_original_a_copy_still_references(data_dir):
    source = upload(data_dir, "1713700000000_a1b2_report.pdf", sidecar=True)
    cleaner = OriginalsCleaner(FakeDocumentRepo(referenced={source}), FsObjectStore(data_dir))
    assert await cleaner.delete_unreferenced([source]) == 0
    assert Path(source).exists() and markdown_sidecar_path(source).exists()


async def test_keeps_a_sidecar_a_row_references_while_its_original_goes(data_dir):
    source = upload(data_dir, "1713700000000_a1b2_report.pdf", sidecar=True)
    sidecar = str(markdown_sidecar_path(source))
    cleaner = OriginalsCleaner(FakeDocumentRepo(referenced={sidecar}), FsObjectStore(data_dir))
    assert await cleaner.delete_unreferenced([source]) == 1
    assert not Path(source).exists() and Path(sidecar).exists()


async def test_exact_targets_leave_the_sidecar(data_dir):
    source = upload(data_dir, "1713700000000_a1b2_report.pdf", sidecar=True)
    cleaner = OriginalsCleaner(FakeDocumentRepo(), FsObjectStore(data_dir))
    assert await cleaner.delete_unreferenced([source], with_sidecars=False) == 1
    assert not Path(source).exists() and markdown_sidecar_path(source).exists()


@pytest.mark.parametrize("with_sidecars", [True, False])
async def test_an_md_copy_stays_while_its_upload_is_referenced(data_dir, with_sidecars):
    source = upload(data_dir, "1713700000000_a1b2_report.pdf", sidecar=True)
    sidecar = str(markdown_sidecar_path(source))
    cleaner = OriginalsCleaner(FakeDocumentRepo(referenced={source}), FsObjectStore(data_dir))
    assert await cleaner.delete_unreferenced([sidecar], with_sidecars=with_sidecars) == 0
    assert Path(sidecar).exists()


async def test_a_markdown_upload_and_its_sidecar_both_go(data_dir):
    source = upload(data_dir, "1713700000000_a1b2_notes.md", sidecar=True)
    assert markdown_sidecar_path(source).name == "1713700000000_a1b2_notes.md.md"
    assert await OriginalsCleaner(FakeDocumentRepo(), FsObjectStore(data_dir)).delete_unreferenced([source]) == 1
    assert list(data_dir.iterdir()) == []


async def test_a_leftover_sidecar_goes_even_when_the_original_is_gone(data_dir):
    source = upload(data_dir, "1713700000000_a1b2_report.pdf", sidecar=True)
    Path(source).unlink()
    # The store doesn't tell a missing object from one it deleted: gone either way.
    assert await OriginalsCleaner(FakeDocumentRepo(), FsObjectStore(data_dir)).delete_unreferenced([source]) == 1
    assert list(data_dir.iterdir()) == []


async def test_a_missing_original_is_not_an_error(data_dir):
    cleaner = OriginalsCleaner(FakeDocumentRepo(), FsObjectStore(data_dir))
    assert await cleaner.delete_unreferenced([str(data_dir.resolve() / "gone.pdf")]) == 1


# --- objects the store wrote ------------------------------------------------------------


def _files(root: Path) -> list[str]:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())


async def test_an_original_goes_with_its_sidecar_metadata_and_directories(data_dir):
    store = FsObjectStore(data_dir)
    key = object_keys.original_key("docs", "report", object_keys.new_upload_id(), ".pdf")
    await store.put_bytes(key, b"%PDF")
    await store.put_bytes(object_keys.markdown_sidecar_key(key), b"# parsed")
    neighbour = object_keys.original_key("docs", "other", object_keys.new_upload_id(), ".pdf")
    await store.put_bytes(neighbour, b"%PDF")

    assert await OriginalsCleaner(FakeDocumentRepo(), store).delete_unreferenced([store.source_for(key)]) == 1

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


async def test_an_object_with_no_room_for_a_sidecar_goes_alone(memory_object_store):
    # uploads/{id} + ".md" would be another upload's key: never deleted as a sidecar.
    upload_id = object_keys.new_upload_id()
    key = object_keys.upload_key(upload_id)
    markdown_upload = object_keys.upload_key(upload_id, ".md")
    await memory_object_store.put_bytes(key, b"text")
    await memory_object_store.put_bytes(markdown_upload, b"# a markdown upload")

    assert await OriginalsCleaner(FakeDocumentRepo(), memory_object_store).delete_unreferenced([key]) == 1
    assert set(memory_object_store.objects) == {markdown_upload}


async def test_a_store_that_fails_keeps_the_originals_and_raises_nothing(memory_object_store):
    key = object_keys.original_key("docs", "report", object_keys.new_upload_id(), ".pdf")
    await memory_object_store.put_bytes(key, b"%PDF")

    async def failing(keys):
        raise ObjectStoreError("Could not delete 1 of 2 objects.", keys=[key])

    memory_object_store.delete_many = failing
    assert await OriginalsCleaner(FakeDocumentRepo(), memory_object_store).delete_unreferenced([key]) == 0
    assert key in memory_object_store.objects


# --- the data directory is a boundary ------------------------------------------------


async def test_never_deletes_outside_the_data_directory(data_dir, tmp_path):
    outside = tmp_path / "earlier_data_dir_upload.pdf"
    outside.write_bytes(b"content")
    cleaner = OriginalsCleaner(FakeDocumentRepo(), FsObjectStore(data_dir))
    assert await cleaner.delete_unreferenced([str(outside), str(data_dir)]) == 0
    assert outside.exists() and data_dir.is_dir()


async def test_a_symlinked_directory_cannot_lead_out_of_the_data_directory(data_dir, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.pdf").write_bytes(b"secret")
    (data_dir / "escape").symlink_to(outside, target_is_directory=True)
    cleaner = OriginalsCleaner(FakeDocumentRepo(), FsObjectStore(data_dir))
    assert await cleaner.delete_unreferenced([str(data_dir / "escape" / "secret.pdf")]) == 0
    assert (outside / "secret.pdf").exists()


async def test_a_symlink_loop_is_skipped_and_the_others_still_go(data_dir):
    loop = data_dir / "1_loop.pdf"
    loop.symlink_to(loop)
    free = upload(data_dir, "2_report.pdf")
    cleaner = OriginalsCleaner(FakeDocumentRepo(), FsObjectStore(data_dir))
    assert await cleaner.delete_unreferenced([str(loop), free]) == 1
    assert loop.is_symlink() and not Path(free).exists()


async def test_a_relative_data_directory_is_resolved(data_dir, monkeypatch):
    monkeypatch.chdir(data_dir.parent)
    source = upload(data_dir, "1713700000000_a1b2_report.pdf")
    assert await OriginalsCleaner(FakeDocumentRepo(), FsObjectStore("data")).delete_unreferenced([source]) == 1


# --- best effort ------------------------------------------------------------------------


async def test_a_failed_reference_check_keeps_the_whole_batch(data_dir):
    sources = [upload(data_dir, f"{i}_report.pdf") for i in range(3)]
    cleaner = OriginalsCleaner(FakeDocumentRepo(fail=True), FsObjectStore(data_dir))
    assert await cleaner.delete_unreferenced(sources) == 0
    assert all(Path(source).exists() for source in sources)


async def test_strict_raises_a_failed_check_once_the_batches_before_it_are_gone(data_dir):
    sources = [upload(data_dir, f"{i}_report.pdf") for i in range(3)]

    class DownAfterTheFirstBatch(FakeDocumentRepo):
        async def referenced_sources(self, sources):
            self.fail = bool(self.calls)
            return await super().referenced_sources(sources)

    cleaner = OriginalsCleaner(DownAfterTheFirstBatch(), FsObjectStore(data_dir), batch_size=2)
    with pytest.raises(ConnectionError):
        await cleaner.delete_unreferenced(sources, strict=True)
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
        assert await cleaner.delete_unreferenced([str(locked.resolve()), free]) == 1
    finally:
        locked_dir.chmod(0o700)
    assert locked.exists() and not Path(free).exists()


# --- batches -------------------------------------------------------------------------------


async def test_checks_references_in_batches_without_repeats_or_blanks(data_dir):
    sources = [upload(data_dir, f"{i}_report.pdf") for i in range(5)]
    repo = FakeDocumentRepo(referenced={sources[1]})
    cleaner = OriginalsCleaner(repo, FsObjectStore(data_dir), batch_size=2)
    deleted = await cleaner.delete_unreferenced([*sources, sources[0], None, ""])
    assert deleted == 4
    # Each batch is checked with its sidecars, in one query.
    assert repo.calls == [[*batch, *(f"{s}.md" for s in batch)] for batch in (sources[0:2], sources[2:4], sources[4:5])]
    assert [Path(s).exists() for s in sources] == [False, True, False, False, False]


async def test_nothing_to_delete_asks_nothing(data_dir):
    repo = FakeDocumentRepo()
    assert await OriginalsCleaner(repo, FsObjectStore(data_dir)).delete_unreferenced([None, ""]) == 0
    assert repo.calls == []


def test_batch_size_must_be_positive(data_dir):
    with pytest.raises(ValueError):
        OriginalsCleaner(FakeDocumentRepo(), FsObjectStore(data_dir), batch_size=0)


# --- source_of ------------------------------------------------------------------------------


class MetadataRepo(FakeDocumentRepo):
    def __init__(self, metadata=None, *, fail_read: bool = False):
        super().__init__()
        self.metadata = metadata
        self.fail_read = fail_read

    async def get_file_metadata(self, file_id, partition):
        if self.fail_read:
            raise ConnectionError("catalog down")
        return self.metadata


@pytest.mark.parametrize(
    ("repo", "expected"),
    [
        (MetadataRepo({"source": "/data/1_report.pdf", "filename": "report.pdf"}), "/data/1_report.pdf"),
        (MetadataRepo(None), None),
        (MetadataRepo({"filename": "report.pdf"}), None),
        (MetadataRepo({"source": ""}), None),
        (MetadataRepo({"source": 42}), None),
        (MetadataRepo(fail_read=True), None),
    ],
    ids=["source", "no-row", "no-source", "empty", "not-a-string", "read-fails"],
)
async def test_source_of(data_dir, repo, expected):
    assert await OriginalsCleaner(repo, FsObjectStore(data_dir)).source_of("f1", "docs") == expected


# --- sources_in_partition ---------------------------------------------------------------


class ListingRepo(FakeDocumentRepo):
    def __init__(self, sources=(), *, fail_read: bool = False):
        super().__init__()
        self.sources = list(sources)
        self.fail_read = fail_read

    async def list_partition_sources(self, partition):
        if self.fail_read:
            raise ConnectionError("catalog down")
        return list(self.sources)


async def test_sources_in_partition(data_dir):
    repo = ListingRepo(["/data/1_a.pdf", "/data/2_b.pdf"])
    assert await OriginalsCleaner(repo, FsObjectStore(data_dir)).sources_in_partition("docs") == [
        "/data/1_a.pdf",
        "/data/2_b.pdf",
    ]


async def test_sources_in_partition_that_cannot_be_read_are_none(data_dir):
    assert (
        await OriginalsCleaner(ListingRepo(fail_read=True), FsObjectStore(data_dir)).sources_in_partition("docs") == []
    )


async def test_sources_in_partition_on_a_connection_the_caller_holds(data_dir):
    repo = ListingRepo(fail_read=True)
    asked: list[str] = []

    async def on_held_connection(partition):
        asked.append(partition)
        return ["/data/1_a.pdf"]

    cleaner = OriginalsCleaner(repo, FsObjectStore(data_dir))
    assert await cleaner.sources_in_partition("docs", on_held_connection) == ["/data/1_a.pdf"]
    assert asked == ["docs"]


async def test_sources_on_a_held_connection_that_cannot_be_read_are_none(data_dir):
    async def failing(partition):
        raise ConnectionError("lock connection lost")

    assert await OriginalsCleaner(ListingRepo(), FsObjectStore(data_dir)).sources_in_partition("docs", failing) == []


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
