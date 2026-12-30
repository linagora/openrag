"""The instrumented store: it keeps the contract of the store it wraps, and records each call."""

from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path

import pytest
from core.ports.object_store import ByteRange
from core.utils import object_keys as keys
from core.utils.exceptions import ObjectStoreError, ObjectStoreUnavailableError, ValidationError
from object_store_conformance import ObjectStoreConformance, StreamFailed, chunks, failing, original, read_all
from services.storage import instrumented_object_store
from services.storage.fs_object_store import FsObjectStore
from services.storage.instrumented_object_store import InstrumentedObjectStore


class TestInstrumentedFsObjectStore(ObjectStoreConformance):
    LOCAL_COPY_IS_STORED_FILE = True

    @pytest.fixture
    def store(self, tmp_path):
        return InstrumentedObjectStore(FsObjectStore(tmp_path / "data"), "fs")


class Recorded:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.bytes: list[tuple[str, int]] = []
        self.started: list[str] = []

    def outcomes(self, method: str) -> list[str]:
        return [outcome for m, outcome in self.calls if m == method]


@pytest.fixture
def recorded(monkeypatch) -> Recorded:
    seen = Recorded()

    def call(*, store, method, outcome, duration_seconds):
        assert store == "fs" and duration_seconds >= 0
        seen.calls.append((method, outcome))

    def counted(*, store, direction, count):
        seen.bytes.append((direction, count))

    monkeypatch.setattr(instrumented_object_store, "record_object_store_call", call)
    monkeypatch.setattr(instrumented_object_store, "record_object_store_bytes", counted)
    monkeypatch.setattr(instrumented_object_store, "start_object_store_series", seen.started.append)
    return seen


@pytest.fixture
def store(tmp_path, recorded) -> InstrumentedObjectStore:
    return InstrumentedObjectStore(FsObjectStore(tmp_path / "data"), "fs")


def test_the_store_s_series_start_when_it_is_built(store, recorded):
    assert recorded.started == ["fs"]


async def test_a_write_counts_its_bytes_in(store, recorded):
    await store.put_stream(original(), chunks(b"0123456789"))

    assert recorded.outcomes("put_stream") == ["success"]
    assert recorded.bytes == [("in", 10)]


async def test_a_stream_that_fails_is_aborted_not_a_store_error(store, recorded):
    with pytest.raises(StreamFailed):
        await store.put_stream(original(), failing(b"partial", fail_after=3))

    assert recorded.outcomes("put_stream") == ["aborted"]
    assert recorded.bytes == []


async def test_the_size_cap_raised_by_the_stream_is_aborted_too(store, recorded):
    async def over_the_cap():
        yield b"x"
        raise ValidationError("too large", status_code=413)

    with pytest.raises(ValidationError):
        await store.put_stream(original(), over_the_cap())

    assert recorded.outcomes("put_stream") == ["aborted"]


async def test_a_cancelled_write_is_cancelled(store, recorded):
    started = asyncio.Event()

    async def hangs():
        yield b"x"
        started.set()
        await asyncio.Event().wait()
        yield b"never"

    task = asyncio.create_task(store.put_stream(original(), hangs()))
    await asyncio.wait_for(started.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert recorded.outcomes("put_stream") == ["cancelled"]


async def test_outcomes_of_reads(store, recorded):
    key = original()
    await store.put_bytes(key, b"x")

    await store.stat(key)
    with pytest.raises(Exception):  # noqa: B017 - the outcome is what's checked
        await store.stat(original())
    with pytest.raises(Exception):  # noqa: B017
        await store.stat("../etc/passwd")
    with pytest.raises(ValueError):
        await store.presign_get(key, 0)

    assert recorded.outcomes("stat") == ["success", "not_found", "invalid"]
    assert recorded.outcomes("presign_get") == ["invalid"]


async def test_a_store_failure_is_an_error(store, recorded, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "x.pdf").write_bytes(b"x")
    (tmp_path / "data").mkdir(exist_ok=True)
    (tmp_path / "data" / "escape").symlink_to(outside, target_is_directory=True)

    with pytest.raises(Exception):  # noqa: B017
        await store.stat(keys.legacy_key("escape/x.pdf"))

    assert recorded.outcomes("stat") == ["error"]


async def test_an_outage_is_unavailable_not_an_error(store, recorded, monkeypatch):
    async def unreachable(key):
        raise ObjectStoreUnavailableError(f"Object store unreachable for {key!r}.")

    monkeypatch.setattr(store.inner, "stat", unreachable)

    with pytest.raises(ObjectStoreUnavailableError):
        await store.stat(original())

    assert recorded.outcomes("stat") == ["unavailable"]


async def test_a_read_counts_the_bytes_the_caller_took(store, recorded):
    key = original()
    await store.put_bytes(key, b"0123456789")
    recorded.bytes.clear()

    assert await read_all(store, key, ByteRange(2, 5)) == b"2345"

    assert recorded.outcomes("open_stream") == ["success"]
    assert recorded.bytes == [("out", 4)]


async def test_a_read_that_fails_mid_body_is_the_store_s_failure(store, recorded, monkeypatch):
    key = original()
    await store.put_bytes(key, b"0123456789")

    @contextlib.asynccontextmanager
    async def dropped(key, byte_range=None):
        async def body():
            yield b"0123"
            raise ObjectStoreUnavailableError("timed out")

        yield body()

    monkeypatch.setattr(store.inner, "open_stream", dropped)

    with pytest.raises(ObjectStoreUnavailableError):
        await read_all(store, key)

    assert recorded.outcomes("open_stream") == ["unavailable"]
    assert recorded.bytes[-1] == ("out", 4)


async def test_an_error_in_the_caller_s_block_is_not_the_store_s(store, recorded):
    key = original()
    await store.put_bytes(key, b"0123456789")

    with pytest.raises(KeyError):
        async with store.open_stream(key) as body:
            await anext(body)
            raise KeyError("the caller's")

    assert recorded.outcomes("open_stream") == ["success"]


async def test_a_partial_read_is_counted_when_the_block_ends(store, recorded):
    key = original()
    await store.put_bytes(key, b"0123456789" * 10_000)
    recorded.bytes.clear()

    async with store.open_stream(key) as body:
        first = await anext(body)
        kept = body  # still referenced after the block

    assert recorded.bytes == [("out", len(first))]
    assert kept is not None


async def test_a_local_copy_counts_its_size_out(store, recorded):
    key = original(".pdf")
    await store.put_bytes(key, b"%PDF 12345")
    recorded.bytes.clear()

    async with store.local_copy(key) as path:
        assert isinstance(path, Path)

    assert recorded.outcomes("local_copy") == ["success"]
    assert recorded.bytes == [("out", 10)]


async def test_a_local_copy_whose_removal_fails_is_the_store_s_failure(store, recorded, monkeypatch):
    key = original()
    await store.put_bytes(key, b"x")

    @contextlib.asynccontextmanager
    async def stuck(key, suffix=None):
        yield Path("/nonexistent")
        raise ObjectStoreError("could not remove")

    monkeypatch.setattr(store.inner, "local_copy", stuck)

    with pytest.raises(ObjectStoreError):
        async with store.local_copy(key):
            pass

    assert recorded.outcomes("local_copy") == ["error"]


async def test_an_error_in_the_caller_s_block_is_not_the_local_copy_s(store, recorded):
    key = original()
    await store.put_bytes(key, b"x")

    with pytest.raises(KeyError):
        async with store.local_copy(key):
            raise KeyError("the caller's")

    assert recorded.outcomes("local_copy") == ["success"]


async def test_a_copy_moves_no_bytes_through_this_process(store, recorded):
    src = original()
    await store.put_bytes(src, b"abc")
    recorded.bytes.clear()

    await store.copy(src, original(file_id="copy"))
    await store.delete(src)
    await store.delete_many([src])

    assert recorded.bytes == []
    assert [m for m, _ in recorded.calls][-3:] == ["copy", "delete", "delete_many"]


async def test_discard_is_recorded_as_a_delete(store, recorded):
    key = original()
    await store.put_bytes(key, b"x")

    await store.discard(key)

    assert recorded.outcomes("delete") == ["success"]


def test_sources_go_to_the_wrapped_store(store):
    key = original()
    assert store.source_for(key) == store.inner.source_for(key)
    assert store.key_for_source(store.source_for(key)) == key


class _CopiedStore(FsObjectStore):
    """A store that names an object by a second source, as S3 names one copied from ``data_dir``."""

    def __init__(self, root) -> None:
        super().__init__(root)
        self.signed: list[dict] = []

    def sources_for(self, key: str) -> list[str]:
        return [*super().sources_for(key), f"/old/data/{key}"]

    async def presign_get(self, key, ttl_seconds, *, content_type=None, content_disposition=None):
        self.signed.append({"key": key, "ttl": ttl_seconds, "type": content_type, "disposition": content_disposition})
        return "https://signed.example/object"


def test_every_source_of_the_wrapped_store_is_named(tmp_path, recorded):
    """The cleaner spares an object a keyless row names by its old path only if the wrapper names it too."""
    inner = _CopiedStore(tmp_path / "data")
    key = original()

    assert InstrumentedObjectStore(inner, "fs").sources_for(key) == [inner.source_for(key), f"/old/data/{key}"]


async def test_a_signed_url_keeps_the_type_and_disposition(tmp_path, recorded):
    inner = _CopiedStore(tmp_path / "data")
    key = original()

    url = await InstrumentedObjectStore(inner, "fs").presign_get(
        key, 900, content_type="application/pdf", content_disposition='attachment; filename="report.pdf"'
    )

    assert url == "https://signed.example/object"
    assert inner.signed == [
        {"key": key, "ttl": 900, "type": "application/pdf", "disposition": 'attachment; filename="report.pdf"'}
    ]
    assert recorded.outcomes("presign_get") == ["success"]


async def test_a_listing_is_one_call(store, recorded):
    key = original()
    await store.put_bytes(key, b"x")

    assert [item.key async for item in store.list_objects("originals")] == [key]
    with pytest.raises(ValueError):
        async for _ in store.list_objects("other"):
            pass

    assert recorded.outcomes("list_objects") == ["success", "invalid"]


async def test_a_listing_left_early_is_a_success(store, recorded):
    for _ in range(2):
        await store.put_bytes(original(), b"x")

    # Closed, as a caller that stops early closes it.
    async with contextlib.aclosing(store.list_objects("originals")) as listing:
        async for _ in listing:
            break

    assert recorded.outcomes("list_objects") == ["success"]
