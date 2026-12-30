"""The S3 ObjectStore: uploaded files in a bucket of any S3-compatible store.

A key is the object's name in the bucket, and the ``source`` a catalog row
records is the key itself. :meth:`S3ObjectStore.key_for_source` also reads the
paths under ``data_dir`` that rows recorded before the store moved to S3,
when it is given that ``data_dir``: their files are copied to the bucket under
the key the filesystem store gives them (decision D14 in
``docs/indexing_refactor_decisions.md``).

``put_stream`` sends an object of up to one part in one request, a larger one
as a multipart upload whose parts go out as the stream fills them, at most one
part in memory and nothing on disk. S3 shows a multipart upload only once it
completes, and it is aborted if the write fails or is cancelled before the
stream ends: a reader sees the object whole, with its metadata, or not at all.
The SHA-256 is computed on the way and returned, but not kept on the object:
S3 fixes an object's metadata when its upload starts, before the stream is
read, so ``stat`` gives ``sha256=None`` (decision D21 in
``docs/indexing_refactor_decisions.md``). Metadata values are percent-encoded,
since S3 sends metadata as ASCII headers.

S3 has no directories: ``legacy/a.pdf`` and ``legacy/a.pdf/b.pdf`` could both
hold an object. The port allows only one of the two, as on a filesystem, so a
write to a ``legacy/`` key first checks the keys above and under it. The check
and the write aren't atomic: the migration and the workers' markdown sidecars
never write ``legacy/`` keys at once (the port's contract).

boto3 blocks, so its calls run in thread pools: one for short calls, one for
whole-object transfers, which would otherwise hold the short calls back. They
are the process's that builds the store: a forked child builds its own.
A thread can't be stopped: a cancelled call waits for its thread
(:func:`core.utils.cancellation.wait_out`), releases what the thread opened
for it, then raises ``CancelledError``. An error's message names the key and
the reason, never the endpoint. An outage (unreachable endpoint, timeout, 5xx
answer, throttling) is an ``ObjectStoreUnavailableError``, a 503 a job is
retried on.

``local_copy`` downloads into this process's temporary directory and removes
the file on exit. The directory is removed at exit, and a process starting
removes the ones of processes that died without that.
"""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import fcntl
import hashlib
import mimetypes
import os
import shutil
import tempfile
import threading
import uuid
from collections.abc import AsyncIterable, AsyncIterator, Callable, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import IO, Any, TypeVar
from urllib.parse import quote, unquote

import boto3
import botocore.config
from boto3.exceptions import Boto3Error, RetriesExceededError
from boto3.s3.transfer import TransferConfig
from botocore.exceptions import (
    BotoCoreError,
    ClientError,
    ConnectionClosedError,
    ConnectTimeoutError,
    EndpointConnectionError,
    HTTPClientError,
    IncompleteReadError,
    ProxyConnectionError,
    ReadTimeoutError,
    ResponseStreamingError,
)
from core.observability.object_store_metrics import set_object_store_temp_bytes
from core.ports.object_store import (
    RESERVED_METADATA_PREFIX,
    ByteRange,
    ListedObject,
    ObjectInfo,
    ObjectStore,
    check_listing_prefix,
    validate_metadata,
)
from core.utils import consts
from core.utils.cancellation import wait_out
from core.utils.exceptions import (
    InvalidByteRangeError,
    InvalidObjectKeyError,
    ObjectExistsError,
    ObjectNotFoundError,
    ObjectStoreError,
    ObjectStoreUnavailableError,
)
from core.utils.logging import get_logger
from core.utils.object_keys import (
    LEGACY,
    absolute_source,
    key_for_path,
    parse_key,
    path_for_key,
    suffix_of,
    validate_key,
    validate_suffix,
)
from s3transfer.exceptions import S3DownloadFailedError

logger = get_logger()

_T = TypeVar("_T")

MIN_PART_BYTES = 5 * 1024 * 1024
# S3 takes at most 10,000 parts in an upload, each at most 5 GiB. A part is
# one more part size every 1,000 parts, so the 10,000 hold 55,000 part sizes
# (about 430 GiB with 8 MiB parts) while an ordinary write keeps small parts.
_MAX_PARTS = 10_000
_MAX_PART_BYTES = 5 * 1024 * 1024 * 1024
_PARTS_PER_STEP = 1_000
# DeleteObjects takes at most this many keys per call.
DELETE_BATCH = 1000
_NOT_FOUND_CODES = frozenset({"404", "NoSuchKey", "NotFound"})
# What a HEAD request answers for a missing key and for a missing bucket alike:
# it has no body, so botocore has only the status.
_BARE_NOT_FOUND_CODES = frozenset({"404", "NotFound"})
# A refusal to say anything about the bucket: the credentials may not ask.
_REFUSED_CODES = frozenset({"403", "AccessDenied", "AllAccessDisabled"})
_PRECONDITION_FAILED_CODES = frozenset({"412", "PreconditionFailed"})
# A store without conditional writes.
_NOT_IMPLEMENTED_CODES = frozenset({"501", "NotImplemented"})
# Seven days: the longest a SigV4 signed URL is honored.
_MAX_PRESIGN_SECONDS = 7 * 24 * 3600
_UNAVAILABLE_CODES = frozenset(
    {
        "SlowDown",
        "ServiceUnavailable",
        "InternalError",
        "RequestTimeout",
        # Throttling, as stores other than AWS name it.
        "TooManyRequests",
        "Throttling",
        "ThrottlingException",
        "RequestLimitExceeded",
    }
)
# The endpoint couldn't be reached, or the connection dropped mid-request or mid-download.
# Not SSLError: a certificate that doesn't verify won't by waiting.
_UNREACHABLE = (
    EndpointConnectionError,
    ProxyConnectionError,
    ConnectTimeoutError,
    ReadTimeoutError,
    ConnectionClosedError,
    ResponseStreamingError,
    IncompleteReadError,
    # Any other failure of the HTTP connection botocore reports.
    HTTPClientError,
)
_LOCAL_DIR_NAME = "openrag-object-store"


@dataclass(frozen=True, slots=True)
class S3StoreSettings:
    """Where the bucket is and how to talk to it. Credentials come from the environment only."""

    bucket: str
    endpoint_url: str | None = None
    region: str | None = None
    # "auto" lets botocore choose; "path" for a store that serves no
    # bucket subdomains.
    addressing_style: str = "auto"
    max_pool_connections: int = 10
    connect_timeout: float = 5.0
    read_timeout: float = 60.0
    # Botocore's adaptive retry mode, this many attempts in all.
    max_attempts: int = 5
    # Multipart part size, and the size above which a write is a multipart upload.
    # A write's parts grow by this size every 1,000 parts (S3 takes 10,000).
    part_size: int = 8 * 1024 * 1024
    # Where local copies go; the system's by default.
    temp_dir: Path | None = None
    # The endpoint presigned URLs name, when the one this process reaches the
    # store by is not the one a browser reaches it by.
    presign_endpoint_url: str | None = None

    def __post_init__(self) -> None:
        if not self.bucket:
            raise ValueError("An S3 store needs a bucket.")
        if self.part_size < MIN_PART_BYTES:
            raise ValueError(f"The part size must be at least {MIN_PART_BYTES} bytes, S3's smallest part.")
        if self.max_pool_connections < 1:
            raise ValueError("The connection pool needs at least one connection.")
        if self.max_attempts < 1:
            raise ValueError("max_attempts counts the first try: at least 1.")
        if self.addressing_style not in ("auto", "path", "virtual"):
            raise ValueError("The addressing style is auto, path or virtual.")


@dataclass(slots=True)
class _Multipart:
    """A multipart upload in progress: its id, and the parts S3 took."""

    upload_id: str
    parts: list[dict[str, Any]] = field(default_factory=list)


class S3ObjectStore(ObjectStore):
    """Objects in one S3 bucket.

    Built once per process: its thread pools and connections don't survive a
    fork, and a forked child's call raises ``ObjectStoreError`` instead of
    waiting forever. ``close`` releases them.
    """

    def __init__(
        self,
        settings: S3StoreSettings,
        *,
        legacy_root: str | os.PathLike[str] | None = None,
        session: boto3.session.Session | None = None,
        chunk_size: int = consts.FILE_READ_CHUNK_SIZE,
    ) -> None:
        self._settings = settings
        self._bucket = settings.bucket
        # The data_dir that rows recorded paths under before this store.
        self._legacy_root = Path(legacy_root).resolve() if legacy_root is not None else None
        if chunk_size < 1:
            # read(0) returns b"", which ends a stream at its first chunk.
            raise ValueError("chunk_size must be positive.")
        self._chunk_size = chunk_size
        # Each transfer thread may open up to this many connections of its own
        # (the parts of a multipart upload, of a download), beside the short calls'.
        transfer_concurrency = min(4, settings.max_pool_connections)
        config = botocore.config.Config(
            region_name=settings.region,
            max_pool_connections=settings.max_pool_connections * (1 + transfer_concurrency),
            connect_timeout=settings.connect_timeout,
            read_timeout=settings.read_timeout,
            # total_max_attempts counts the first try; botocore's max_attempts doesn't.
            retries={"mode": "adaptive", "total_max_attempts": settings.max_attempts},
            s3={"addressing_style": settings.addressing_style},
            signature_version="s3v4",
            # A checksum only where the store asks for one: by default botocore
            # adds a CRC32 trailer to every upload, which some S3-compatible
            # stores refuse.
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
        )
        session = session or boto3.session.Session()
        self._client = session.client("s3", endpoint_url=settings.endpoint_url, config=config)
        # Signs URLs only, it sends no request: SigV4 signs the host, so a URL
        # for another endpoint needs a client of that endpoint.
        self._presign_client = (
            session.client("s3", endpoint_url=settings.presign_endpoint_url, config=config)
            if settings.presign_endpoint_url and settings.presign_endpoint_url != settings.endpoint_url
            else self._client
        )
        self._transfer = TransferConfig(
            multipart_threshold=settings.part_size,
            multipart_chunksize=settings.part_size,
            max_concurrency=transfer_concurrency,
        )
        # Short calls (a HEAD, a delete, a read of a stream) and whole-object
        # transfers (an upload, a download, a copy) have pools of their own:
        # a transfer holds its thread for the whole object, and a short call
        # waiting behind it would take as long.
        self._executor = ThreadPoolExecutor(
            max_workers=settings.max_pool_connections, thread_name_prefix="s3-object-store"
        )
        self._transfers = ThreadPoolExecutor(
            max_workers=settings.max_pool_connections, thread_name_prefix="s3-object-store-transfer"
        )
        # The pools and the client are this process's: a forked child has
        # neither the pools' threads nor safe connections.
        self._pid = os.getpid()
        self._local_dir = process_temp_dir(settings.temp_dir)
        # Set once the bucket answered: a missing key is then only that.
        self._bucket_seen = False

    @property
    def bucket(self) -> str:
        return self._bucket

    def close(self) -> None:
        """Release the thread pools and the client's connections; the store can't be used afterwards.

        Calls still running finish in their threads; calls not yet started are dropped.
        """
        self._executor.shutdown(wait=False, cancel_futures=True)
        self._transfers.shutdown(wait=False, cancel_futures=True)
        self._client.close()
        if self._presign_client is not self._client:
            self._presign_client.close()

    # --- writes -----------------------------------------------------------------

    async def put_stream(
        self,
        key: str,
        stream: AsyncIterable[bytes],
        metadata: Mapping[str, str] | None = None,
        *,
        if_absent: bool = False,
    ) -> ObjectInfo:
        """Up to one part, one ``PutObject``; above, a multipart upload whose parts go out as they fill.

        The SHA-256 is computed on the way and returned, not stored: S3 fixes
        an object's metadata when its upload starts, before the stream is read
        (decision D21 in ``docs/indexing_refactor_decisions.md``). At most one
        part is held in memory; nothing goes to disk. Parts grow every 1,000
        parts, and a stream too large for S3's 10,000 fails before the last.

        With ``if_absent``, the store itself refuses to replace an object
        (``If-None-Match: *``), one written while the stream was read
        included: ``ObjectExistsError``. A store that answers that it
        doesn't implement the condition (501) gets a plain write, with a
        warning. One that ignores it replaces the object, and nothing tells.
        """
        validate_key(key)
        checked = validate_metadata(metadata)
        await self._check_nesting(key)
        extra = {"Metadata": _stored_metadata(checked), "ContentType": _content_type(key)}
        base = self._settings.part_size
        # The part the buffer fills, and its size.
        number, part_size = 1, base
        hasher = hashlib.sha256()
        size = 0
        buffer = bytearray()
        upload: _Multipart | None = None
        try:
            async for chunk in stream:
                hasher.update(chunk)
                size += len(chunk)
                rest = memoryview(chunk)
                while rest:
                    if len(buffer) == part_size:
                        # A full part, and more bytes to come: it goes out.
                        if number == _MAX_PARTS:
                            raise ObjectStoreError(
                                f"{key!r} is larger than an S3 upload's {_MAX_PARTS} parts hold.", key=key
                            )
                        if upload is None:
                            upload = await self._start_multipart(key, extra)
                        # Sent as is, then dropped: one part in memory, not a copy beside it.
                        await self._send_part(key, upload, buffer)
                        buffer = bytearray()
                        number += 1
                        part_size = _part_size(base, number)
                    room = part_size - len(buffer)
                    buffer += rest[:room]
                    rest = rest[room:]
        except BaseException as exc:
            if upload is not None:
                cancelled = await self._abort_multipart(key, upload)
                # A cancel while the abort ran wins over the stream's error.
                if cancelled is not None and not isinstance(exc, asyncio.CancelledError):
                    raise cancelled from None
            raise
        # The stream is read: from here the write completes, even if the
        # caller is cancelled, and the cancel is raised once it has.
        finish = asyncio.ensure_future(self._finish_put(key, buffer, upload, extra, if_absent=if_absent))
        cancelled = await wait_out(finish)
        if cancelled is not None:
            if not finish.cancelled() and (error := finish.exception()) is not None:
                logger.bind(key=key, error=str(error)).warning("A cancelled object store write failed.")
            raise cancelled
        finish.result()
        return ObjectInfo(key=key, size=size, sha256=hasher.hexdigest(), metadata=MappingProxyType(checked))

    async def copy(self, src: str, dst: str) -> ObjectInfo:
        validate_key(src)
        validate_key(dst)
        await self._check_nesting(dst)
        head = await self._call(src, self._client.head_object, Bucket=self._bucket, Key=src)
        stored = dict(head.get("Metadata") or {})
        # Server side, carrying the metadata the head read. Only the object
        # the head read is copied (its ETag): a source replaced in between
        # fails the copy, instead of pairing its bytes with the metadata of
        # the object it replaced. A multipart copy above 5 GiB, where a single
        # CopyObject stops: each part is pinned the same way.
        try:
            await self._call(
                src,
                self._client.copy,
                {"Bucket": self._bucket, "Key": src},
                self._bucket,
                dst,
                transfer=True,
                ExtraArgs={
                    "Metadata": stored,
                    "MetadataDirective": "REPLACE",
                    "ContentType": head.get("ContentType") or _content_type(dst),
                    "CopySourceIfMatch": head["ETag"],
                },
                Config=TransferConfig(multipart_threshold=5 * 1024**3, multipart_chunksize=512 * 1024 * 1024),
            )
        except ObjectStoreError as exc:
            # boto3's managed copy checks the ETag with a HEAD first: a bare 412.
            if _error_code(exc.__cause__) not in _PRECONDITION_FAILED_CODES:
                raise
            raise ObjectStoreError(f"{src!r} was replaced while it was copied.", key=src) from exc
        # The SHA-256 isn't kept on S3 objects (D21): a copy's is unknown too.
        return ObjectInfo(
            key=dst, size=head["ContentLength"], sha256=None, metadata=MappingProxyType(_read_metadata(stored))
        )

    async def delete(self, key: str) -> None:
        validate_key(key)
        await self._call(key, self._client.delete_object, Bucket=self._bucket, Key=key)

    async def delete_many(self, keys: Iterable[str]) -> None:
        keys = list(keys)
        for key in keys:
            # Every key is checked before anything is deleted.
            validate_key(key)
        unique = list(dict.fromkeys(keys))
        failed: list[str] = []
        # Whether every failure was an outage: then trying again may delete them.
        all_outages = True
        for start in range(0, len(unique), DELETE_BATCH):
            batch = unique[start : start + DELETE_BATCH]
            try:
                response = await self._call(
                    batch[0],
                    self._client.delete_objects,
                    Bucket=self._bucket,
                    Delete={"Objects": [{"Key": k} for k in batch], "Quiet": True},
                )
            except ObjectStoreError as exc:
                logger.bind(count=len(batch), error=str(exc)).warning("Could not delete a batch of objects.")
                failed.extend(batch)
                all_outages &= isinstance(exc, ObjectStoreUnavailableError)
                continue
            for error in response.get("Errors") or []:
                logger.bind(key=error.get("Key"), error=error.get("Code")).warning("Could not delete an object.")
                failed.append(error.get("Key"))
                all_outages &= str(error.get("Code")) in _UNAVAILABLE_CODES
        if failed:
            message = f"Could not delete {len(failed)} of {len(unique)} objects."
            if all_outages:
                raise ObjectStoreUnavailableError(message, keys=failed)
            raise ObjectStoreError(message, keys=failed)

    # --- reads ------------------------------------------------------------------

    @asynccontextmanager
    async def open_stream(self, key: str, byte_range: ByteRange | None = None) -> AsyncIterator[AsyncIterator[bytes]]:
        validate_key(key)
        params: dict[str, Any] = {"Bucket": self._bucket, "Key": key}
        if byte_range is not None:
            end = "" if byte_range.end is None else str(byte_range.end)
            params["Range"] = f"bytes={byte_range.start}-{end}"
        response = await self._call(key, self._client.get_object, **params, release=_close_body)
        body = response["Body"]
        try:
            yield self._read_chunks(key, body)
        finally:
            await self._call(key, body.close)

    @asynccontextmanager
    async def local_copy(self, key: str, suffix: str | None = None) -> AsyncIterator[Path]:
        validate_key(key)
        # The suffix the object is parsed as, at most 17 characters: a legacy
        # name's own can be as long as the name, too long after a uuid.
        wanted = suffix_of(key) if suffix is None else validate_suffix(suffix)
        target = self._local_dir / f"{uuid.uuid4().hex}{wanted}"
        # A cancel while the download runs: the thread's result is the size,
        # the file to take back is the target.
        size = await self._call(key, self._download, key, target, release=lambda _size: _remove(target), transfer=True)
        _temp_bytes_changed(size)
        try:
            yield target
        except BaseException:
            # The body's error, a cancel among them, is the one raised: a
            # failed removal is only logged, its bytes still counted.
            try:
                await self._release_temp(key, target, size)
            except ObjectStoreError as error:
                logger.bind(key=key, error=str(error)).warning("Could not remove a local copy.")
            raise
        await self._release_temp(key, target, size)

    async def stat(self, key: str) -> ObjectInfo:
        validate_key(key)
        head = await self._call(key, self._client.head_object, Bucket=self._bucket, Key=key)
        # No SHA-256: S3 objects don't keep it (D21).
        metadata = _read_metadata(head.get("Metadata") or {})
        return ObjectInfo(key=key, size=head["ContentLength"], sha256=None, metadata=MappingProxyType(metadata))

    async def exists(self, key: str) -> bool:
        validate_key(key)
        return await self._head_exists(key)

    async def presign_get(
        self,
        key: str,
        ttl_seconds: int,
        *,
        content_type: str | None = None,
        content_disposition: str | None = None,
    ) -> str | None:
        validate_key(key)
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive.")
        if ttl_seconds > _MAX_PRESIGN_SECONDS:
            # SigV4 caps a signed URL at seven days: a longer one isn't honored.
            raise ValueError(f"ttl_seconds can't exceed {_MAX_PRESIGN_SECONDS} (seven days).")
        params = {"Bucket": self._bucket, "Key": key}
        if content_type:
            params["ResponseContentType"] = content_type
        if content_disposition:
            params["ResponseContentDisposition"] = content_disposition
        # Signed locally, no request to the store; in the pool all the same,
        # since loading credentials may block (a role's, from its endpoint).
        return await self._call(
            key,
            self._presign_client.generate_presigned_url,
            "get_object",
            Params=params,
            ExpiresIn=ttl_seconds,
        )

    async def list_objects(self, prefix: str) -> AsyncIterator[ListedObject]:
        check_listing_prefix(prefix)
        params: dict[str, Any] = {"Bucket": self._bucket, "Prefix": f"{prefix}/"}
        while True:
            page = await self._call(prefix, self._client.list_objects_v2, **params)
            for item in page.get("Contents", ()):
                try:
                    key = validate_key(item["Key"])
                except InvalidObjectKeyError:
                    # Not written through the port.
                    continue
                yield ListedObject(key, int(item["Size"]), item["LastModified"])
            if not page.get("IsTruncated"):
                return
            params["ContinuationToken"] = page["NextContinuationToken"]

    # --- sources ----------------------------------------------------------------

    def sources_for(self, key: str) -> list[str]:
        sources = super().sources_for(key)
        if self._legacy_root is not None:
            # The path a row recorded under data_dir before the store moved here.
            sources.append(str(path_for_key(key, self._legacy_root)))
        return sources

    def key_for_source(self, source: str) -> str | None:
        key = super().key_for_source(source)
        if key is not None or self._legacy_root is None or not isinstance(source, str):
            return key
        # A path a row recorded under data_dir before the store moved here:
        # its file was copied under the key the filesystem store gives it.
        try:
            path = absolute_source(source)
        except OSError:
            # A relative source, and no working directory to resolve it from.
            return None
        return key_for_path(path, self._legacy_root)

    # --- helpers, on the event loop -----------------------------------------------

    async def _start_multipart(self, key: str, extra: Mapping[str, Any]) -> _Multipart:
        # A cancel while S3 opens the upload: the caller never learns its id,
        # so the abort is the thread's to send.
        def abort(response: dict[str, Any]) -> None:
            self._client.abort_multipart_upload(Bucket=self._bucket, Key=key, UploadId=response["UploadId"])

        response = await self._call(
            key, self._client.create_multipart_upload, Bucket=self._bucket, Key=key, release=abort, **extra
        )
        return _Multipart(response["UploadId"])

    async def _send_part(self, key: str, upload: _Multipart, data: bytes | bytearray) -> None:
        number = len(upload.parts) + 1
        response = await self._call(
            key,
            self._client.upload_part,
            Bucket=self._bucket,
            Key=key,
            UploadId=upload.upload_id,
            PartNumber=number,
            Body=data,
            transfer=True,
        )
        upload.parts.append({"ETag": response["ETag"], "PartNumber": number})

    async def _finish_put(
        self,
        key: str,
        tail: bytes | bytearray,
        upload: _Multipart | None,
        extra: Mapping[str, Any],
        *,
        if_absent: bool,
    ) -> None:
        """Send what the stream left: the whole object, or the last part and the completion."""
        if upload is None:
            await self._create(key, self._client.put_object, if_absent=if_absent, Body=tail, transfer=True, **extra)
            return
        try:
            await self._send_part(key, upload, tail)
            await self._create(
                key,
                self._client.complete_multipart_upload,
                if_absent=if_absent,
                UploadId=upload.upload_id,
                MultipartUpload={"Parts": upload.parts},
            )
        except BaseException as exc:
            cancelled = await self._abort_multipart(key, upload)
            if cancelled is not None and not isinstance(exc, asyncio.CancelledError):
                raise cancelled from None
            raise

    async def _create(self, key: str, func: Callable[..., Any], *, if_absent: bool, **kwargs: Any) -> None:
        """Send the request that makes the object appear; with ``if_absent``, only where the key holds none."""
        if if_absent:
            try:
                await self._call(key, func, IfNoneMatch="*", Bucket=self._bucket, Key=key, **kwargs)
                return
            except ObjectStoreError as exc:
                code = _error_code(exc.__cause__)
                if code in _PRECONDITION_FAILED_CODES:
                    raise ObjectExistsError(f"An object is already stored under {key!r}.", key=key) from exc
                if code not in _NOT_IMPLEMENTED_CODES:
                    raise
                logger.bind(key=key).warning("The S3 store has no conditional writes; written without the condition.")
        await self._call(key, func, Bucket=self._bucket, Key=key, **kwargs)

    async def _abort_multipart(self, key: str, upload: _Multipart) -> asyncio.CancelledError | None:
        """Drop the parts sent, even if the caller is cancelled meanwhile; a failure is only logged.

        Returns the cancel received meanwhile, for the caller to raise. A part
        left by a refused abort is the bucket's lifecycle rule to remove.
        """
        abort = asyncio.ensure_future(
            self._call(
                key, self._client.abort_multipart_upload, Bucket=self._bucket, Key=key, UploadId=upload.upload_id
            )
        )
        cancelled = await wait_out(abort)
        if not abort.cancelled() and (error := abort.exception()) is not None:
            logger.bind(key=key, error=str(error)).warning("Could not abort a multipart upload.")
        return cancelled

    async def _release_temp(self, key: str, path: Path, size: int) -> None:
        """Remove a local copy, and take its bytes off the gauge once it's gone, even if cancelled meanwhile."""
        removing = asyncio.ensure_future(self._call(key, _remove, path))
        cancelled = await wait_out(removing)
        if not removing.cancelled() and removing.exception() is None:
            _temp_bytes_changed(-size)
        if cancelled is not None:
            raise cancelled
        removing.result()

    async def _check_nesting(self, key: str) -> None:
        """Refuse a ``legacy/`` key with an object above or under it, as a filesystem path would."""
        if parse_key(key).prefix != LEGACY:
            return
        under = await self._call(key, self._client.list_objects_v2, Bucket=self._bucket, Prefix=f"{key}/", MaxKeys=1)
        if under.get("KeyCount", 0):
            raise ObjectStoreError(f"Objects are stored under {key!r}.", key=key)
        parts = key.split("/")
        for depth in range(2, len(parts)):
            above = "/".join(parts[:depth])
            if await self._head_exists(above):
                raise ObjectStoreError(f"An object above {key!r} is stored.", key=key)

    async def _head_exists(self, key: str) -> bool:
        try:
            await self._call(key, self._client.head_object, Bucket=self._bucket, Key=key)
        except ObjectNotFoundError:
            return False
        return True

    async def _call(
        self,
        key: str,
        func: Callable[..., _T],
        *args: Any,
        release: Callable[[_T], None] | None = None,
        transfer: bool = False,
        **kwargs: Any,
    ) -> _T:
        """Run a blocking call in a pool, the transfers' for a whole object; a boto error becomes the port's.

        A thread can't be stopped, so a call cancelled while its thread runs
        waits for it, then raises ``CancelledError``. ``release`` takes back
        what the thread opened when the cancelled caller won't.
        """
        self._check_process(key)
        loop = asyncio.get_running_loop()
        job = loop.run_in_executor(self._transfers if transfer else self._executor, lambda: func(*args, **kwargs))
        cancelled = await wait_out(job)
        if cancelled is not None:
            await self._settle_cancelled(key, job, release)
            raise cancelled
        try:
            return job.result()
        except (ClientError, BotoCoreError, Boto3Error, S3DownloadFailedError) as exc:
            error = _port_error(key, exc)
            if isinstance(error, ObjectNotFoundError) and _is_bare_not_found(exc):
                await self._check_bucket(key)
            raise error from exc
        except OSError as exc:
            # The temporary disk (a local copy): the path is
            # the server's, so it goes to the log only.
            logger.bind(key=key, error=str(exc)).warning("Local disk error in the S3 object store.")
            raise ObjectStoreError(
                f"Local disk error on {key!r}: {exc.strerror or type(exc).__name__}.", key=key
            ) from exc

    async def _check_bucket(self, key: str) -> None:
        """Tell a missing bucket from a missing key, after a HEAD that can't tell them apart.

        Raises ``ObjectStoreError`` when the bucket is missing: a misconfigured
        store, not a deleted upload. Asked until the bucket answers once. With
        credentials that may read objects but not ask about the bucket (403),
        a missing key is taken for what the HEAD said. Any other failure is
        raised, and the bucket asked about again next time: it tells nothing
        about the key.
        """
        if self._bucket_seen:
            return
        self._check_process(key)
        job = asyncio.get_running_loop().run_in_executor(
            self._executor, lambda: self._client.head_bucket(Bucket=self._bucket)
        )
        if (cancelled := await wait_out(job)) is not None:
            raise cancelled
        try:
            job.result()
        except ClientError as exc:
            if _error_code(exc) in _NOT_FOUND_CODES | {"NoSuchBucket"}:
                logger.bind(key=key).warning("The bucket of the S3 object store is missing.")
                raise ObjectStoreError(f"Object store error on {key!r}: NoSuchBucket.", key=key) from exc
            if _error_code(exc) in _REFUSED_CODES:
                # Not allowed to ask: the key's answer stands, and asking
                # again would get the same.
                self._bucket_seen = True
                return
            # An outage (retryable) or any other error: neither says whether
            # the key is missing.
            raise _port_error(key, exc) from exc
        except (BotoCoreError, Boto3Error) as exc:
            raise _port_error(key, exc) from exc
        self._bucket_seen = True

    def _check_process(self, key: str) -> None:
        """Refuse a call from a forked child, whose pools have no threads: it would never return."""
        if os.getpid() != self._pid:
            raise ObjectStoreError(f"Object store error on {key!r}: the store was built in another process.", key=key)

    async def _settle_cancelled(self, key: str, job: asyncio.Future[_T], release: Callable[[_T], None] | None) -> None:
        if job.cancelled():
            return
        if (error := job.exception()) is not None:
            logger.bind(key=key, error=str(error)).warning("A cancelled object store call failed.")
            return
        if release is None:
            return
        cleanup = asyncio.get_running_loop().run_in_executor(self._executor, release, job.result())
        await wait_out(cleanup)
        if not cleanup.cancelled() and (error := cleanup.exception()) is not None:
            logger.bind(key=key, error=str(error)).warning(
                "Could not release what a cancelled object store call acquired."
            )

    async def _read_chunks(self, key: str, body: Any) -> AsyncIterator[bytes]:
        while chunk := await self._call(key, body.read, self._chunk_size):
            yield chunk

    # --- helpers, in a thread -------------------------------------------------------

    def _download(self, key: str, target: Path) -> int:
        try:
            self._client.download_file(self._bucket, key, str(target), Config=self._transfer)
            return target.stat().st_size
        except BaseException:
            # The download's error is the one to raise: a file left behind is
            # only logged, and goes with the process directory.
            try:
                _remove(target)
            except OSError as cleanup:
                logger.bind(key=key, error=str(cleanup)).warning("Could not remove a failed download.")
            raise


def _port_error(key: str, exc: ClientError | BotoCoreError | Boto3Error | S3DownloadFailedError) -> Exception:
    """The port's error for a boto one. The message names the key and the reason, not the endpoint.

    An outage (unreachable endpoint, timeout, 5xx answer, throttling) is an
    ``ObjectStoreUnavailableError``, a 503 a job is retried on. Anything else,
    a refused credential or a missing bucket, is a plain ``ObjectStoreError``.
    boto3's managed download wraps what failed: a ``ClientError`` in
    ``S3DownloadFailedError``, dropped connections, once retried, in
    ``RetriesExceededError``.
    """
    if isinstance(exc, S3DownloadFailedError) and isinstance(exc.__context__, ClientError | BotoCoreError):
        # A download's: the object changed between its HEAD and a ranged GET (412).
        exc = exc.__context__
    if isinstance(exc, RetriesExceededError):
        logger.bind(key=key, error=str(exc.last_exception)).warning("An S3 download kept failing.")
        return ObjectStoreUnavailableError(f"Object store unreachable for {key!r}: downloads kept failing.", key=key)
    if isinstance(exc, ClientError):
        status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        code = str(exc.response.get("Error", {}).get("Code") or status)
        if code in _NOT_FOUND_CODES:
            return ObjectNotFoundError(f"No object under {key!r}.")
        if code == "InvalidRange":
            return InvalidByteRangeError(f"The byte range asked of {key!r} starts past its end.")
        logger.bind(key=key, error=str(exc)).warning("S3 error in the object store.")
        if code in _UNAVAILABLE_CODES or _is_unavailable_status(status):
            return ObjectStoreUnavailableError(f"Object store unavailable for {key!r}: {code}.", key=key)
        return ObjectStoreError(f"Object store error on {key!r}: {code}.", key=key)
    # Connection and timeout errors name the endpoint: the log only.
    if isinstance(exc, _UNREACHABLE):
        logger.bind(key=key, error=str(exc)).warning("Could not reach the S3 object store.")
        return ObjectStoreUnavailableError(f"Object store unreachable for {key!r}: {type(exc).__name__}.", key=key)
    logger.bind(key=key, error=str(exc)).warning("S3 client error in the object store.")
    return ObjectStoreError(f"Object store error on {key!r}: {type(exc).__name__}.", key=key)


def _is_unavailable_status(status: object) -> bool:
    """An outage, not a refusal: throttling (429), or any 5xx but 501 (not implemented: trying again won't help)."""
    return isinstance(status, int) and (status == 429 or (500 <= status <= 599 and status != 501))


def _error_code(exc: BaseException | None) -> str | None:
    """The S3 error code of a ``ClientError`` (its HTTP status when it has none), else ``None``."""
    if not isinstance(exc, ClientError):
        return None
    status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
    return str(exc.response.get("Error", {}).get("Code") or status)


def _is_bare_not_found(exc: BaseException) -> bool:
    """A 404 without an error code: the answer to a HEAD, for a missing key or bucket."""
    return isinstance(exc, ClientError) and str(exc.response.get("Error", {}).get("Code")) in _BARE_NOT_FOUND_CODES


def _part_size(base: int, number: int) -> int:
    """The size of part ``number`` (from 1): one more ``base`` every 1,000 parts, at most S3's 5 GiB."""
    return min(base * (1 + (number - 1) // _PARTS_PER_STEP), _MAX_PART_BYTES)


def _stored_metadata(metadata: Mapping[str, str]) -> dict[str, str]:
    return {name: quote(value, safe="") for name, value in metadata.items()}


def _read_metadata(stored: Mapping[str, str]) -> dict[str, str]:
    """The caller's metadata from what S3 returns; entries under the reserved prefix are dropped."""
    return {name: unquote(value) for name, value in stored.items() if not name.startswith(RESERVED_METADATA_PREFIX)}


def _content_type(key: str) -> str:
    return mimetypes.guess_type(f"x{PurePosixPath(key).suffix}")[0] or "application/octet-stream"


def _close_body(response: Mapping[str, Any]) -> None:
    response["Body"].close()


def _remove(path: Path) -> None:
    path.unlink(missing_ok=True)


# --- this process's temporary directory ---------------------------------------------

_temp_bytes = 0
_temp_bytes_lock = threading.Lock()


def _temp_bytes_changed(delta: int) -> None:
    """Add ``delta`` to the bytes this process holds in its temporary directory, and publish the total."""
    global _temp_bytes
    with _temp_bytes_lock:
        _temp_bytes = max(_temp_bytes + delta, 0)
        # Published under the lock: an older total never overwrites a newer one.
        set_object_store_temp_bytes(store="s3", count=_temp_bytes)


_process_dirs: dict[tuple[int, Path], tuple[Path, IO[str]]] = {}
_process_dirs_lock = threading.Lock()


def process_temp_dir(temp_root: str | os.PathLike[str] | None = None) -> Path:
    """This process's directory for local copies, made once per process.

    Each directory has a lock file beside it, locked while its process lives.
    The first call in a process removes the directories whose lock is free:
    their process died without removing them at exit.
    """
    # Resolved once: a relative root must not follow a later chdir.
    base = Path(temp_root or tempfile.gettempdir()).resolve() / _LOCAL_DIR_NAME
    with _process_dirs_lock:
        cached = _process_dirs.get((os.getpid(), base))
        if cached is not None:
            return cached[0]
        base.mkdir(parents=True, exist_ok=True)
        purge_dead_process_dirs(base)
        name, lock = _locked_name(base)
        directory = base / name
        # Owner-only: local copies hold uploads' bytes. The parent
        # is shared by every process of the system's temporary directory.
        directory.mkdir(mode=0o700)
        _process_dirs[(os.getpid(), base)] = (directory, lock)
        atexit.register(_remove_process_dir, directory, lock, os.getpid())
        return directory


def _locked_name(base: Path) -> tuple[str, IO[str]]:
    """A fresh name whose lock file this process holds. The lock comes first: a directory is made once it's held."""
    while True:
        name = f"{os.getpid()}-{uuid.uuid4().hex[:12]}"
        lock_path = base / f"{name}.lock"
        lock = open(lock_path, "x")  # noqa: SIM115 - held for the life of the process
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            # Another process's purge holds it for the moment: a new name.
            lock.close()
            continue
        # Another process's purge may have taken the lock between the open and
        # the flock, and removed the file: start again under a new name.
        with contextlib.suppress(FileNotFoundError):
            if os.stat(lock_path).st_ino == os.fstat(lock.fileno()).st_ino:
                return name, lock
        lock.close()


def purge_dead_process_dirs(base: Path) -> list[str]:
    """Remove the directories under ``base`` whose process is gone; returns their names."""
    removed: list[str] = []
    for lock_path in base.glob("*.lock"):
        try:
            lock = open(lock_path, "a")  # noqa: SIM115 - closed below
        except OSError:
            continue
        with lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue  # its process is alive
            shutil.rmtree(base / lock_path.stem, ignore_errors=True)
            if (base / lock_path.stem).exists():
                continue  # the lock file stays, so a later purge tries again
            lock_path.unlink(missing_ok=True)
            removed.append(lock_path.stem)
    return removed


def _remove_process_dir(directory: Path, lock: IO[str], owner: int) -> None:
    if os.getpid() != owner:
        return  # a forked child exiting: the directory is its parent's
    shutil.rmtree(directory, ignore_errors=True)
    with contextlib.suppress(OSError):
        if not directory.exists():
            # Else the lock file stays, so a later process's purge tries again.
            Path(f"{directory}.lock").unlink(missing_ok=True)
        lock.close()


__all__ = [
    "DELETE_BATCH",
    "MIN_PART_BYTES",
    "S3ObjectStore",
    "S3StoreSettings",
    "process_temp_dir",
    "purge_dead_process_dirs",
]
