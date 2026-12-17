import asyncio
import os
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

from core.indexing import validators as core_validators
from core.models.document import Document
from core.ports.object_store import ObjectInfo, ObjectStore
from core.utils import consts, object_keys
from core.utils.exceptions import ValidationError
from di.providers import get_config
from fastapi import Depends, Form, UploadFile

FORBIDDEN_CHARS_IN_FILE_ID = set("/")


@dataclass(frozen=True, slots=True)
class StoredUpload:
    """An upload written to the object store."""

    # What the catalog row names it by (``object_key``), and the ``source`` it
    # also records, which a release before the key read
    # (decision D14 in docs/indexing_refactor_decisions.md).
    key: str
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
    ``uploads/{upload_id}{suffix}``, deleted once the last job using it settles. A fresh
    upload id per call means a replace never overwrites the object a running
    job reads. The suffix is the one the file is parsed as (``report`` sent as
    ``application/pdf`` is stored as ``….pdf``), so a path-based parser opens
    the stored file itself.

    The object carries no metadata: the catalog keeps the filename (decision
    D17 in ``docs/indexing_refactor_decisions.md``).

    Refused before the body is read: a missing filename, and a partition or
    file id no key can hold (400). Over the size cap, 413, and the store keeps
    nothing.
    """
    basename = _upload_basename(file)
    suffix = object_keys.storable_suffix(Document.type_suffix(basename, mimetype))
    upload_id = object_keys.new_upload_id()
    # Built either way, so an id too long for a key is refused whatever
    # SAVE_UPLOADED_FILES says: a copy of the file would need one.
    original = object_keys.original_key(partition, file_id, upload_id, suffix)
    key = original if keep_original else object_keys.upload_key(upload_id, suffix)
    info = await _put_upload(store, key, file, chunk_size)
    return StoredUpload(key=key, source=store.source_for(key), sha256=info.sha256, size_bytes=info.size)


async def store_upload_to_read_once(
    file: UploadFile,
    store: ObjectStore,
    *,
    mimetype: str | None = None,
    chunk_size: int = consts.FILE_READ_CHUNK_SIZE,
) -> StoredUpload:
    """Write an upload read once, then deleted (``extractText``), under ``tmp/{uuid}{suffix}``.

    The same refusals and size cap as :func:`store_upload`. The caller deletes
    the object once it has read it.
    """
    suffix = object_keys.storable_suffix(Document.type_suffix(_upload_basename(file), mimetype))
    key = object_keys.tmp_key(suffix)
    info = await _put_upload(store, key, file, chunk_size)
    return StoredUpload(key=key, source=store.source_for(key), sha256=info.sha256, size_bytes=info.size)


async def _put_upload(store: ObjectStore, key: str, file: UploadFile, chunk_size: int) -> ObjectInfo:
    """Write the body of ``file`` under ``key``, leaving nothing there if the write fails.

    A write cancelled once the store has committed it (a filesystem write
    runs to its end in a thread) raises with the object stored, and the
    caller never learns its key: it is discarded here, as ``index_url`` does.
    """
    try:
        return await store.put_stream(key, _bounded_chunks(file, chunk_size))
    except BaseException:
        await store.discard(key)
        raise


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
