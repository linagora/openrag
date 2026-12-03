"""Finding uploaded originals no catalog row references (``scripts/find_orphan_originals.py``).

Files deleted before their originals went with them, a cleanup the process
stopped before it ended, and a failed job's ``.md`` copy with
``SAVE_UPLOADED_FILES=false`` all leave objects in the upload store that no
row references. :func:`scan_orphan_originals` lists them and, with
``delete``, removes them.

Only uploads are considered, ``.md`` copies included: every object the upload
store holds under ``originals/``, ``uploads/`` and ``tmp/``, and, from before
the store, the ``legacy/`` objects of the files that were directly under
``data_dir`` with the prefix every upload got in their name
(``1713700000000_a1b2_report.pdf``). Anything else is never listed. An
object counts as referenced when a row names it by any of its sources
(:meth:`ObjectStore.sources_for`): on S3, its key or the ``data_dir`` path it
was copied from.

Four rules keep the delete safe:

* **Old enough.** An upload is on disk before its job writes its row, so a
  file younger than ``min_age_seconds`` is skipped.
* **No job left behind.** A job still queued or running past that age would
  lose its upload, and a job's record doesn't name its file, so nothing is
  deleted while a job created before the cutoff hasn't settled. Job records
  are written best effort: one whose write failed isn't seen.
* **The catalog must know this store.** When no upload in it, young ones
  included, is referenced at all, the scan most likely runs with another
  ``DATA_DIR``, bucket or database than the API, and nothing is deleted.
* **A failed check fails the scan** instead of reporting files as
  unreferenced. :class:`OriginalsCleaner` checks each file again just before
  deleting it, and a failure there fails the scan too. Only the files
  listed are deleted: a ``.md`` copy younger than its upload stays, and so
  does one whose upload became referenced meanwhile.
"""

from __future__ import annotations

import math
import os
import re
import time
from datetime import UTC, datetime, timedelta
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any

from core.ports.object_store import ListedObject, ObjectStore
from core.utils.exceptions import InvalidObjectKeyError
from core.utils.object_keys import LEGACY, ORIGINALS, TMP, UPLOADS, parse_key
from services.storage.fs_object_store import FsObjectStore
from services.storage.originals import DEFAULT_BATCH_SIZE, MARKDOWN_SUFFIX, OriginalsCleaner

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from core.ports.document_repo import DocumentRepository
    from core.ports.job_repo import JobRepository

# How uploads were named before the object store: a millisecond timestamp and four hex digits.
UPLOAD_NAME = re.compile(r"\d{13}_[0-9a-f]{4}_.")
# Below an hour, an upload still waiting in the queue could be taken for an orphan.
MIN_AGE_SECONDS_FLOOR = 3600.0
# A job is created once its upload is on disk, moments later: one created
# this long after the cutoff can still own an upload older than it.
JOB_AFTER_UPLOAD = timedelta(minutes=10)


class OrphanScanRefused(RuntimeError):
    """``delete`` was asked where the catalog doesn't seem to know the store."""


def validate_min_age(min_age_seconds: float) -> None:
    if not (math.isfinite(min_age_seconds) and min_age_seconds >= MIN_AGE_SECONDS_FLOOR):
        raise ValueError("The minimum age must be finite and at least one hour")


async def scan_orphan_originals(
    document_repo: DocumentRepository,
    store: ObjectStore | str | os.PathLike[str],
    *,
    min_age_seconds: float,
    delete: bool = False,
    job_repo: JobRepository | None = None,
    now: float | None = None,
    batch_size: int = DEFAULT_BATCH_SIZE,
) -> AsyncIterator[dict[str, Any]]:
    """Yield one ``orphan`` event per unreferenced upload, then a ``summary``.

    ``store`` is the upload store; a directory stands for the filesystem
    store over it. With ``delete`` (which needs ``job_repo``), the orphans
    listed are deleted once the scan is complete. Raises
    :class:`OrphanScanRefused` instead when no upload is referenced or a job
    old enough to own one hasn't settled, and lets a failed catalog check or
    listing propagate.
    """
    validate_min_age(min_age_seconds)
    if delete and job_repo is None:
        raise ValueError("Deleting orphans needs the job repository, to spare the uploads of unsettled jobs")
    if not isinstance(store, ObjectStore):
        store = FsObjectStore(store)
    location = _location(store)
    cutoff = (time.time() if now is None else now) - min_age_seconds
    uploads, young = await _uploads_by_age(store, cutoff)

    orphans: list[str] = []
    orphan_bytes = 0
    referenced_count = 0
    for start in range(0, len(uploads), batch_size):
        batch = uploads[start : start + batch_size]
        names = {listed.key: _names(store, listed.key) for listed in batch}
        referenced = await document_repo.referenced_sources(
            list(dict.fromkeys(name for each in names.values() for name in each))
        )
        for listed in batch:
            if any(name in referenced for name in names[listed.key]):
                referenced_count += 1
                continue
            orphans.append(listed.key)
            orphan_bytes += listed.size
            yield {
                "type": "orphan",
                # The source a row would name it by: on the filesystem, its path.
                "path": store.source_for(listed.key),
                "key": listed.key,
                "bytes": listed.size,
                "modified": listed.modified.astimezone(UTC).isoformat(),
            }

    deleted: int | None = None
    if delete:
        young_names = [name for listed in young for name in _names(store, listed.key)]
        if orphans and referenced_count == 0 and not await _any_referenced(document_repo, young_names, batch_size):
            raise OrphanScanRefused(
                f"No upload in {location} is referenced by the catalog, so the upload store or the database "
                "probably differ from the API's. Run this where the API runs. Nothing was deleted."
            )
        if orphans:
            assert job_repo is not None
            jobs_before = datetime.fromtimestamp(cutoff, UTC) + JOB_AFTER_UPLOAD
            if unsettled := await job_repo.count_unsettled_jobs(created_before=jobs_before):
                raise OrphanScanRefused(
                    f"{unsettled} indexing job(s) created before {jobs_before.isoformat()} haven't settled, and "
                    "the upload such a job reads has no catalog row yet. Nothing was deleted; run again once "
                    "they have."
                )
        await OriginalsCleaner(document_repo, store, batch_size=batch_size).delete_unreferenced(
            [store.source_for(key) for key in orphans], with_sidecars=False, strict=True
        )
        deleted = 0
        for key in orphans:
            deleted += not await store.exists(key)

    yield {
        "type": "summary",
        "store": location,
        "uploads": len(uploads) + len(young),
        "young": len(young),
        "referenced": referenced_count,
        "orphans": len(orphans),
        "orphan_bytes": orphan_bytes,
        "deleted": deleted,
    }


async def _uploads_by_age(store: ObjectStore, cutoff: float) -> tuple[list[ListedObject], list[ListedObject]]:
    """The uploads in ``store`` written before ``cutoff``, and the younger ones."""
    aged: list[ListedObject] = []
    young: list[ListedObject] = []
    for prefix in (LEGACY, ORIGINALS, UPLOADS, TMP):
        async for listed in store.list_objects(prefix):
            if prefix == LEGACY and not _named_like_an_upload(listed.key):
                continue
            (young if listed.modified.timestamp() > cutoff else aged).append(listed)
    aged.sort(key=lambda listed: PurePosixPath(store.source_for(listed.key)))
    return aged, young


def _named_like_an_upload(key: str) -> bool:
    """A ``legacy/`` object of a file that was directly under ``data_dir``, named like an upload."""
    name = parse_key(key).relative_path or ""
    return "/" not in name and UPLOAD_NAME.match(name) is not None


def _names(store: ObjectStore, key: str) -> list[str]:
    """Every source that keeps ``key``'s object: its own, and for a ``.md`` copy its upload's."""
    names = store.sources_for(key)
    if key.endswith(MARKDOWN_SUFFIX):
        # A ``.md`` copy stays while the upload it was parsed from is referenced.
        try:
            names = [*names, *store.sources_for(key.removesuffix(MARKDOWN_SUFFIX))]
        except InvalidObjectKeyError:
            pass
    return names


def _location(store: ObjectStore) -> str:
    """Where the store keeps its objects, for the summary and the refusal."""
    inner = getattr(store, "inner", store)
    if (root := getattr(inner, "root", None)) is not None:
        return str(root)
    if (bucket := getattr(inner, "bucket", None)) is not None:
        return f"s3://{bucket}"
    return type(inner).__name__


async def _any_referenced(document_repo: DocumentRepository, sources: list[str], batch_size: int) -> bool:
    for start in range(0, len(sources), batch_size):
        if await document_repo.referenced_sources(sources[start : start + batch_size]):
            return True
    return False


__all__ = [
    "JOB_AFTER_UPLOAD",
    "MIN_AGE_SECONDS_FLOOR",
    "OrphanScanRefused",
    "scan_orphan_originals",
    "validate_min_age",
]
