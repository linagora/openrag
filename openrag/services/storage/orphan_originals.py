"""Finding uploaded originals no catalog row references (``scripts/find_orphan_originals.py``).

Files deleted before their originals went with them, a cleanup the process
stopped before it ended, and a failed job's ``.md`` copy with
``SAVE_UPLOADED_FILES=false`` all leave files under ``paths.data_dir`` that
no row references. :func:`scan_orphan_originals` lists them and, with
``delete``, removes them.

Only uploads are considered, ``.md`` copies included: every object the upload
store wrote under ``originals/``, ``uploads/`` and ``tmp/`` (its key read back
from the path; the store's hidden metadata and temporary files are not
objects), and, from before the store, the regular files directly under
``data_dir`` whose name carries the prefix every upload got
(``1713700000000_a1b2_report.pdf``). Anything else there is never listed.
Each is checked against the catalog by its key, as the cleaner checks it
(:meth:`DocumentRepository.referenced_object_keys`).

The scan walks the filesystem store's directory itself: another store
(S3) needs its own listing.

Four rules keep the delete safe:

* **Old enough.** An upload is on disk before its job writes its row, and a
  copy's object before the copy writes its, so a file younger than
  ``min_age_seconds`` is skipped.
* **No job left behind.** A job still queued or running past that age would
  lose its upload, and a job's record doesn't name its file, so nothing is
  deleted while a job created before the cutoff hasn't settled. Job records
  are written best effort: one whose write failed isn't seen. A copy has no
  job: only the age spares one still running.
* **The catalog must know this directory.** When no upload under
  ``data_dir``, young ones included, is referenced at all, the scan most
  likely runs with another ``DATA_DIR`` or database than the API, and nothing
  is deleted.
* **A failed check fails the scan** instead of reporting files as
  unreferenced. :class:`OriginalsCleaner` checks each file again just before
  deleting it, and a failure there fails the scan too. Only the files
  listed are deleted: a ``.md`` copy younger than its upload stays, and so
  does one whose upload became referenced meanwhile.
"""

from __future__ import annotations

import asyncio
import math
import os
import re
import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from stat import S_ISREG
from typing import TYPE_CHECKING, Any

from core.utils.object_keys import ORIGINALS, TMP, UPLOADS, key_for_path
from services.storage.fs_object_store import FsObjectStore
from services.storage.originals import DEFAULT_BATCH_SIZE, OriginalsCleaner, parsed_from_key

if TYPE_CHECKING:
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
    """``delete`` was asked where the catalog doesn't seem to know ``data_dir``."""


def validate_min_age(min_age_seconds: float) -> None:
    if not (math.isfinite(min_age_seconds) and min_age_seconds >= MIN_AGE_SECONDS_FLOOR):
        raise ValueError("The minimum age must be finite and at least one hour")


async def scan_orphan_originals(
    document_repo: DocumentRepository,
    data_dir: str | os.PathLike[str],
    *,
    min_age_seconds: float,
    delete: bool = False,
    job_repo: JobRepository | None = None,
    now: float | None = None,
    batch_size: int = DEFAULT_BATCH_SIZE,
) -> AsyncIterator[dict[str, Any]]:
    """Yield one ``orphan`` event per unreferenced upload, then a ``summary``.

    With ``delete`` (which needs ``job_repo``), the orphans listed are deleted
    once the scan is complete. Raises :class:`OrphanScanRefused` instead when
    no upload is referenced or a job old enough to own one hasn't settled, and
    lets a failed catalog check propagate.
    """
    validate_min_age(min_age_seconds)
    if delete and job_repo is None:
        raise ValueError("Deleting orphans needs the job repository, to spare the uploads of unsettled jobs")
    root = Path(data_dir).resolve()
    cutoff = (time.time() if now is None else now) - min_age_seconds
    uploads, young = await asyncio.to_thread(_uploads_by_age, root, cutoff)
    store = FsObjectStore(root)

    orphans: list[str] = []
    orphan_bytes = 0
    referenced_count = 0
    for start in range(0, len(uploads), batch_size):
        batch = uploads[start : start + batch_size]
        sources = [str(path) for path, _ in batch]
        referenced = await _referenced(document_repo, store, [_key(source, root) for source in sources])
        for (_, stat), source in zip(batch, sources, strict=True):
            if _key(source, root) in referenced:
                referenced_count += 1
                continue
            orphans.append(source)
            orphan_bytes += stat.st_size
            yield {
                "type": "orphan",
                "path": source,
                "bytes": stat.st_size,
                "modified": datetime.fromtimestamp(stat.st_mtime, UTC).isoformat(),
            }

    deleted: int | None = None
    if delete:
        if orphans and referenced_count == 0 and not await _any_referenced(document_repo, store, young, batch_size):
            raise OrphanScanRefused(
                f"No upload under {root} is referenced by the catalog, so DATA_DIR or the database "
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
            [_key(source, root) for source in orphans], with_sidecars=False, strict=True
        )
        deleted = await asyncio.to_thread(lambda: sum(not Path(source).exists() for source in orphans))

    yield {
        "type": "summary",
        "data_dir": str(root),
        "uploads": len(uploads) + len(young),
        "young": len(young),
        "referenced": referenced_count,
        "orphans": len(orphans),
        "orphan_bytes": orphan_bytes,
        "deleted": deleted,
    }


def _uploads_by_age(root: Path, cutoff: float) -> tuple[list[tuple[Path, os.stat_result]], list[str]]:
    """The uploads under ``root`` modified before ``cutoff``, and the younger ones."""
    aged: list[tuple[Path, os.stat_result]] = []
    young: list[str] = []

    def sort(path: str, stat: os.stat_result) -> None:
        if stat.st_mtime > cutoff:
            young.append(path)
        else:
            aged.append((Path(path), stat))

    # Stored before the object store: directly under root, named like an upload.
    with os.scandir(root) as entries:
        for entry in entries:
            # A name no key can carry (a backslash, a control character) is skipped.
            if (
                UPLOAD_NAME.match(entry.name)
                and entry.is_file(follow_symlinks=False)
                and key_for_path(entry.path, root) is not None
            ):
                if (stat := _lstat(entry.path)) is not None:
                    sort(entry.path, stat)
    # Stored by the object store: every key under its prefixes. A symlinked
    # prefix or directory is not followed.
    for prefix in (ORIGINALS, UPLOADS, TMP):
        top = root / prefix
        if top.is_symlink() or not top.is_dir():
            continue
        for directory, subdirectories, names in os.walk(top):
            subdirectories[:] = [name for name in subdirectories if not name.startswith(".")]
            for name in names:
                path = os.path.join(directory, name)
                # Hidden names are the store's metadata and temporary files.
                if name.startswith(".") or key_for_path(path, root) is None:
                    continue
                stat = _lstat(path)
                if stat is not None and S_ISREG(stat.st_mode):
                    sort(path, stat)
    aged.sort(key=lambda item: item[0])
    return aged, young


def _lstat(path: str) -> os.stat_result | None:
    """``os.lstat``, or ``None`` for a file deleted since it was listed: the store deletes as the scan runs."""
    try:
        return os.lstat(path)
    except FileNotFoundError:
        return None


def _key(path: str, root: Path) -> str:
    """The key of a file the scan listed: it lists only files a key names."""
    key = key_for_path(path, root)
    assert key is not None, path
    return key


async def _referenced(document_repo: DocumentRepository, store: FsObjectStore, keys: list[str]) -> set[str]:
    """The ``keys`` a row names, and the ``.md`` copies of an upload a row names."""
    parsed_from = {key: origin for key in keys if (origin := parsed_from_key(key))}
    checked = dict.fromkeys([*keys, *parsed_from.values()])
    named = await document_repo.referenced_object_keys({key: store.source_for(key) for key in checked})
    return {key for key in keys if key in named or parsed_from.get(key) in named}


async def _any_referenced(
    document_repo: DocumentRepository, store: FsObjectStore, sources: list[str], batch_size: int
) -> bool:
    for start in range(0, len(sources), batch_size):
        batch = sources[start : start + batch_size]
        keys = [key for source in batch if (key := store.key_for_source(source))]
        if await _referenced(document_repo, store, keys):
            return True
    return False


__all__ = [
    "JOB_AFTER_UPLOAD",
    "MIN_AGE_SECONDS_FLOOR",
    "OrphanScanRefused",
    "scan_orphan_originals",
    "validate_min_age",
]
