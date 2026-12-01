"""Authorized source-file download, keyed by chunk id.

Serving ``DATA_DIR`` as a static mount would expose every tenant's source
documents to any authenticated caller who learned a filename (from a source
``file_url``, logs, or a since-revoked membership). Instead, this route mirrors
``/extract``'s partition-membership check, then serves the original its file's
catalog row names: the row's ``source``, read back as a key of the upload store
(a ``source`` the store doesn't keep is a 404), never the chunk's, so a copy
serves its own original. The URL lives under ``/static`` so the middleware's
browser ``?token=`` access works the same way.

The bytes are streamed through the store, one range at a time when asked:
Chainlit's audio and video players seek with ``Range`` requests. With
``S3_PRESIGN_DOWNLOADS``, a store that can sign a URL is read by the browser
instead: the answer is a redirect to a URL of the object, signed for a few
minutes with the same type and disposition headers, and the store answers the
ranges.
"""

import mimetypes
from collections.abc import AsyncIterator
from pathlib import PurePosixPath
from urllib.parse import quote

from api.dependencies.auth import current_user_or_admin_partitions_list
from core.indexing.validators import validate_file_id
from core.ports.object_store import ByteRange, ObjectInfo, ObjectStore
from core.utils.exceptions import ObjectNotFoundError, ObjectStoreError, ValidationError
from core.utils.logging import get_logger
from core.utils.object_keys import suffix_of
from di.providers import get_config, get_conversion_service, get_upload_store
from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import RedirectResponse, StreamingResponse

logger = get_logger()

router = APIRouter()


@router.get("/static/{extract_id}", name="download_source")
async def download_source(
    extract_id: str,
    request: Request,
    user_partitions=Depends(current_user_or_admin_partitions_list),
    service=Depends(get_conversion_service),
    store: ObjectStore = Depends(get_upload_store),
    config=Depends(get_config),
):
    """Download the source document a chunk came from, authorized by partition."""
    log = logger.bind(extract_id=extract_id)
    try:
        extract_id = validate_file_id(extract_id)
    except ValidationError as exc:
        raise HTTPException(status_code=exc.status_code or status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    chunk = await service.get_chunk(extract_id)
    if chunk is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="File not found.")

    metadata = chunk.get("metadata", {})
    chunk_partition = metadata.get("partition")
    if chunk_partition not in user_partitions and user_partitions != ["all"]:
        log.warning("User does not have access to this file.")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User does not have access to this file.",
        )

    file_id = metadata.get("file_id")
    record = await service.get_file_metadata(file_id, chunk_partition) if file_id else None
    source = (record or {}).get("source")
    key = store.key_for_source(source) if isinstance(source, str) else None
    if key is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="File not found.")
    try:
        info = await store.stat(key)
    except (ObjectNotFoundError, ObjectStoreError) as exc:
        # A missing original, or a path the filesystem store refuses (one
        # that leaves data_dir through a symlink): never served.
        log.bind(error=str(exc)).warning("The file's original is missing or can't be read.")
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="File not found.") from exc

    filename = _save_as_name(record.get("filename") or PurePosixPath(source).name, info.key)
    media_type, disposition = _served_as(info.key, filename)
    s3 = config.upload_store.s3
    if s3.presign_downloads:
        try:
            url = await store.presign_get(
                info.key,
                s3.presign_ttl_seconds,
                content_type=_declared_type(media_type),
                content_disposition=disposition,
            )
        except ObjectStoreError as exc:
            log.bind(error=str(exc)).warning("Couldn't sign a download URL; the API serves the file.")
            url = None
        if url:
            # Signed for this user's request only: no cache may keep or share it.
            return RedirectResponse(
                url, status_code=status.HTTP_302_FOUND, headers={"Cache-Control": "private, no-store"}
            )
    return _object_response(store, info, media_type, disposition, request)


def _save_as_name(filename: str, key: str) -> str:
    """The catalog filename, ending with the suffix the file was stored as.

    ``report`` sent as ``application/pdf`` was stored, and is served, as a PDF:
    "Save as" offers ``report.pdf``, as it did when the name on disk was the
    download name.
    """
    suffix = suffix_of(key)
    if suffix and not filename.lower().endswith(suffix.lower()):
        return filename + suffix
    return filename


def _served_as(key: str, filename: str) -> tuple[str | None, str]:
    """The media type and ``Content-Disposition`` the object is served with.

    Served inline (not as an attachment) so browser viewers can render the
    source in place: the Chainlit source preview embeds this URL in cl.Pdf /
    cl.Image / cl.Video / cl.Audio elements. Inline only for media types that
    cannot execute script in the app's origin: HTML / SVG / etc. stay
    ``attachment`` so a crafted indexed file can't turn this same-origin route
    into a stored-XSS vector. The type comes from the suffix the file was
    stored under, the one it was parsed as (``memo`` sent as ``audio/mpeg`` is
    an .mp3), else from its name. ``filename`` is the "Save as" name
    (:func:`_save_as_name`).
    """
    media_type = mimetypes.guess_type(f"x{suffix_of(key)}")[0] or mimetypes.guess_type(filename)[0]
    inline_ok = bool(media_type) and (
        media_type == "application/pdf"
        or media_type.startswith(("audio/", "video/"))
        or (media_type.startswith("image/") and media_type != "image/svg+xml")
    )
    return media_type, _content_disposition("inline" if inline_ok else "attachment", filename)


def _declared_type(media_type: str | None) -> str:
    """The ``Content-Type`` this route sends for ``media_type``, for a signed URL to send the same.

    Starlette declares UTF-8 for a text type.
    """
    if media_type is None:
        return "application/octet-stream"
    if media_type.startswith("text/") and "charset=" not in media_type.lower():
        return f"{media_type}; charset=utf-8"
    return media_type


def _object_response(
    store: ObjectStore, info: ObjectInfo, media_type: str | None, disposition: str, request: Request
) -> StreamingResponse:
    """The object, or the one range of it the request asks for, with the download headers.

    ``X-Content-Type-Options: nosniff`` stops the browser from reading the body
    as another type than the one declared. A signed URL is answered by the
    store, without it, from the store's origin, not the app's.
    """
    headers = {
        "Accept-Ranges": "bytes",
        "Content-Disposition": disposition,
        "X-Content-Type-Options": "nosniff",
    }
    if info.sha256:
        headers["ETag"] = f'"{info.sha256}"'
    byte_range = _requested_range(request, info.size, headers.get("ETag"))
    if byte_range is None:
        status_code, length = status.HTTP_200_OK, info.size
    else:
        offset, length = byte_range.resolve(info.size)
        status_code = status.HTTP_206_PARTIAL_CONTENT
        headers["Content-Range"] = f"bytes {offset}-{offset + length - 1}/{info.size}"
    headers["Content-Length"] = str(length)
    return StreamingResponse(
        _read(store, info.key, byte_range),
        status_code=status_code,
        media_type=media_type or "application/octet-stream",
        headers=headers,
    )


async def _read(store: ObjectStore, key: str, byte_range: ByteRange | None) -> AsyncIterator[bytes]:
    async with store.open_stream(key, byte_range) as chunks:
        async for chunk in chunks:
            yield chunk


def _requested_range(request: Request, size: int, etag: str | None) -> ByteRange | None:
    """The one byte range ``Range`` asks for, or ``None`` to send the whole object.

    As Starlette's ``FileResponse`` answered it: a malformed header is 400, a
    range starting past the end 416. Several ranges get the whole object,
    which HTTP allows, and so does an ``If-Range`` that doesn't hold
    (:func:`_if_range_holds`).
    """
    header = request.headers.get("range")
    if not header:
        return None
    if_range = request.headers.get("if-range")
    if if_range is not None and not _if_range_holds(if_range, etag):
        return None
    units, sep, spec = header.partition("=")
    if not sep or units.strip().lower() != "bytes":
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Malformed Range header.")
    ranges: list[tuple[int, int]] = []
    for part in (part.strip() for part in spec.split(",")):
        start_text, dash, end_text = part.partition("-")
        if not dash or not (start_text.strip() or end_text.strip()):
            continue
        try:
            if start_text.strip():
                start = int(start_text)
                end = int(end_text) if end_text.strip() else size - 1
            else:
                # The last N bytes; more than the object is all of it.
                start, end = max(size - int(end_text), 0), size - 1
        except ValueError:
            continue
        ranges.append((start, end))
    if not ranges:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Malformed Range header.")
    if any(not 0 <= start < size for start, _ in ranges):
        raise HTTPException(
            status_code=status.HTTP_416_REQUESTED_RANGE_NOT_SATISFIABLE,
            detail="Requested range not satisfiable.",
            headers={"Content-Range": f"bytes */{size}"},
        )
    if any(start > end for start, end in ranges):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Malformed Range header.")
    if len(ranges) > 1:
        return None
    start, end = ranges[0]
    return ByteRange(start, min(end, size - 1))


def _if_range_holds(if_range: str, etag: str | None) -> bool:
    """Whether an ``If-Range`` validator lets the range be served (RFC 9110, 13.1.5).

    An entity tag holds only when it is strong and equals the ETag served, the
    strong comparison ``If-Range`` requires. The ETag served is always strong,
    so equality is that comparison: a weak tag (``W/"..."``) never holds, not
    even on the same hash. A date holds only when it equals the
    ``Last-Modified`` a 200 would carry, and this route sends none, so a date
    never holds. Neither does any validator for an object served without an
    ETag. When the validator doesn't hold, the ``Range`` is ignored and the
    whole object is sent.
    """
    return etag is not None and if_range.strip() == etag


def _content_disposition(disposition: str, filename: str) -> str:
    """``Content-Disposition`` as Starlette's ``FileResponse`` writes it."""
    quoted = quote(filename)
    if quoted != filename:
        return f"{disposition}; filename*=utf-8''{quoted}"
    return f'{disposition}; filename="{filename}"'
