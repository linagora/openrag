"""Copying the uploaded files under ``data_dir`` into a bucket (``scripts/migrate_uploads_to_s3.py``).

Before a deployment switches to ``UPLOAD_STORE=s3``, the files its catalog
rows name must be in the bucket, each under the key the S3 store will read for
that row. That key comes from the S3 store itself
(:meth:`ObjectStore.key_of`, with the row's partition and file id): a row's
``object_key``, else the key its ``source`` maps to under ``data_dir``, which
is the same key for a file in the ``originals/`` layout and ``legacy/<path>``
for one stored directly under ``data_dir`` (decision D14 in
``docs/indexing_refactor_decisions.md``). The file is read from the filesystem
store over the same ``data_dir``, under the same key, so nothing here builds a
key or a path. The markdown copy of a parse (``{key}.md``) goes along when it
is there.

:func:`copy_uploads` yields one event per object it copies (``copied``, or
``would_copy`` in a dry run), per row that names no object in the bucket, and
per object it can't copy, then a ``summary``. It can run again: an object
already in the bucket with the size of its file is skipped. One with another
size is left alone and reported (``differs``): the bucket is never
overwritten, since after the switch the workers write there. The bucket itself
refuses to replace an object written since the check, when it implements
conditional writes. Nothing is deleted there either: the copy of a file deleted
since is left to ``scripts/find_orphan_originals.py``, run on the bucket after
the switch. A row is reported, and gets no object, when:

* ``no_object``: it names nothing the S3 store reads (``reason``):
  ``outside_data_dir``, a ``source`` outside ``data_dir`` (an earlier
  ``DATA_DIR``, an ``index_url`` download once under ``/tmp``);
  ``symlink_outside_data_dir``, a file the filesystem store refuses to read,
  since a symlink on its path leaves ``data_dir``; ``invalid_object_key``, an
  ``object_key`` the store refuses or one built for another file;
  ``no_source``, a row with neither.
* ``missing``: its key names no file under ``data_dir``, and no object in the
  bucket (an upload made since the switch is only there). An upload deleted
  once its job settled (``SAVE_UPLOADED_FILES=false``) is only counted
  (``not_kept``): one under ``uploads/`` or ``tmp/``, and, while the setting is
  off, one stored directly under ``data_dir``, where an upload went before the
  object store whether it was kept or not.

Objects are copied one at a time: two ``legacy/`` keys, one above the other,
can't both be written to a bucket at once (the port's contract), and a
filesystem never holds both. An outage of either store stops the run.
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import AsyncIterable, AsyncIterator, Awaitable, Callable
from typing import Any

from core.ports.object_store import ObjectInfo, ObjectStore
from core.utils.exceptions import (
    InvalidObjectKeyError,
    ObjectExistsError,
    ObjectNotFoundError,
    ObjectOutsideStoreError,
    ObjectStoreError,
    ObjectStoreUnavailableError,
)
from core.utils.object_keys import LEGACY, TMP, UPLOADS, markdown_sidecar_key, parse_key
from services.storage.fs_object_store import FsObjectStore
from services.storage.s3_object_store import S3ObjectStore

DEFAULT_PAGE_SIZE = 1000

# Lists one page of file rows: (after, limit) -> rows with file_id, partition, object_key, source.
ListPage = Callable[[tuple[str, str] | None, int], Awaitable[list[dict[str, str | None]]]]


async def copy_uploads(
    list_page: ListPage,
    source: FsObjectStore,
    target: S3ObjectStore,
    *,
    uploads_kept: bool = True,
    dry_run: bool = False,
    page_size: int = DEFAULT_PAGE_SIZE,
) -> AsyncIterator[dict[str, Any]]:
    """Copy the objects the catalog's rows name from ``source`` to ``target``, under the key ``target`` reads.

    ``source`` is the filesystem store over ``data_dir``, ``target`` the S3
    store given that ``data_dir`` as its ``legacy_root``. ``list_page`` is
    :meth:`DocumentRepository.list_file_locators`. ``uploads_kept`` is the
    deployment's ``SAVE_UPLOADED_FILES``. Raises
    ``ObjectStoreUnavailableError`` on an outage; any other failure of one
    object is an ``error`` event, and the run goes on.
    """
    counts = dict.fromkeys(
        (
            "rows",
            "objects",
            "copied",
            "copied_bytes",
            "present",
            "differs",
            "missing",
            "not_kept",
            "no_object",
            "errors",
        ),
        0,
    )
    seen: set[str] = set()
    after: tuple[str, str] | None = None
    while page := await list_page(after, page_size):
        after = (str(page[-1]["file_id"]), str(page[-1]["partition"]))
        for row in page:
            counts["rows"] += 1
            partition, file_id = row["partition"], row["file_id"]
            names = {"partition": partition, "file_id": file_id}
            key = target.key_of(
                {"object_key": row["object_key"], "source": row["source"]}, partition=partition, file_id=file_id
            )
            if key is None:
                counts["no_object"] += 1
                yield {
                    "type": "no_object",
                    "reason": _no_key_reason(row),
                    **names,
                    "object_key": row["object_key"],
                    "source": row["source"],
                }
                continue
            if key in seen:
                # A copy made before copies got their own object names its source's.
                continue
            seen.add(key)
            found, event = await _copy(source, target, key, names, dry_run=dry_run, counts=counts)
            if not found:
                event = await _without_a_file(target, key, names, uploads_kept=uploads_kept, counts=counts)
            if event is not None:
                yield event
            for sidecar in _sidecars(key):
                if sidecar not in seen:
                    found, event = await _copy(source, target, sidecar, names, dry_run=dry_run, counts=counts)
                    if found:
                        # Not found, the key is left to the row it may belong to: an older upload can have that name.
                        seen.add(sidecar)
                    if event is not None:
                        yield event

    yield {
        "type": "summary",
        "store": f"s3://{target.bucket}",
        "data_dir": os.fspath(source.root),
        "dry_run": dry_run,
        **counts,
    }


async def _copy(
    source: FsObjectStore,
    target: S3ObjectStore,
    key: str,
    names: dict[str, str | None],
    *,
    dry_run: bool,
    counts: dict[str, int],
) -> tuple[bool, dict[str, Any] | None]:
    """Copy one object unless ``target`` has it: whether ``source`` has it, and the event to report.

    An object already in ``target`` with its size is counted, not reported.
    ``names`` is the partition and file id of the row it was found by, which
    an event about a problem carries.
    """
    try:
        info = await source.stat(key)
    except ObjectNotFoundError:
        return False, None
    except ObjectOutsideStoreError:
        counts["no_object"] += 1
        return True, {"type": "no_object", "reason": "symlink_outside_data_dir", "key": key, **names}
    except ObjectStoreUnavailableError:
        raise
    except ObjectStoreError as exc:
        return True, _error(counts, key, names, exc)
    counts["objects"] += 1
    try:
        existing = await _stat_or_none(target, key)
        if existing is None:
            if dry_run:
                return True, {"type": "would_copy", "key": key, "bytes": info.size}
            try:
                async with source.open_stream(key) as stream:
                    await target.put_stream(key, _unchanged(key, stream, info), info.metadata, if_absent=True)
            except ObjectExistsError:
                # Written since it was looked up: compared like any other.
                existing = await target.stat(key)
            else:
                counts["copied"] += 1
                counts["copied_bytes"] += info.size
                return True, {"type": "copied", "key": key, "bytes": info.size}
    except ObjectStoreUnavailableError:
        raise
    except (ObjectNotFoundError, ObjectStoreError) as exc:
        # Not found: gone between the stat and the read.
        return True, _error(counts, key, names, exc)
    if existing.size == info.size:
        counts["present"] += 1
        return True, None
    counts["differs"] += 1
    return True, {"type": "differs", "key": key, **names, "bytes": info.size, "bucket_bytes": existing.size}


async def _without_a_file(
    target: S3ObjectStore, key: str, names: dict[str, str | None], *, uploads_kept: bool, counts: dict[str, int]
) -> dict[str, Any] | None:
    """Count a row whose key has no file under ``data_dir``: the event to report, if it is a problem."""
    prefix = parse_key(key).prefix
    if prefix in (UPLOADS, TMP):
        # Deleted once indexed; its markdown copy (SAVE_MARKDOWN) may stay.
        counts["not_kept"] += 1
        return None
    try:
        if await _stat_or_none(target, key) is not None:
            # Uploaded since the switch, so only ever in the bucket.
            counts["present"] += 1
            return None
    except ObjectStoreUnavailableError:
        raise
    except ObjectStoreError as exc:
        return _error(counts, key, names, exc)
    if prefix == LEGACY and not uploads_kept:
        counts["not_kept"] += 1
        return None
    counts["missing"] += 1
    return {"type": "missing", "key": key, **names}


async def _stat_or_none(store: ObjectStore, key: str) -> ObjectInfo | None:
    try:
        return await store.stat(key)
    except ObjectNotFoundError:
        return None


async def _unchanged(key: str, stream: AsyncIterable[bytes], info: ObjectInfo) -> AsyncIterator[bytes]:
    """The stream, failing at its end unless it read what ``info`` says of the file: the write then keeps nothing.

    A file stored before the object store has no SHA-256, so only its size is checked.
    """
    size = 0
    hasher = hashlib.sha256() if info.sha256 is not None else None
    async for chunk in stream:
        size += len(chunk)
        if hasher is not None:
            hasher.update(chunk)
        yield chunk
    if size != info.size or (hasher is not None and hasher.hexdigest() != info.sha256):
        raise ObjectStoreError("The file isn't the one that was stored, or changed while it was copied.", key=key)


def _error(counts: dict[str, int], key: str, names: dict[str, str | None], exc: Exception) -> dict[str, Any]:
    counts["errors"] += 1
    return {"type": "error", "key": key, **names, "message": str(exc)}


def _sidecars(key: str) -> list[str]:
    """The markdown copy a parse may have left next to the object, if a key can name one."""
    try:
        return [markdown_sidecar_key(key)]
    except InvalidObjectKeyError:
        # A tmp/ key, a sidecar itself, or a legacy name with no room for ``.md``.
        return []


def _no_key_reason(row: dict[str, str | None]) -> str:
    if row["object_key"] is not None:
        return "invalid_object_key"
    if not row["source"]:
        return "no_source"
    return "outside_data_dir"


__all__ = ["DEFAULT_PAGE_SIZE", "copy_uploads"]
