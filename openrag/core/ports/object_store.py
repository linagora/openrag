"""Object store port: where uploaded files are kept.

Every read and write of an uploaded file goes through an :class:`ObjectStore`,
under a key built by :mod:`core.utils.object_keys`. The adapters live in
``services/storage/``: one on the filesystem (``data_dir``), one on any
S3-compatible store. All of them pass the same conformance suite
(``tests/unit/services/storage/object_store_conformance.py``), which is the
executable form of the contract written here.

The contract, for every adapter:

* **Keys.** A method refuses a key :func:`core.utils.object_keys.validate_key`
  refuses, with ``InvalidObjectKeyError``, before any I/O.
* **Writes are whole.** A reader sees an object entirely or not at all. A
  ``put_stream`` whose stream raises, or that is cancelled while it reads the
  stream, leaves the key as it was: no partial object, and any previous
  object still there. Once the stream is read, the write completes even if
  the call is cancelled.
* **A write that fails while it stores** (``ObjectStoreError`` from
  ``put_stream`` or ``copy``), or a crash at that point, can leave the new
  content without its metadata: the filesystem stores the two in separate
  steps. ``stat`` then gives ``sha256=None`` and no metadata, as for a file
  the port didn't write. Content is never paired with another write's
  metadata. Write the key again, or delete it.
* **Cancellation.** A cancelled call raises ``CancelledError``, never another
  error, and only once the store has stopped acting for it: a caller that
  cleans up on cancel sees what the call left.
* **One writer per key.** Concurrent writes to one key from different
  processes or store instances are not supported: the filesystem adapter
  orders a key's writes only within its own process, and could pair one
  write's content with another's metadata. Callers write each key once, under
  a fresh upload id per revision.
* **Nested keys.** Only ``legacy/`` keys can nest (``legacy/a.pdf`` and
  ``legacy/a.pdf/b.pdf``). A store holds at most one of a key and the keys
  under it, as a filesystem path is a file or a directory: writing the other
  raises ``ObjectStoreError`` and leaves both keys as they were. On a store
  without directories (S3) the check runs before the write, so two writers
  racing on a key and a key under it could both succeed. Two things write
  ``legacy/`` keys, and never at once: the migration that copies the files
  stored before the port into a new store, one at a time, from a filesystem
  that can't hold both; and the worker, the markdown sidecar (``{key}.md``)
  of a ``legacy/`` original it parses with ``SAVE_MARKDOWN``. The migration
  runs before the deployment switches to that store (``UPLOAD_STORE``), so
  before any worker writes to it.
* **Missing objects.** ``open_stream``, ``local_copy``, ``stat`` and ``copy``
  raise ``ObjectNotFoundError``. ``delete`` and ``delete_many`` treat a
  missing key as already deleted.
* **Metadata** is a small ``str -> str`` mapping stored with the object and
  returned by ``stat`` exactly as given, non-ASCII values included
  (:func:`validate_metadata` has the rules). ``copy`` carries it over.
* **Failures.** Anything else the backend reports is an ``ObjectStoreError``.
  Its message can reach the client: it names the key and the reason, never a
  path or an address of the backend. An outage, one that trying again later
  may clear (backend unreachable, timeout, 5xx answer, throttling), is its
  subclass ``ObjectStoreUnavailableError`` (503), which a job is retried on.
* **Keys and sources.** A catalog row names its upload by ``object_key``,
  and also records the ``source`` :meth:`ObjectStore.source_for` gives for
  that key, which releases before the key was recorded read.
  :meth:`ObjectStore.key_of` is the key a row or a task names: its
  ``object_key``, else, for a row written before it, the key
  :meth:`ObjectStore.key_for_source` reads back from its ``source``, without
  I/O. ``key_for_source(source_for(key)) == key`` for every key, and a
  ``source`` that names no key gives ``None``, so nothing outside the store is
  ever reached through one. Decision D14 in
  ``docs/indexing_refactor_decisions.md``.
"""

from __future__ import annotations

import asyncio
import re
from abc import ABC, abstractmethod
from collections.abc import AsyncIterable, AsyncIterator, Iterable, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from types import MappingProxyType

from core.utils.cancellation import wait_out
from core.utils.exceptions import InvalidByteRangeError, InvalidObjectKeyError, ValidationError
from core.utils.logging import get_logger
from core.utils.object_keys import ORIGINALS, PREFIXES, parse_key, validate_key

logger = get_logger()

# S3 keeps 2 KiB of user metadata, and its headers are ASCII: the S3 adapter
# percent-encodes values, which can triple them. 640 UTF-8 bytes, tripled,
# leave room for the names, and for entries an adapter would add under the
# reserved prefix.
MAX_METADATA_BYTES = 640
RESERVED_METADATA_PREFIX = "openrag-"
_METADATA_KEY_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")


@dataclass(frozen=True, slots=True)
class ObjectInfo:
    """What a store knows about one object."""

    key: str
    size: int
    # Hex SHA-256 of the content. Always set by ``put_stream``; ``copy`` and
    # ``stat`` give the one known for the object, ``None`` for a file the port
    # didn't write (stored before the object store existed), whose write
    # failed while it stored (see the module docstring), or on a store that
    # doesn't keep it (S3: an object's metadata is fixed when its upload
    # starts, before the stream is read).
    sha256: str | None
    metadata: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))


@dataclass(frozen=True, slots=True)
class ListedObject:
    """An object a listing found: what the store tells without reading it."""

    key: str
    size: int
    # When the object was last written, timezone-aware.
    modified: datetime


def check_listing_prefix(prefix: str) -> str:
    """``prefix`` if a store can list it: one of the key prefixes, else ``ValueError``."""
    if prefix not in PREFIXES:
        raise ValueError(f"A listing is of one key prefix: {', '.join(sorted(PREFIXES))}.")
    return prefix


@dataclass(frozen=True, slots=True)
class ByteRange:
    """Bytes ``start`` to ``end`` of an object, both included, as in an HTTP ``Range``.

    ``end=None`` reads to the end. An ``end`` past the end of the object is
    cut to it; a ``start`` at or past the end raises ``InvalidByteRangeError``
    when the object is opened.
    """

    start: int
    end: int | None = None

    def __post_init__(self) -> None:
        if self.start < 0 or (self.end is not None and self.end < self.start):
            raise InvalidByteRangeError(f"Invalid byte range {self.start}-{self.end}.")

    def resolve(self, size: int) -> tuple[int, int]:
        """The ``(offset, length)`` this range reads from an object of ``size`` bytes."""
        if self.start >= size:
            raise InvalidByteRangeError(f"Byte range starts at {self.start}, past the end of a {size}-byte object.")
        last = size - 1 if self.end is None else min(self.end, size - 1)
        return self.start, last - self.start + 1


def validate_metadata(metadata: Mapping[str, str] | None) -> dict[str, str]:
    """Return a copy of ``metadata`` if a store can keep it, else raise ``ValidationError``.

    Keys are 1 to 64 lowercase letters, digits and ``-`` (what S3 keeps
    unchanged), start with a letter or a digit, and don't start with
    :data:`RESERVED_METADATA_PREFIX`, which adapters keep for their own
    entries. Values are any text. Keys and values together take at most
    :data:`MAX_METADATA_BYTES` in UTF-8.
    """
    if metadata is None:
        return {}
    checked: dict[str, str] = {}
    total = 0
    for key, value in metadata.items():
        if not isinstance(key, str) or _METADATA_KEY_RE.fullmatch(key) is None:
            raise ValidationError(f"Invalid object metadata key {key!r}.", status_code=400)
        if key.startswith(RESERVED_METADATA_PREFIX):
            raise ValidationError(f"Object metadata key {key!r} uses a reserved prefix.", status_code=400)
        if not isinstance(value, str):
            raise ValidationError(f"Object metadata value for {key!r} must be a string.", status_code=400)
        try:
            total += len(key.encode("utf-8")) + len(value.encode("utf-8"))
        except UnicodeEncodeError:
            # A lone surrogate, such as a "\ud800" escape in JSON.
            raise ValidationError(f"Object metadata value for {key!r} is not valid text.", status_code=400) from None
        checked[key] = value
    if total > MAX_METADATA_BYTES:
        raise ValidationError(f"Object metadata is larger than {MAX_METADATA_BYTES} bytes.", status_code=400)
    return checked


class ObjectStore(ABC):
    """Stores uploaded files by key. See the module docstring for the contract."""

    @abstractmethod
    async def put_stream(
        self,
        key: str,
        stream: AsyncIterable[bytes],
        metadata: Mapping[str, str] | None = None,
    ) -> ObjectInfo:
        """Store the bytes of ``stream`` under ``key``, replacing any object there.

        Returns the size and SHA-256, computed while the bytes are written. A
        caller bounding the size wraps ``stream`` and raises from it: the
        store then keeps nothing.
        """

    @abstractmethod
    def open_stream(
        self,
        key: str,
        byte_range: ByteRange | None = None,
    ) -> AbstractAsyncContextManager[AsyncIterator[bytes]]:
        """Read an object, or one range of it, as an async iterator of chunks.

        ``async with store.open_stream(key) as chunks: async for chunk in chunks``.
        The key is checked and the object looked up when the context is
        entered, so a missing object raises there.
        """

    @abstractmethod
    def local_copy(self, key: str, suffix: str | None = None) -> AbstractAsyncContextManager[Path]:
        """A path on this node holding the object, valid until the context exits.

        The path ends with ``suffix``, the key's own suffix by default, because
        the path-based parsers choose a reader from it. An adapter that can
        yield the stored file itself does so: the path is then valid only while
        the object is neither deleted nor replaced, so a caller doesn't delete
        what it is reading. Otherwise the adapter downloads a copy and removes
        it on exit. Either way the caller only reads the path.
        """

    @abstractmethod
    async def stat(self, key: str) -> ObjectInfo:
        """Size, SHA-256 and metadata of an object."""

    @abstractmethod
    async def exists(self, key: str) -> bool:
        """Whether an object is stored under ``key``."""

    @abstractmethod
    async def delete(self, key: str) -> None:
        """Delete an object. A missing one is not an error."""

    @abstractmethod
    async def delete_many(self, keys: Iterable[str]) -> None:
        """Delete several objects, missing ones included.

        Tries every key, even after a failure, then raises ``ObjectStoreError``
        naming the keys it could not delete. Every key is checked before
        anything is deleted.
        """

    @abstractmethod
    async def copy(self, src: str, dst: str) -> ObjectInfo:
        """Copy an object and its metadata to ``dst``, replacing any object there.

        The two objects are independent from then on: deleting one leaves the
        other.
        """

    @abstractmethod
    async def presign_get(
        self,
        key: str,
        ttl_seconds: int,
        *,
        content_type: str | None = None,
        content_disposition: str | None = None,
    ) -> str | None:
        """A URL that reads the object without credentials for ``ttl_seconds``.

        ``None`` when the store can't sign one (the filesystem), so the caller
        serves the bytes itself. ``ttl_seconds`` must be positive.
        ``content_type`` and ``content_disposition``, when given, are the
        headers the store answers that URL with, in place of the object's own.
        """

    @abstractmethod
    def list_objects(self, prefix: str) -> AsyncIterator[ListedObject]:
        """Every object whose key is under ``prefix`` (``originals``, ``uploads``, ``tmp`` or ``legacy``).

        In no set order. An object written or deleted while the listing runs
        may or may not be in it. What the store keeps for itself (metadata,
        temporary files) is never listed, nor an object whose key the port
        refuses. Raises ``ValueError`` for another prefix.
        """

    def sources_for(self, key: str) -> list[str]:
        """Every ``source`` a catalog row may record for the object under ``key``.

        :meth:`source_for`'s first, then any locator written before this store
        that :meth:`key_for_source` maps to the same object: whoever deletes an
        object checks that no row records any of them.
        """
        return [self.source_for(key)]

    def source_for(self, key: str) -> str:
        """The ``source`` a catalog row records for the object under ``key``.

        The key itself, unless the adapter keeps a locator its rows have
        always used: the filesystem gives the file's path. Refuses an invalid
        key with ``InvalidObjectKeyError``.
        """
        return validate_key(key)

    def key_for_source(self, source: str) -> str | None:
        """The key of the object a row's ``source`` names, or ``None`` if it names none.

        The inverse of :meth:`source_for`. An adapter that also reads
        ``source`` values written before it existed (paths under ``data_dir``)
        maps them here. Never raises: a ``source`` comes from the catalog, and
        one this store can't read names nothing to open or delete.
        """
        if not isinstance(source, str):
            return None
        try:
            return validate_key(source)
        except InvalidObjectKeyError:
            return None

    def key_of(
        self,
        metadata: Mapping[str, object] | None,
        *,
        partition: str | None = None,
        file_id: str | None = None,
    ) -> str | None:
        """The key of the object a catalog row's or a task's metadata names, or ``None``.

        Its ``object_key``; for a row written before the key was recorded,
        the key its ``source`` maps to (:meth:`key_for_source`). An
        ``object_key`` that isn't a valid key names nothing, and its
        ``source`` is not read in its place. Never raises.

        Given the ``partition`` and ``file_id`` of the row, an ``originals/``
        key built for another file names nothing either: every original is
        stored under its own file's partition and id, so such a key was set
        by a client, or is a copy's whose source had lost its original.
        """
        if not metadata:
            return None
        key = metadata.get("object_key")
        if key is not None:
            try:
                key = validate_key(key) if isinstance(key, str) else None
            except InvalidObjectKeyError:
                return None
        else:
            source = metadata.get("source")
            key = self.key_for_source(source) if isinstance(source, str) and source else None
        if key is not None and partition is not None and file_id is not None:
            parsed = parse_key(key)
            if parsed.prefix == ORIGINALS and (parsed.partition, parsed.file_id) != (partition, file_id):
                return None
        return key

    async def discard(self, key: str) -> None:
        """Delete an object no one will read, best effort. Raises only its caller's cancellation.

        For a write whose job never takes it (a rejected upload, a failed
        download). Shielded: a caller cancelled meanwhile, a client that went
        away, still deletes it, and is cancelled once the delete has settled,
        by an anyio cancel scope too.
        A failure is logged, and what stays is the orphan script's to find.
        """
        deleting = asyncio.ensure_future(self.delete(key))
        deleting.add_done_callback(lambda task: _log_discard_failure(task, key))
        # A failed delete is logged by the callback; the caller's error wins.
        if (cancelled := await wait_out(deleting)) is not None:
            raise cancelled

    async def put_bytes(self, key: str, data: bytes, metadata: Mapping[str, str] | None = None) -> ObjectInfo:
        """Store ``data`` under ``key``: :meth:`put_stream` for content already in memory."""

        async def _one_chunk() -> AsyncIterator[bytes]:
            yield data

        return await self.put_stream(key, _one_chunk(), metadata)


def _log_discard_failure(task: asyncio.Future, key: str) -> None:
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.bind(key=key, error=str(exc)).warning(
            "Could not delete an object no one reads; the orphan script finds it."
        )


__all__ = [
    "MAX_METADATA_BYTES",
    "RESERVED_METADATA_PREFIX",
    "ByteRange",
    "ObjectInfo",
    "ObjectStore",
    "validate_metadata",
]
