"""The filesystem ObjectStore: the conformance suite, then what only the filesystem does."""

import asyncio
import errno
import hashlib
import os
import threading
from pathlib import Path

import anyio
import pytest
from core.utils import cancellation
from core.utils import object_keys as keys
from core.utils.exceptions import InvalidObjectKeyError, ObjectNotFoundError, ObjectStoreError
from object_store_conformance import ObjectStoreConformance, StreamFailed, failing, original, read_all
from services.storage import fs_object_store
from services.storage.fs_object_store import FsObjectStore


class TestFsObjectStore(ObjectStoreConformance):
    LOCAL_COPY_IS_STORED_FILE = True

    @pytest.fixture
    def store(self, tmp_path):
        return FsObjectStore(tmp_path / "data")


@pytest.fixture
def root(tmp_path) -> Path:
    return tmp_path / "data"


@pytest.fixture
def store(root) -> FsObjectStore:
    return FsObjectStore(root)


def stray_files(root: Path) -> list[str]:
    """Temporary files the store left behind."""
    return sorted(str(p.relative_to(root)) for p in root.rglob(".part-*"))


def files_under(root: Path) -> list[str]:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())


class Gate:
    """Holds a call in its thread until released, and records what it returned.

    A gate that times out fails the call rather than letting it through, and
    ``make_gate`` fails the test.
    """

    def __init__(self, func):
        self.func = func
        self.entered = threading.Event()
        self.release = threading.Event()
        self.done = threading.Event()
        self.timed_out = False
        self.result = None

    def __call__(self, *args):
        self.entered.set()
        try:
            if not self.release.wait(timeout=30):
                self.timed_out = True
                raise TimeoutError("The test never released the gate.")
            self.result = self.func(*args)
            return self.result
        finally:
            self.done.set()


@pytest.fixture
def make_gate():
    """Makes gates, and releases them all when the test ends, so none holds a thread past it."""
    gates: list[Gate] = []

    def make(func) -> Gate:
        gates.append(Gate(func))
        return gates[-1]

    yield make
    for gate in gates:
        gate.release.set()
    assert not any(gate.timed_out for gate in gates), "A gate timed out before its test released it."


class RecordingFile:
    """A file whose reads and writes record whether they run on the event loop."""

    def __init__(self, file, record):
        self._file = file
        self._record = record

    def read(self, *args):
        self._record("read")
        return self._file.read(*args)

    def write(self, *args):
        self._record("write")
        return self._file.write(*args)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._file.close()

    def __getattr__(self, name):
        return getattr(self._file, name)


def failing_replace(monkeypatch, fails):
    """Make ``os.replace`` raise for the first call ``fails(src, dst)`` picks."""
    real_replace = fs_object_store.os.replace
    failed = []

    def replace(src, dst):
        if not failed and fails(Path(src), Path(dst)):
            failed.append((src, dst))
            raise OSError(5, "Input/output error")
        return real_replace(src, dst)

    monkeypatch.setattr(fs_object_store.os, "replace", replace)
    return failed


# --- where objects land -------------------------------------------------------------


async def test_an_original_lands_under_its_key(store, root):
    key = keys.original_key("docs", "report", keys.new_upload_id(), ".pdf")
    await store.put_bytes(key, b"%PDF", {"filename": "report.pdf"})
    path = root.joinpath(*key.split("/"))
    assert path.read_bytes() == b"%PDF"
    sidecars = [p.name for p in path.parent.iterdir() if p != path]
    assert sidecars == [f".{path.name}.meta"]


async def test_upload_and_tmp_keys_land_under_their_prefix(store, root):
    upload = keys.upload_key(keys.new_upload_id(), ".docx")
    tmp = keys.tmp_key(".txt")
    await store.put_bytes(upload, b"u")
    await store.put_bytes(tmp, b"t")
    assert (root / upload).read_bytes() == b"u"
    assert (root / tmp).read_bytes() == b"t"


async def test_a_legacy_key_is_the_file_already_in_data_dir(store, root):
    root.mkdir()
    legacy = root / "1713700000000_a1b2_report.pdf"
    legacy.write_bytes(b"%PDF legacy")
    key = keys.legacy_key_for_source(str(legacy), str(root))
    assert key == "legacy/1713700000000_a1b2_report.pdf"
    assert await read_all(store, key) == b"%PDF legacy"
    info = await store.stat(key)
    # The store didn't write it: no SHA-256, no metadata.
    assert (info.size, info.sha256, dict(info.metadata)) == (11, None, {})
    async with store.local_copy(key) as path:
        assert path == legacy
    await store.delete(key)
    assert not legacy.exists()


async def test_local_copy_yields_the_stored_file_itself(store, root):
    key = original(".pdf")
    await store.put_bytes(key, b"%PDF")
    async with store.local_copy(key) as path:
        assert path == root.joinpath(*key.split("/"))
    assert path.exists()


async def test_a_copy_of_a_legacy_file_gets_a_sha256(store, root):
    root.mkdir()
    (root / "1713700000000_a1b2_report.pdf").write_bytes(b"%PDF old")
    copy = await store.copy("legacy/1713700000000_a1b2_report.pdf", original())
    assert copy.sha256 == hashlib.sha256(b"%PDF old").hexdigest()
    assert (await store.stat(copy.key)).sha256 == copy.sha256


async def test_the_root_is_created_on_the_first_write_only(root):
    store = FsObjectStore(root)
    assert not root.exists()
    assert not await store.exists(original())
    assert not root.exists()
    await store.put_bytes(original(), b"x")
    assert root.is_dir()


def test_a_relative_root_is_resolved(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert FsObjectStore("../data").root == (tmp_path.parent / "data").resolve()


# --- sources ------------------------------------------------------------------------------


async def test_the_source_of_a_key_is_the_path_of_its_file(store, root):
    key = original(".pdf")
    await store.put_bytes(key, b"%PDF")
    source = store.source_for(key)
    assert source == str(root.resolve().joinpath(*key.split("/")))
    assert Path(source).read_bytes() == b"%PDF"
    assert store.source_for(keys.markdown_sidecar_key(key)) == source + ".md"


async def test_an_upload_recorded_before_the_store_is_read_by_its_source(store, root):
    # What the upload routes recorded: the resolved path of the file in data_dir.
    root.mkdir()
    legacy = root.resolve() / "1713700000000_a1b2_report.pdf"
    legacy.write_bytes(b"%PDF legacy")
    key = store.key_for_source(str(legacy))
    assert key == "legacy/1713700000000_a1b2_report.pdf"
    assert store.source_for(key) == str(legacy)
    assert await read_all(store, key) == b"%PDF legacy"


async def test_a_relative_source_from_before_data_dir_was_resolved_is_read_against_the_working_directory(
    tmp_path, monkeypatch
):
    # Up to v1.1.7 the upload routes recorded ``source`` as DATA_DIR joined to
    # the name, unresolved: "../data/<name>" with the default DATA_DIR, read
    # from the API's working directory (/app/openrag).
    (tmp_path / "app" / "openrag").mkdir(parents=True)
    data = tmp_path / "app" / "data"
    data.mkdir()
    (data / "1700000000000_ab12_report.pdf").write_bytes(b"%PDF old")
    monkeypatch.chdir(tmp_path / "app" / "openrag")
    store = FsObjectStore("../data")

    key = store.key_for_source("../data/1700000000000_ab12_report.pdf")

    assert key == "legacy/1700000000000_ab12_report.pdf"
    assert await read_all(store, key) == b"%PDF old"
    # One that leads out of the root names nothing, as an absolute one does.
    assert store.key_for_source("../data/../outside.pdf") is None
    assert store.key_for_source("../elsewhere/1700000000000_ab12_report.pdf") is None


def test_a_source_is_read_against_the_resolved_root(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "link").symlink_to(real, target_is_directory=True)
    store = FsObjectStore(tmp_path / "link")
    key = original()
    assert store.source_for(key) == str(real.joinpath(*key.split("/")))
    assert store.key_for_source(str(real.joinpath(*key.split("/")))) == key


@pytest.mark.parametrize(
    "relative",
    [
        "legacy/x.pdf",
        "originals/x.pdf",
        f"originals/ZG9jcw/cmVwb3J0/.{'0' * 32}.pdf.meta",
        ".part-0123",
        "../outside.pdf",
    ],
)
def test_a_path_under_the_root_that_no_key_names_has_no_key(store, root, relative):
    assert store.key_for_source(str(root.resolve() / relative)) is None


async def test_a_source_through_a_symlink_out_of_the_root_reads_nothing(store, root, tmp_path):
    # key_for_source is lexical; the key it gives is confined when it is used.
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.pdf").write_bytes(b"secret")
    root.mkdir()
    (root / "escape").symlink_to(outside, target_is_directory=True)
    key = store.key_for_source(str(root.resolve() / "escape" / "secret.pdf"))
    assert key == "legacy/escape/secret.pdf"
    with pytest.raises(ObjectStoreError):
        await read_all(store, key)
    with pytest.raises(ObjectStoreError):
        await store.delete(key)
    assert (outside / "secret.pdf").exists()


# --- nothing left behind -------------------------------------------------------------


async def test_a_failed_put_leaves_no_temporary_file(store, root):
    key = original()
    with pytest.raises(StreamFailed):
        await store.put_stream(key, failing(b"partial", fail_after=3))
    assert stray_files(root) == []
    assert list(root.joinpath(*key.split("/")).parent.iterdir()) == []


async def test_a_cancelled_put_leaves_no_temporary_file(store, root):
    key = original()
    taken = asyncio.Event()

    async def hanging():
        yield b"first"
        taken.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(store.put_stream(key, hanging()))
    await asyncio.wait_for(taken.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert stray_files(root) == []


@pytest.mark.parametrize("call", ["put", "open_stream", "local_copy"])
async def test_a_call_cancelled_while_its_thread_acquires_releases_what_it_got(
    store, root, monkeypatch, make_gate, call
):
    key = keys.original_key("docs", "report", keys.new_upload_id(), ".pdf")
    await store.put_bytes(key, b"%PDF")

    if call == "put":
        gate = make_gate(store._create_temp)
        monkeypatch.setattr(store, "_create_temp", gate)
        operation = store.put_bytes(original(), b"x")

        def released(created):
            return not created[0].exists() and created[1].closed

    elif call == "open_stream":
        gate = make_gate(fs_object_store._open_with_size)
        monkeypatch.setattr(fs_object_store, "_open_with_size", gate)
        operation = read_all(store, key)

        def released(opened):
            return opened[0].closed

    else:
        gate = make_gate(fs_object_store._copy_to_temp)
        monkeypatch.setattr(fs_object_store, "_copy_to_temp", gate)

        async def copy_under_another_suffix():
            async with store.local_copy(key, ".txt"):
                pass

        operation = copy_under_another_suffix()

        def released(copy):
            return not copy.exists()

    task = asyncio.create_task(operation)
    assert await asyncio.to_thread(gate.entered.wait, 5)
    task.cancel()
    await asyncio.sleep(0.05)
    # The thread can't be stopped: the call waits for it.
    assert not task.done()
    gate.release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert released(gate.result)


@pytest.mark.parametrize("call", ["put", "copy"])
async def test_a_name_too_long_for_the_filesystem_is_refused_as_the_callers(store, root, monkeypatch, call):
    # Keys fit a 255-byte name; a filesystem with shorter ones, or a DATA_DIR
    # past PATH_MAX, refuses it: retrying the same key can't succeed.
    def too_long(*args):
        raise OSError(errno.ENAMETOOLONG, os.strerror(errno.ENAMETOOLONG))

    source = original()
    await store.put_bytes(source, b"x")
    if call == "put":
        monkeypatch.setattr(store, "_create_temp", too_long)
        operation = store.put_bytes(original(), b"x")
    else:
        monkeypatch.setattr(store, "_copy", too_long)
        operation = store.copy(source, original())

    with pytest.raises(InvalidObjectKeyError) as caught:
        await operation
    assert caught.value.status_code == 400


async def test_another_filesystem_error_on_a_write_stays_the_stores(store, monkeypatch):
    def failing(*args):
        raise OSError(errno.EIO, os.strerror(errno.EIO))

    monkeypatch.setattr(store, "_create_temp", failing)
    with pytest.raises(ObjectStoreError):
        await store.put_bytes(original(), b"x")


async def test_a_call_under_an_expired_anyio_scope_waits_for_its_thread_without_spinning(
    store, root, monkeypatch, make_gate
):
    # An anyio scope (MCP tool calls run in them) cancels a waiting task on
    # every pass of the event loop: each one used to wake the wait for the
    # thread, a loop that took a core for as long as the thread ran.
    key = original()
    await store.put_bytes(key, b"x")
    gate = make_gate(store._delete)
    monkeypatch.setattr(store, "_delete", gate)
    waits = []
    shield = asyncio.shield
    monkeypatch.setattr(cancellation.asyncio, "shield", lambda job: waits.append(job) or shield(job))

    async def delete():
        with anyio.move_on_after(0.01) as scope:
            await store.delete(key)
            await anyio.sleep(5)  # where the scope's cancel lands
        return scope

    task = asyncio.create_task(delete())
    assert await asyncio.to_thread(gate.entered.wait, 5)
    await asyncio.sleep(0.1)
    assert not task.done()
    gate.release.set()

    assert (await task).cancelled_caught
    assert not root.joinpath(*key.split("/")).exists()
    assert len(waits) <= 3


@pytest.mark.parametrize("ending", ["cancel", "timeout"])
async def test_a_put_cancelled_while_its_commit_fails_ends_cancelled(store, root, make_gate, ending):
    def failing_commit(temp, path, digest, metadata):
        temp.unlink()
        raise OSError(5, "Input/output error")

    gate = make_gate(failing_commit)
    store._commit = gate
    deadline: list[asyncio.Timeout] = []

    async def put():
        async with asyncio.timeout(None) as timeout:
            deadline.append(timeout)
            await store.put_bytes(original(), b"x")

    task = asyncio.create_task(put())
    assert await asyncio.to_thread(gate.entered.wait, 5)
    if ending == "cancel":
        task.cancel()
    else:
        deadline[0].reschedule(asyncio.get_running_loop().time())
    await asyncio.sleep(0.05)
    gate.release.set()
    # Not the commit's ObjectStoreError: the caller asked to stop.
    with pytest.raises(asyncio.CancelledError if ending == "cancel" else TimeoutError):
        await task
    assert stray_files(root) == []


async def test_a_put_cancelled_twice_while_it_commits_is_stored_when_it_ends(store, root, make_gate):
    gate = make_gate(store._commit)
    store._commit = gate
    key = original()
    task = asyncio.create_task(store.put_bytes(key, b"whole", {"filename": "a.pdf"}))
    assert await asyncio.to_thread(gate.entered.wait, 5)
    for _ in range(2):
        task.cancel()
        await asyncio.sleep(0.05)
    assert not task.done()
    gate.release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    # Checked before anything else runs: a caller cleaning up on cancel
    # finds the object in place.
    path = root.joinpath(*key.split("/"))
    assert path.read_bytes() == b"whole"
    assert path.with_name(f".{path.name}.meta").exists()


async def test_a_put_retries_when_its_directory_is_pruned_while_made(store, monkeypatch):
    real_mkdir = Path.mkdir
    pruned = []

    def mkdir(self, *args, **kwargs):
        if not pruned:
            # What a concurrent delete's rmdir of the parent looks like here.
            pruned.append(self)
            raise FileNotFoundError(2, "No such file or directory", str(self))
        return real_mkdir(self, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", mkdir)
    key = original()
    await store.put_bytes(key, b"x")
    assert pruned and await read_all(store, key) == b"x"


async def test_a_first_put_whose_sidecar_cannot_be_renamed_leaves_nothing(store, root, monkeypatch):
    failed = failing_replace(monkeypatch, lambda src, dst: dst.name.endswith(".meta"))
    key = original()
    with pytest.raises(ObjectStoreError):
        await store.put_bytes(key, b"new", {"filename": "a.pdf"})
    assert failed
    assert not await store.exists(key)
    assert files_under(root) == []


async def test_delete_removes_the_sidecar_and_empty_directories(store, root):
    key = original()
    await store.put_bytes(key, b"x", {"filename": "a.pdf"})
    file_dir = root.joinpath(*key.split("/")).parent
    await store.delete(key)
    assert not file_dir.exists()
    assert not file_dir.parent.exists()
    assert (root / "originals").is_dir()


async def test_delete_keeps_a_directory_that_still_holds_an_object(store, root):
    first = keys.original_key("docs", "report", keys.new_upload_id(), ".pdf")
    second = keys.original_key("docs", "report", keys.new_upload_id(), ".pdf")
    await store.put_bytes(first, b"1")
    await store.put_bytes(second, b"2")
    await store.delete(first)
    assert await read_all(store, second) == b"2"


async def test_a_put_after_its_directory_was_pruned(store):
    key = keys.original_key("docs", "report", keys.new_upload_id(), ".pdf")
    other = keys.original_key("docs", "report", keys.new_upload_id(), ".pdf")
    await store.put_bytes(key, b"1")
    await store.delete(key)
    await store.put_bytes(other, b"2")
    assert await read_all(store, other) == b"2"


# --- the root is a boundary -------------------------------------------------------------


async def test_a_symlink_cannot_lead_a_key_out_of_the_root(store, root, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.pdf").write_bytes(b"secret")
    root.mkdir()
    (root / "escape").symlink_to(outside, target_is_directory=True)
    key = "legacy/escape/secret.pdf"
    with pytest.raises(ObjectStoreError):
        await read_all(store, key)
    with pytest.raises(ObjectStoreError):
        await store.put_bytes("legacy/escape/new.pdf", b"x")
    with pytest.raises(ObjectStoreError):
        await store.delete(key)
    assert sorted(p.name for p in outside.iterdir()) == ["secret.pdf"]


async def test_a_symlink_loop_is_a_store_error(store, root):
    root.mkdir()
    (root / "loop").symlink_to("loop")
    with pytest.raises(ObjectStoreError):
        await store.stat("legacy/loop")
    key = "legacy/loop/x.pdf"
    with pytest.raises(ObjectStoreError):
        await store.stat(key)
    with pytest.raises(ObjectStoreError):
        await read_all(store, key)
    with pytest.raises(ObjectStoreError):
        await store.put_bytes(key, b"x")
    with pytest.raises(ObjectStoreError):
        await store.delete(key)


async def test_an_error_names_the_key_but_not_the_servers_path(store, root, monkeypatch):
    def denied(src, dst):
        raise PermissionError(13, "Permission denied", str(dst))

    monkeypatch.setattr(fs_object_store.os, "replace", denied)
    key = original()
    with pytest.raises(ObjectStoreError) as excinfo:
        await store.put_bytes(key, b"x")
    message = str(excinfo.value)
    assert key in message and "Permission denied" in message
    assert str(root) not in message


async def test_a_legacy_key_naming_a_directory_is_no_object(store, root):
    (root / "sub").mkdir(parents=True)
    assert not await store.exists("legacy/sub")
    with pytest.raises(ObjectNotFoundError):
        await store.stat("legacy/sub")
    with pytest.raises(ObjectNotFoundError):
        await read_all(store, "legacy/sub")
    await store.delete("legacy/sub")
    assert (root / "sub").is_dir()


# --- the metadata sidecar ------------------------------------------------------------------


async def test_an_unreadable_sidecar_reads_as_no_metadata(store, root):
    key = original()
    await store.put_bytes(key, b"x", {"filename": "a.pdf"})
    path = root.joinpath(*key.split("/"))
    path.with_name(f".{path.name}.meta").write_text("{not json")
    info = await store.stat(key)
    assert (info.size, info.sha256, dict(info.metadata)) == (1, None, {})


async def test_a_failed_overwrite_never_pairs_new_content_with_old_metadata(store, root, monkeypatch):
    key = original()
    await store.put_bytes(key, b"old", {"filename": "old.pdf"})
    failing_replace(monkeypatch, lambda src, dst: src.name.startswith(".part-") and dst.name.endswith(".meta"))
    with pytest.raises(ObjectStoreError):
        await store.put_bytes(key, b"new!", {"filename": "new.pdf"})
    info = await store.stat(key)
    assert (await read_all(store, key), info.sha256, dict(info.metadata)) == (b"new!", None, {})
    assert stray_files(root) == []


async def test_a_failed_content_rename_keeps_the_previous_object_whole(store, root, monkeypatch):
    key = original()
    await store.put_bytes(key, b"old", {"filename": "old.pdf"})
    path = root.joinpath(*key.split("/"))
    failing_replace(monkeypatch, lambda src, dst: dst.name == path.name)
    with pytest.raises(ObjectStoreError):
        await store.put_bytes(key, b"new!", {"filename": "new.pdf"})
    info = await store.stat(key)
    assert (await read_all(store, key), info.sha256, dict(info.metadata)) == (
        b"old",
        hashlib.sha256(b"old").hexdigest(),
        {"filename": "old.pdf"},
    )
    assert stray_files(root) == []


async def test_a_hashed_sidecar_is_never_another_objects_sidecar(store, root):
    long_name = "a" * 252
    hashed_name = hashlib.sha256(long_name.encode()).hexdigest()
    long_key, hashed_key = keys.legacy_key(long_name), keys.legacy_key(hashed_name)
    await store.put_bytes(long_key, b"long", {"filename": "long.pdf"})
    await store.put_bytes(hashed_key, b"hash", {"filename": "hash.pdf"})
    assert dict((await store.stat(long_key)).metadata) == {"filename": "long.pdf"}
    await store.delete(hashed_key)
    assert dict((await store.stat(long_key)).metadata) == {"filename": "long.pdf"}


async def test_a_long_legacy_name_gets_a_hashed_sidecar(store, root):
    name = "1713700000000_a1b2_" + "r" * 230 + ".pdf"
    assert len(name.encode()) <= 255 < len(f".{name}.meta".encode())
    key = keys.legacy_key(name)
    await store.put_bytes(key, b"long", {"filename": "long.pdf"})
    assert dict((await store.stat(key)).metadata) == {"filename": "long.pdf"}
    await store.delete(key)
    assert list(root.iterdir()) == []


# --- delete_many ------------------------------------------------------------------------------


async def test_delete_many_tries_every_key_and_names_the_failures(store, root, monkeypatch):
    kept, gone = original(), original()
    await store.put_bytes(kept, b"1")
    await store.put_bytes(gone, b"2")
    real_delete = FsObjectStore._delete

    def flaky(self, path, prefix):
        if path == root.joinpath(*kept.split("/")):
            raise PermissionError(13, "Permission denied")
        return real_delete(self, path, prefix)

    monkeypatch.setattr(FsObjectStore, "_delete", flaky)
    with pytest.raises(ObjectStoreError) as excinfo:
        await store.delete_many([kept, gone])
    assert excinfo.value.extra["keys"] == [kept]
    assert not await store.exists(gone)


# --- the event loop stays free -------------------------------------------------------------------


async def test_filesystem_calls_run_off_the_event_loop(store, monkeypatch):
    loop_thread = threading.get_ident()
    calls: list[tuple[str, bool]] = []

    def record(name):
        calls.append((name, threading.get_ident() == loop_thread))

    def recording(name, func):
        def call(*args, **kwargs):
            record(name)
            return func(*args, **kwargs)

        return call

    def recording_open(*args, **kwargs):
        record("open")
        return RecordingFile(open(*args, **kwargs), record)

    # Installed before the first call: path resolution, opening, reading,
    # writing and renaming, in every operation.
    monkeypatch.setattr(Path, "resolve", recording("resolve", Path.resolve))
    monkeypatch.setattr(fs_object_store.os, "replace", recording("replace", os.replace))
    monkeypatch.setattr(fs_object_store, "open", recording_open, raising=False)
    key = original(".pdf")
    await store.put_bytes(key, b"%PDF", {"filename": "a.pdf"})
    await store.stat(key)
    await read_all(store, key)
    await store.copy(key, original(".pdf"))
    async with store.local_copy(key, ".txt"):
        pass
    await store.delete(key)
    assert {name for name, _ in calls} == {"resolve", "open", "read", "write", "replace"}
    assert [name for name, on_loop in calls if on_loop] == []


# --- listing ---------------------------------------------------------------------------


async def test_a_listing_of_legacy_is_every_file_outside_the_prefixes(store, root):
    root.mkdir(parents=True, exist_ok=True)
    (root / "1713700000000_a1b2_report.pdf").write_bytes(b"old")
    (root / "older" / "dir").mkdir(parents=True)
    (root / "older" / "dir" / "b.pdf").write_bytes(b"older")
    # The store's metadata beside a file, and a stray hidden file.
    (root / ".1713700000000_a1b2_report.pdf.meta").write_text("{}")
    (root / ".hidden").write_bytes(b"x")
    await store.put_bytes(original(), b"new")

    listed = sorted([item.key async for item in store.list_objects("legacy")])

    assert listed == ["legacy/1713700000000_a1b2_report.pdf", "legacy/older/dir/b.pdf"]


async def test_a_listing_follows_no_symlink(store, root, tmp_path):
    outside = tmp_path / "outside"
    (outside / "dir").mkdir(parents=True)
    (outside / "secret.pdf").write_bytes(b"secret")
    (outside / "dir" / "x.pdf").write_bytes(b"secret")
    key = original()
    await store.put_bytes(key, b"mine")
    directory = (root / key).parent
    (directory / "link.pdf").symlink_to(outside / "secret.pdf")
    (directory / "linked-dir").symlink_to(outside / "dir")
    (root / "1713700000000_a1b2_link.pdf").symlink_to(outside / "secret.pdf")

    assert [item.key async for item in store.list_objects("originals")] == [key]
    assert [item async for item in store.list_objects("legacy")] == []


async def test_a_symlinked_prefix_is_not_listed(store, root, tmp_path):
    outside = tmp_path / "outside-tmp"
    outside.mkdir()
    (outside / "x.pdf").write_bytes(b"x")
    root.mkdir(parents=True, exist_ok=True)
    (root / "tmp").symlink_to(outside)

    assert [item async for item in store.list_objects("tmp")] == []


async def test_nothing_is_listed_before_the_first_write(store):
    assert [item async for item in store.list_objects("legacy")] == []
