"""The pure parts of the ObjectStore port: byte ranges, metadata rules, put_bytes."""

import asyncio
from collections.abc import AsyncIterable
from types import SimpleNamespace

import anyio
import pytest
from core.ports import ObjectStore
from core.ports import object_store as object_store_module
from core.ports.object_store import (
    MAX_METADATA_BYTES,
    ByteRange,
    ObjectInfo,
    validate_metadata,
)
from core.utils import object_keys
from core.utils.exceptions import InvalidByteRangeError, ObjectStoreError, ValidationError

# --- ByteRange -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("byte_range", "size", "expected"),
    [
        (ByteRange(0), 10, (0, 10)),
        (ByteRange(0, 0), 10, (0, 1)),
        (ByteRange(3, 5), 10, (3, 3)),
        (ByteRange(9), 10, (9, 1)),
        (ByteRange(5, 100), 10, (5, 5)),
    ],
)
def test_byte_range_resolves_inclusive_and_clamps_the_end(byte_range, size, expected):
    assert byte_range.resolve(size) == expected


@pytest.mark.parametrize(("start", "size"), [(10, 10), (11, 10), (0, 0)])
def test_byte_range_starting_past_the_end_is_416(start, size):
    with pytest.raises(InvalidByteRangeError) as excinfo:
        ByteRange(start).resolve(size)
    assert excinfo.value.status_code == 416


@pytest.mark.parametrize(("start", "end"), [(-1, None), (5, 4)])
def test_malformed_byte_range_is_refused(start, end):
    with pytest.raises(InvalidByteRangeError):
        ByteRange(start, end)


# --- metadata --------------------------------------------------------------------


def test_metadata_is_copied():
    given = {"filename": "rapport été.pdf", "file-id": "x"}
    checked = validate_metadata(given)
    assert checked == given and checked is not given
    assert validate_metadata(None) == {}


@pytest.mark.parametrize("key", ["", "Filename", "file_name", "file id", "-x", "é", "x" * 65, 3])
def test_metadata_key_outside_what_s3_keeps_is_refused(key):
    with pytest.raises(ValidationError) as excinfo:
        validate_metadata({key: "v"})
    assert excinfo.value.status_code == 400


def test_metadata_reserved_prefix_is_refused():
    with pytest.raises(ValidationError):
        validate_metadata({"openrag-sha256": "x"})


def test_metadata_value_must_be_a_string():
    with pytest.raises(ValidationError):
        validate_metadata({"size": 3})


def test_metadata_value_with_a_lone_surrogate_is_refused():
    # A "\ud800" escape in a JSON body: a 400, not a UnicodeEncodeError.
    with pytest.raises(ValidationError):
        validate_metadata({"filename": "\ud800x.pdf"})


def test_metadata_size_is_counted_in_utf8_bytes():
    key = "k"
    fits = "x" * (MAX_METADATA_BYTES - len(key))
    validate_metadata({key: fits})
    with pytest.raises(ValidationError):
        validate_metadata({key: fits + "x"})
    # "é" is two bytes in UTF-8.
    with pytest.raises(ValidationError):
        validate_metadata({key: "é" * ((MAX_METADATA_BYTES - len(key)) // 2 + 1)})


# --- put_bytes -------------------------------------------------------------------


class _RecordingStore(ObjectStore):
    """Implements only put_stream; the rest is never called here."""

    def __init__(self):
        self.received: list[tuple[str, bytes, dict | None]] = []

    async def put_stream(self, key, stream: AsyncIterable[bytes], metadata=None):
        data = b"".join([chunk async for chunk in stream])
        self.received.append((key, data, metadata))
        return ObjectInfo(key=key, size=len(data), sha256="x")

    def open_stream(self, key, byte_range=None):
        raise NotImplementedError

    def local_copy(self, key, suffix=None):
        raise NotImplementedError

    async def stat(self, key):
        raise NotImplementedError

    async def exists(self, key):
        raise NotImplementedError

    async def delete(self, key):
        raise NotImplementedError

    async def delete_many(self, keys):
        raise NotImplementedError

    async def copy(self, src, dst):
        raise NotImplementedError

    async def presign_get(self, key, ttl_seconds, *, content_type=None, content_disposition=None):
        raise NotImplementedError

    def list_objects(self, prefix):
        raise NotImplementedError


async def test_put_bytes_goes_through_put_stream():
    store = _RecordingStore()
    info = await store.put_bytes("tmp/k", b"hello", {"filename": "a.txt"})
    assert store.received == [("tmp/k", b"hello", {"filename": "a.txt"})]
    assert info.size == 5


def test_object_info_metadata_defaults_to_empty_and_read_only():
    info = ObjectInfo(key="tmp/k", size=0, sha256=None)
    assert dict(info.metadata) == {}
    with pytest.raises(TypeError):
        info.metadata["x"] = "y"  # type: ignore[index]


# --- discard -------------------------------------------------------------------------


class _SlowDeleteStore(_RecordingStore):
    """A store whose delete waits until released, recording what it deleted."""

    def __init__(self, *, fail: bool = False):
        super().__init__()
        self.release = asyncio.Event()
        self.deleted: list[str] = []
        self.fail = fail

    async def delete(self, key):
        await self.release.wait()
        if self.fail:
            raise ObjectStoreError(f"Could not delete {key!r}.")
        self.deleted.append(key)


async def test_discard_deletes_the_object():
    store = _SlowDeleteStore()
    store.release.set()
    await store.discard("uploads/x.pdf")
    assert store.deleted == ["uploads/x.pdf"]


@pytest.mark.parametrize("fail", [False, True], ids=["deleted", "delete-failed"])
async def test_discard_finishes_its_delete_then_passes_its_callers_cancellation_on(fail):
    # A client that goes away cancels the request while its upload is deleted:
    # the delete still runs to its end, and the request still ends cancelled,
    # the delete's own failure notwithstanding.
    store = _SlowDeleteStore(fail=fail)
    request = asyncio.ensure_future(store.discard("uploads/x.pdf"))
    await asyncio.sleep(0)
    request.cancel()
    for _ in range(5):
        await asyncio.sleep(0)
    assert not request.done()

    store.release.set()
    with pytest.raises(asyncio.CancelledError):
        await request
    assert store.deleted == ([] if fail else ["uploads/x.pdf"])


async def test_discard_under_an_expired_anyio_scope_ends_once_its_delete_has():
    # MCP tool calls run in anyio scopes, which cancel again on every pass of
    # the event loop: the wait for the delete must not give in to the second.
    store = _SlowDeleteStore()
    asyncio.get_running_loop().call_later(0.1, store.release.set)
    with anyio.move_on_after(0.01) as scope:
        await store.discard("uploads/x.pdf")
        await anyio.sleep(5)  # where the scope's cancel lands
    assert scope.cancelled_caught
    assert store.deleted == ["uploads/x.pdf"]


async def test_discard_logs_a_failed_delete_instead_of_raising(monkeypatch):
    warnings = []
    monkeypatch.setattr(object_store_module.logger, "bind", lambda **extra: SimpleNamespace(warning=warnings.append))
    store = _SlowDeleteStore(fail=True)
    store.release.set()

    await store.discard("uploads/x.pdf")
    await asyncio.sleep(0)

    assert len(warnings) == 1


# --- key_of ----------------------------------------------------------------------

_UPLOAD = "uploads/0123456789abcdef0123456789abcdef.pdf"
_OTHER = "uploads/fedcba9876543210fedcba9876543210.pdf"


@pytest.mark.parametrize(
    ("metadata", "expected"),
    [
        # The row's key, whatever its source says: a moved volume, another store.
        ({"object_key": _UPLOAD, "source": "/old/mount/x.pdf"}, _UPLOAD),
        ({"object_key": _UPLOAD}, _UPLOAD),
        # A row written before keys were recorded: its source, read as a key.
        ({"source": _OTHER}, _OTHER),
        ({"object_key": None, "source": _OTHER}, _OTHER),
        # An invalid key names nothing, and its source isn't read in its place.
        ({"object_key": "../etc/passwd", "source": _OTHER}, None),
        ({"object_key": 7, "source": _OTHER}, None),
        ({"source": "/not/a/key"}, None),
        ({}, None),
        (None, None),
    ],
)
def test_key_of_reads_the_object_key_then_the_source(metadata, expected):
    assert _RecordingStore().key_of(metadata) == expected


_P1_F1 = object_keys.original_key("p1", "f1", "0123456789abcdef0123456789abcdef", ".pdf")
_P2_F1 = object_keys.original_key("p2", "f1", "0123456789abcdef0123456789abcdef", ".pdf")
_P1_F2 = object_keys.original_key("p1", "f2", "0123456789abcdef0123456789abcdef", ".pdf")


@pytest.mark.parametrize(
    ("metadata", "expected"),
    [
        ({"object_key": _P1_F1}, _P1_F1),
        ({"source": _P1_F1}, _P1_F1),
        # Another file's original, whether named by the key or the source.
        ({"object_key": _P2_F1}, None),
        ({"object_key": _P1_F2}, None),
        ({"source": _P1_F2}, None),
        # Other prefixes carry no file to compare.
        ({"object_key": _UPLOAD}, _UPLOAD),
        ({"object_key": "legacy/report.pdf"}, "legacy/report.pdf"),
    ],
)
def test_key_of_a_file_names_no_original_stored_for_another(metadata, expected):
    store = _RecordingStore()
    assert store.key_of(metadata, partition="p1", file_id="f1") == expected
    # Without the file's identity, nothing is compared.
    assert store.key_of(metadata) == metadata.get("object_key", metadata.get("source"))
