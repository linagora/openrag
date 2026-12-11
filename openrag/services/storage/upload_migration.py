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
overwritten, since after the switch the workers write there. A row is
reported, and gets no object, when:

* ``no_object``: it names nothing the S3 store reads (``reason``):
  ``outside_data_dir``, a ``source`` outside ``data_dir`` (an earlier
  ``DATA_DIR``, an ``index_url`` download once under ``/tmp``);
  ``invalid_object_key``, an ``object_key`` the store refuses or one built for
  another file; ``no_source``, a row with neither.
* ``missing``: its key names no file under ``data_dir``. An upload under
  ``uploads/`` or ``tmp/``, deleted once its job settled
  (``SAVE_UPLOADED_FILES=false``), is only counted (``not_kept``).

Objects are copied one at a time: two ``legacy/`` keys, one above the other,
can't both be written to a bucket at once (the port's contract), and a
filesystem never holds both. An outage of either store stops the run.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

from core.ports.object_store import ObjectInfo, ObjectStore
from core.utils.exceptions import (
    InvalidObjectKeyError,
    ObjectNotFoundError,
    ObjectStoreError,
    ObjectStoreUnavailableError,
)
from core.utils.object_keys import TMP, UPLOADS, markdown_sidecar_key, parse_key

DEFAULT_PAGE_SIZE = 1000

# Lists one page of file rows: (after, limit) -> rows with file_id, partition, object_key, source.
ListPage = Callable[[tuple[str, str] | None, int], Awaitable[list[dict[str, str | None]]]]


async def copy_uploads(
    list_page: ListPage,
    source: ObjectStore,
    target: ObjectStore,
    *,
    dry_run: bool = False,
    page_size: int = DEFAULT_PAGE_SIZE,
) -> AsyncIterator[dict[str, Any]]:
    """Copy the objects the catalog's rows name from ``source`` to ``target``, under the key ``target`` reads.

    ``source`` is the filesystem store over ``data_dir``, ``target`` the S3
    store given that ``data_dir`` as its ``legacy_root``. ``list_page`` is
    :meth:`DocumentRepository.list_file_locators`. Raises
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
            key = target.key_of(
                {"object_key": row["object_key"], "source": row["source"]}, partition=partition, file_id=file_id
            )
            if key is None:
                counts["no_object"] += 1
                yield {
                    "type": "no_object",
                    "reason": _no_key_reason(row),
                    "partition": partition,
                    "file_id": file_id,
                    "object_key": row["object_key"],
                    "source": row["source"],
                }
                continue
            if key in seen:
                # A copy made before copies got their own object names its source's.
                continue
            seen.add(key)
            found, event = await _copy(source, target, key, dry_run=dry_run, counts=counts)
            if not found:
                if parse_key(key).prefix in (UPLOADS, TMP):
                    # Deleted once indexed; its markdown copy (SAVE_MARKDOWN) may stay.
                    counts["not_kept"] += 1
                else:
                    counts["missing"] += 1
                    event = {"type": "missing", "key": key, "partition": partition, "file_id": file_id}
            if event is not None:
                yield event
            for sidecar in _sidecars(key):
                if sidecar not in seen:
                    seen.add(sidecar)
                    _, event = await _copy(source, target, sidecar, dry_run=dry_run, counts=counts)
                    if event is not None:
                        yield event

    yield {"type": "summary", "store": _location(target), "data_dir": _location(source), "dry_run": dry_run, **counts}


async def _copy(
    source: ObjectStore, target: ObjectStore, key: str, *, dry_run: bool, counts: dict[str, int]
) -> tuple[bool, dict[str, Any] | None]:
    """Copy one object unless ``target`` has it: whether ``source`` has it, and the event to report.

    An object already in ``target`` with its size is counted, not reported.
    """
    try:
        info = await source.stat(key)
    except ObjectNotFoundError:
        return False, None
    except ObjectStoreUnavailableError:
        raise
    except ObjectStoreError as exc:
        return True, _error(counts, key, exc)
    counts["objects"] += 1
    try:
        existing: ObjectInfo | None = await target.stat(key)
    except ObjectNotFoundError:
        existing = None
    except ObjectStoreUnavailableError:
        raise
    except ObjectStoreError as exc:
        return True, _error(counts, key, exc)
    if existing is not None:
        if existing.size == info.size:
            counts["present"] += 1
            return True, None
        counts["differs"] += 1
        return True, {"type": "differs", "key": key, "bytes": info.size, "bucket_bytes": existing.size}
    if dry_run:
        return True, {"type": "would_copy", "key": key, "bytes": info.size}
    try:
        async with source.open_stream(key) as stream:
            written = await target.put_stream(key, stream, info.metadata)
    except ObjectStoreUnavailableError:
        raise
    except ObjectNotFoundError as exc:
        # Gone between the stat and the read.
        return True, _error(counts, key, exc)
    except ObjectStoreError as exc:
        return True, _error(counts, key, exc)
    if written.size != info.size or (info.sha256 is not None and written.sha256 != info.sha256):
        # The file changed while it was read: indexing wasn't stopped.
        try:
            await target.delete(key)
        except ObjectStoreUnavailableError:
            raise
        except ObjectStoreError as exc:
            return True, _error(counts, key, exc)
        return True, _error(counts, key, "The file changed while it was copied, so the copy wasn't kept.")
    counts["copied"] += 1
    counts["copied_bytes"] += written.size
    return True, {"type": "copied", "key": key, "bytes": written.size}


def _error(counts: dict[str, int], key: str, exc: Exception | str) -> dict[str, Any]:
    counts["errors"] += 1
    return {"type": "error", "key": key, "message": str(exc)}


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


def _location(store: ObjectStore) -> str:
    inner = getattr(store, "inner", store)
    if (root := getattr(inner, "root", None)) is not None:
        return os.fspath(root)
    if (bucket := getattr(inner, "bucket", None)) is not None:
        return f"s3://{bucket}"
    return type(inner).__name__


__all__ = ["DEFAULT_PAGE_SIZE", "copy_uploads"]
