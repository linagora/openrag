import asyncio
import hashlib
import os
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiofiles
from core.indexing import validators as core_validators
from core.models.document import Document
from core.ports.object_store import ObjectStore
from core.utils import consts, object_keys
from core.utils.exceptions import ValidationError
from core.utils.filename import make_unique_filename
from core.utils.logging import get_logger
from di.providers import get_config
from fastapi import Depends, Form, UploadFile

FORBIDDEN_CHARS_IN_FILE_ID = set("/")

logger = get_logger()


@dataclass(frozen=True, slots=True)
class SavedUpload:
    path: Path
    sha256: str
    size_bytes: int


@dataclass(frozen=True, slots=True)
class StoredUpload:
    """An upload written to the object store."""

    key: str
    # What the catalog row records for it: the store maps it back to ``key``
    # (decision D14 in docs/indexing_refactor_decisions.md).
    source: str
    sha256: str
    size_bytes: int


def _max_upload_size_bytes() -> int:
    """Maximum accepted upload size in bytes, resolved at call time.

    Streamed writes are bounded so a single request cannot exhaust disk/RAM
    (the per-user quota limits file count, not bytes). 0 or negative disables
    the limit. Override with ``MAX_UPLOAD_SIZE_MB``.

    Read lazily rather than at import: ``api.main`` imports the admin routers
    (and therefore this module) before it calls ``load_config()`` /
    ``load_dotenv()``, so evaluating at import would ignore a
    ``MAX_UPLOAD_SIZE_MB`` set in ``.env`` and silently use the default.
    """
    return int(os.getenv("MAX_UPLOAD_SIZE_MB", "1024")) * 1024 * 1024


async def validate_file_id(file_id: str):
    return core_validators.validate_file_id(file_id, FORBIDDEN_CHARS_IN_FILE_ID)


async def validate_metadata(metadata: Any | None = Form(None)):
    return core_validators.parse_metadata(metadata)


async def validate_file_format(
    file: UploadFile,
    metadata: dict = Depends(validate_metadata),
    config=Depends(get_config),
):
    accepted_file_formats = config.loader.file_loaders.model_dump().keys()
    mimetypes = config.loader.mimetypes.to_dict()
    core_validators.validate_file_format(
        filename=file.filename,
        accepted_formats=accepted_file_formats,
        accepted_mimetypes=mimetypes.keys(),
        mimetype=metadata.get("mimetype"),
    )
    # The extension, or the mimetype standing in for an unknown one, selects
    # the parser, so check the bytes agree with it before the body is written
    # to disk or a task is queued. Reads only the head and rewinds, leaving the
    # streamed save below unaffected.
    extension = Document.type_extension(file.filename, metadata.get("mimetype"))
    head = await file.read(core_validators.CONTENT_SNIFF_BYTES)
    await file.seek(0)
    core_validators.validate_content_matches_extension(extension, head)
    # An OOXML package is settled by the archive's central directory, at the end
    # of the file, so the head cannot decide it. The multipart body is already
    # buffered by the time a dependency runs, so the whole upload is readable
    # here. Off the loop: reading the directory of an attacker-supplied archive
    # is unbounded work, and a spooled upload that rolled over is a file on disk.
    await asyncio.to_thread(core_validators.validate_ooxml_package, extension, file.file)
    return file


async def store_upload(
    file: UploadFile,
    store: ObjectStore,
    *,
    partition: str,
    file_id: str,
    keep_original: bool,
    mimetype: str | None = None,
    chunk_size: int = consts.FILE_READ_CHUNK_SIZE,
) -> StoredUpload:
    """Write an upload to ``store`` under a fresh key, hashing it on the way.

    With ``keep_original`` (``SAVE_UPLOADED_FILES``) the key is
    ``originals/{partition}/{file_id}/{upload_id}{suffix}``, otherwise
    ``uploads/{upload_id}{suffix}``, deleted once its job settles. A fresh
    upload id per call means a replace never overwrites the object a running
    job reads. The suffix is the one the file is parsed as (``report`` sent as
    ``application/pdf`` is stored as ``….pdf``), so a path-based parser opens
    the stored file itself.

    The object carries no metadata: the catalog keeps the filename (decision
    D15 in ``docs/indexing_refactor_decisions.md``).

    Refused before the body is read: a missing filename, and a partition or
    file id no key can hold (400). Over the size cap, 413, and the store keeps
    nothing.
    """
    basename = _upload_basename(file)
    suffix = Document.type_suffix(basename, mimetype)
    upload_id = object_keys.new_upload_id()
    # Built either way, so an id too long for a key is refused whatever
    # SAVE_UPLOADED_FILES says: a copy of the file would need one.
    original = object_keys.original_key(partition, file_id, upload_id, suffix)
    key = original if keep_original else object_keys.upload_key(upload_id, suffix)
    info = await store.put_stream(key, _bounded_chunks(file, chunk_size))
    return StoredUpload(key=key, source=store.source_for(key), sha256=info.sha256, size_bytes=info.size)


async def discard_upload(store: ObjectStore, key: str) -> None:
    """Delete an upload no task will read. Best effort: a failure is logged.

    Shielded, so a request cancelled meanwhile (a client that went away)
    still deletes it.
    """
    deleting = asyncio.ensure_future(store.delete(key))
    deleting.add_done_callback(lambda task: _log_discard_failure(task, key))
    try:
        await asyncio.shield(deleting)
    except (Exception, asyncio.CancelledError):  # noqa: BLE001 - logged by the callback; the caller's error wins
        pass


def _log_discard_failure(task: asyncio.Future, key: str) -> None:
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.bind(key=key, error=str(exc)).warning("Could not delete a rejected upload; the orphan script finds it.")


def _upload_basename(file: UploadFile) -> str:
    raw_filename = file.filename or ""
    basename = raw_filename.replace("\\", "/").split("/")[-1].strip()
    if not basename:
        raise ValidationError("Uploaded file must have a filename.", status_code=400)
    return basename


async def _bounded_chunks(file: UploadFile, chunk_size: int) -> AsyncIterator[bytes]:
    """The body of ``file``, raising 413 once it passes the size cap."""
    max_bytes = _max_upload_size_bytes()
    total = 0
    while chunk := await file.read(chunk_size):
        total += len(chunk)
        if max_bytes > 0 and total > max_bytes:
            raise ValidationError(
                f"File exceeds the maximum allowed size of {max_bytes // (1024 * 1024)} MB.",
                status_code=413,
            )
        yield chunk


async def save_file_to_disk(
    file: UploadFile,
    dest_dir: Path,
    chunk_size: int = consts.FILE_READ_CHUNK_SIZE,
    with_random_prefix: bool = False,
    mimetype: str | None = None,
) -> Path:
    """Save an uploaded file to disk in chunks and return the saved path."""
    saved = await _save_file_to_disk(
        file=file,
        dest_dir=dest_dir,
        chunk_size=chunk_size,
        with_random_prefix=with_random_prefix,
        mimetype=mimetype,
        calculate_sha256=False,
    )
    return saved.path


async def save_file_to_disk_with_sha256(
    file: UploadFile,
    dest_dir: Path,
    chunk_size: int = consts.FILE_READ_CHUNK_SIZE,
    with_random_prefix: bool = False,
    mimetype: str | None = None,
) -> SavedUpload:
    """Save an upload and calculate its SHA-256 digest in the same pass."""
    return await _save_file_to_disk(
        file=file,
        dest_dir=dest_dir,
        chunk_size=chunk_size,
        with_random_prefix=with_random_prefix,
        mimetype=mimetype,
        calculate_sha256=True,
    )


async def _save_file_to_disk(
    *,
    file: UploadFile,
    dest_dir: Path,
    chunk_size: int,
    with_random_prefix: bool,
    mimetype: str | None,
    calculate_sha256: bool,
) -> SavedUpload:
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_dir = dest_dir.resolve()

    safe_basename = _upload_basename(file)

    filename = make_unique_filename(safe_basename) if with_random_prefix else safe_basename
    # Stored under the suffix it is parsed as: ``report`` sent as
    # ``application/pdf`` is saved as ``….pdf``, so ``Document.as_temporary_file``
    # hands the path-based parsers this shared-volume file instead of a
    # node-local copy that a worker on another node cannot open.
    suffix = Document.type_suffix(safe_basename, mimetype)
    if suffix and Path(filename).suffix != suffix:
        filename += suffix
    file_path = (dest_dir / filename).resolve()
    try:
        file_path.relative_to(dest_dir)
    except ValueError:
        raise ValidationError("Uploaded filename resolves outside destination directory.", status_code=400)

    max_bytes = _max_upload_size_bytes()
    total = 0
    hasher = hashlib.sha256() if calculate_sha256 else None
    try:
        async with aiofiles.open(file_path, "wb") as buffer:
            while True:
                chunk = await file.read(chunk_size)
                if not chunk:
                    break
                total += len(chunk)
                if max_bytes > 0 and total > max_bytes:
                    raise ValidationError(
                        f"File exceeds the maximum allowed size of {max_bytes // (1024 * 1024)} MB.",
                        status_code=413,
                    )
                if hasher is not None:
                    hasher.update(chunk)
                await buffer.write(chunk)
    except BaseException:
        # Remove the partially written file before propagating.
        file_path.unlink(missing_ok=True)
        raise

    return SavedUpload(
        path=file_path,
        sha256=hasher.hexdigest() if hasher is not None else "",
        size_bytes=total,
    )
