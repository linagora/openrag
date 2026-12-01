import asyncio
import errno
import hashlib
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiofiles
from core.indexing import validators as core_validators
from core.models.document import Document
from core.utils import consts
from core.utils.exceptions import ValidationError
from core.utils.filename import make_unique_filename, truncate_filename
from core.utils.logging import get_logger
from core.utils.object_keys import MAX_COMPONENT_BYTES
from di.providers import get_config
from fastapi import Depends, Form, UploadFile

FORBIDDEN_CHARS_IN_FILE_ID = set("/")

logger = get_logger()

# The longest name a file system takes is 255 bytes, and SAVE_MARKDOWN keeps
# the parsed text next to the upload under its name plus ``.md``.
_MAX_STORED_NAME_BYTES = MAX_COMPONENT_BYTES - len(".md")
# ``make_unique_filename``'s ``<ms timestamp>_<4 hex>_``.
_RANDOM_PREFIX_BYTES = len(make_unique_filename("").encode())


@dataclass(frozen=True, slots=True)
class SavedUpload:
    path: Path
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

    raw_filename = file.filename or ""
    safe_basename = raw_filename.replace("\\", "/").split("/")[-1].strip()
    if not safe_basename:
        raise ValidationError("Uploaded file must have a filename.", status_code=400)

    # Stored under the suffix it is parsed as: ``report`` sent as
    # ``application/pdf`` is saved as ``….pdf``, so ``Document.as_temporary_file``
    # hands the path-based parsers this shared-volume file instead of a
    # node-local copy that a worker on another node cannot open.
    suffix = Document.type_suffix(safe_basename, mimetype)
    added_suffix = suffix if suffix and Path(safe_basename).suffix != suffix else ""
    # The client's name is kept in the upload metadata; only the stored name is cut.
    # It is cut before the random prefix is added, so the prefix that keeps two
    # uploads of the same name apart is never cut with it.
    prefix_bytes = _RANDOM_PREFIX_BYTES if with_random_prefix else 0
    budget = _MAX_STORED_NAME_BYTES - prefix_bytes - len(added_suffix.encode())
    filename = truncate_filename(safe_basename, budget)
    filename = (make_unique_filename(filename) if with_random_prefix else filename) + added_suffix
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
    except OSError as exc:
        # Still possible on a file system whose names are shorter than 255 bytes,
        # or when the whole path is over PATH_MAX (a data_dir nested too deep: a
        # server setting, hence the warning). Nothing was created (unlinking the
        # same name would fail the same way), and retrying the same name cannot
        # succeed, so it is not a 500.
        if exc.errno == errno.ENAMETOOLONG:
            logger.warning(
                "Upload path refused as too long",
                name_bytes=len(file_path.name.encode()),
                path_bytes=len(str(file_path).encode()),
            )
            raise ValidationError("The file name is too long to be stored.", status_code=400) from exc
        file_path.unlink(missing_ok=True)
        raise
    except BaseException:
        # Remove the partially written file before propagating.
        file_path.unlink(missing_ok=True)
        raise

    return SavedUpload(
        path=file_path,
        sha256=hasher.hexdigest() if hasher is not None else "",
        size_bytes=total,
    )
