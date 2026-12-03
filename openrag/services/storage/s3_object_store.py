"""The S3 ObjectStore: uploaded files in a bucket of any S3-compatible store.

A key is the object's name in the bucket, and the ``source`` a catalog row
records is the key itself. :meth:`S3ObjectStore.key_for_source` also reads the
paths under ``data_dir`` that rows recorded before the store moved to S3,
when it is given that ``data_dir``: their files are copied to the bucket under
the key the filesystem store gives them (decision D14 in
``docs/indexing_refactor_decisions.md``).

Next to the caller's metadata, each object keeps its SHA-256 under the
reserved prefix. S3 sets an object's metadata when its upload starts, and the
digest is known only at the end of the stream, so ``put_stream`` holds the
bytes until then: in memory up to one part, then in a file of this process's
temporary directory. It then sends them in one request, or as a multipart
upload that S3 shows only once complete, and that is aborted if it fails
(decision D17 in ``docs/indexing_refactor_decisions.md``). Either way a reader
sees the object whole, with its metadata, or not at all. Values are
percent-encoded, since S3 sends metadata as ASCII headers.

S3 has no directories: ``legacy/a.pdf`` and ``legacy/a.pdf/b.pdf`` could both
hold an object. The port allows only one of the two, as on a filesystem, so a
write to a ``legacy/`` key first checks the keys above and under it.

boto3 blocks, so its calls run in a thread pool sized to the connection pool.
A thread can't be stopped: a cancelled call waits for its thread, releases
what the thread opened for it, then raises ``CancelledError``. An error's
message names the key and the reason, never the endpoint.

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
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import IO, Any, TypeVar
from urllib.parse import quote, unquote

import boto3
import botocore.config
from boto3.s3.transfer import TransferConfig
from botocore.exceptions import (
    BotoCoreError,
    ClientError,
    ConnectionClosedError,
    ConnectTimeoutError,
    EndpointConnectionError,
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
from core.utils.exceptions import (
    InvalidByteRangeError,
    InvalidObjectKeyError,
    ObjectNotFoundError,
    ObjectStoreError,
    ObjectStoreUnavailableError,
)
from core.utils.logging import get_logger
from core.utils.object_keys import LEGACY, key_for_path, parse_key, path_for_key, validate_key, validate_suffix

logger = get_logger()

_T = TypeVar("_T")

MIN_PART_BYTES = 5 * 1024 * 1024
# DeleteObjects takes at most this many keys per call.
DELETE_BATCH = 1000
_SHA256_META = f"{RESERVED_METADATA_PREFIX}sha256"
_NOT_FOUND_CODES = frozenset({"404", "NoSuchKey", "NotFound"})
# An outage, not a refusal: the call may succeed if tried again later.
_UNAVAILABLE_STATUSES = frozenset({500, 502, 503, 504})
_UNAVAILABLE_CODES = frozenset({"SlowDown", "ServiceUnavailable", "InternalError", "RequestTimeout"})
# The endpoint couldn't be reached, or the connection dropped mid-request or mid-download.
_UNREACHABLE = (
    EndpointConnectionError,
    ConnectTimeoutError,
    ReadTimeoutError,
    ConnectionClosedError,
    ResponseStreamingError,
)
# Spooled bytes go to disk in writes of about this size.
_SPOOL_FLUSH_BYTES = 1024 * 1024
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
    # Multipart part size, and the size above which a write is spooled.
    part_size: int = 8 * 1024 * 1024
    # Where local copies and spooled writes go; the system's by default.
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
        if self.addressing_style not in ("auto", "path", "virtual"):
            raise ValueError("The addressing style is auto, path or virtual.")


class S3ObjectStore(ObjectStore):
    """Objects in one S3 bucket."""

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
        self._chunk_size = chunk_size
        config = botocore.config.Config(
            region_name=settings.region,
            max_pool_connections=settings.max_pool_connections,
            connect_timeout=settings.connect_timeout,
            read_timeout=settings.read_timeout,
            retries={"mode": "adaptive", "max_attempts": settings.max_attempts},
            s3={"addressing_style": settings.addressing_style},
            signature_version="s3v4",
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
            max_concurrency=min(4, settings.max_pool_connections),
        )
        self._executor = ThreadPoolExecutor(
            max_workers=settings.max_pool_connections, thread_name_prefix="s3-object-store"
        )
        self._local_dir = process_temp_dir(settings.temp_dir)

    @property
    def bucket(self) -> str:
        return self._bucket

    # --- writes -----------------------------------------------------------------

    async def put_stream(
        self,
        key: str,
        stream: AsyncIterable[bytes],
        metadata: Mapping[str, str] | None = None,
    ) -> ObjectInfo:
        validate_key(key)
        checked = validate_metadata(metadata)
        await self._check_nesting(key)
        hasher = hashlib.sha256()
        size = 0
        buffer = bytearray()
        spool: tuple[Path, IO[bytes]] | None = None
        spooled = 0
        try:
            async for chunk in stream:
                hasher.update(chunk)
                size += len(chunk)
                buffer += chunk
                if spool is None and len(buffer) > self._settings.part_size:
                    spool = await self._call(key, self._open_spool, release=_discard_spool)
                if spool is not None and len(buffer) >= _SPOOL_FLUSH_BYTES:
                    await self._call(key, spool[1].write, bytes(buffer))
                    spooled += len(buffer)
                    _temp_bytes_changed(len(buffer))
                    buffer.clear()
        except BaseException:
            if spool is not None:
                with contextlib.suppress(ObjectStoreError):
                    await self._call(key, _discard_spool, spool)
                _temp_bytes_changed(-spooled)
            raise
        digest = hasher.hexdigest()
        # The stream is read: from here the write completes, even if the
        # caller is cancelled, and the cancel is raised once it has.
        commit = asyncio.ensure_future(self._commit(key, bytes(buffer), spool, spooled, digest, checked))
        cancelled = await _wait_out(commit)
        if cancelled is not None:
            if not commit.cancelled() and (error := commit.exception()) is not None:
                logger.bind(key=key, error=str(error)).warning("A cancelled object store write failed.")
            raise cancelled
        commit.result()
        return ObjectInfo(key=key, size=size, sha256=digest, metadata=MappingProxyType(checked))

    async def copy(self, src: str, dst: str) -> ObjectInfo:
        validate_key(src)
        validate_key(dst)
        await self._check_nesting(dst)
        head = await self._call(src, self._client.head_object, Bucket=self._bucket, Key=src)
        stored = dict(head.get("Metadata") or {})
        # Server side, carrying the metadata the head read: the SHA-256
        # included, so the copy needn't be read again. A multipart copy above
        # 5 GiB, where a single CopyObject stops.
        await self._call(
            src,
            self._client.copy,
            {"Bucket": self._bucket, "Key": src},
            self._bucket,
            dst,
            ExtraArgs={
                "Metadata": stored,
                "MetadataDirective": "REPLACE",
                "ContentType": head.get("ContentType") or _content_type(dst),
            },
            Config=TransferConfig(multipart_threshold=5 * 1024**3, multipart_chunksize=512 * 1024 * 1024),
        )
        digest, user = _read_metadata(stored)
        return ObjectInfo(key=dst, size=head["ContentLength"], sha256=digest, metadata=MappingProxyType(user))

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
                continue
            for error in response.get("Errors") or []:
                logger.bind(key=error.get("Key"), error=error.get("Code")).warning("Could not delete an object.")
                failed.append(error.get("Key"))
        if failed:
            raise ObjectStoreError(f"Could not delete {len(failed)} of {len(unique)} objects.", keys=failed)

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
        wanted = PurePosixPath(key).suffix if suffix is None else validate_suffix(suffix)
        target = self._local_dir / f"{uuid.uuid4().hex}{wanted}"
        size = await self._call(key, self._download, key, target, release=_remove)
        _temp_bytes_changed(size)
        try:
            yield target
        finally:
            await self._call(key, _remove, target)
            _temp_bytes_changed(-size)

    async def stat(self, key: str) -> ObjectInfo:
        validate_key(key)
        head = await self._call(key, self._client.head_object, Bucket=self._bucket, Key=key)
        digest, user = _read_metadata(head.get("Metadata") or {})
        return ObjectInfo(key=key, size=head["ContentLength"], sha256=digest, metadata=MappingProxyType(user))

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
        params = {"Bucket": self._bucket, "Key": key}
        if content_type:
            params["ResponseContentType"] = content_type
        if content_disposition:
            params["ResponseContentDisposition"] = content_disposition
        # Signed locally: no request to the store.
        return self._presign_client.generate_presigned_url("get_object", Params=params, ExpiresIn=ttl_seconds)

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
        return key_for_path(source, self._legacy_root)

    # --- helpers, on the event loop -----------------------------------------------

    async def _commit(
        self,
        key: str,
        data: bytes,
        spool: tuple[Path, IO[bytes]] | None,
        spooled: int,
        digest: str,
        metadata: Mapping[str, str],
    ) -> None:
        extra = {"Metadata": _stored_metadata(digest, metadata), "ContentType": _content_type(key)}
        if spool is None:
            await self._call(key, self._client.put_object, Bucket=self._bucket, Key=key, Body=data, **extra)
            return
        path, file = spool
        held = spooled
        try:
            await self._call(key, _finish_spool, file, data)
            held += len(data)
            _temp_bytes_changed(len(data))
            # Multipart above one part; s3transfer aborts the upload if it fails.
            await self._call(
                key, self._client.upload_file, str(path), self._bucket, key, ExtraArgs=extra, Config=self._transfer
            )
        finally:
            await self._call(key, _remove, path)
            _temp_bytes_changed(-held)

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
        self, key: str, func: Callable[..., _T], *args: Any, release: Callable[[_T], None] | None = None, **kwargs: Any
    ) -> _T:
        """Run a blocking call in the pool; a boto error becomes the port's.

        A thread can't be stopped, so a call cancelled while its thread runs
        waits for it, then raises ``CancelledError``. ``release`` takes back
        what the thread opened when the cancelled caller won't.
        """
        loop = asyncio.get_running_loop()
        job = loop.run_in_executor(self._executor, lambda: func(*args, **kwargs))
        cancelled = await _wait_out(job)
        if cancelled is not None:
            await self._settle_cancelled(key, job, release)
            raise cancelled
        try:
            return job.result()
        except (ClientError, BotoCoreError) as exc:
            raise _port_error(key, exc) from exc

    async def _settle_cancelled(self, key: str, job: asyncio.Future[_T], release: Callable[[_T], None] | None) -> None:
        if job.cancelled():
            return
        if (error := job.exception()) is not None:
            logger.bind(key=key, error=str(error)).warning("A cancelled object store call failed.")
            return
        if release is None:
            return
        cleanup = asyncio.get_running_loop().run_in_executor(self._executor, release, job.result())
        await _wait_out(cleanup)
        if not cleanup.cancelled() and (error := cleanup.exception()) is not None:
            logger.bind(key=key, error=str(error)).warning(
                "Could not release what a cancelled object store call acquired."
            )

    async def _read_chunks(self, key: str, body: Any) -> AsyncIterator[bytes]:
        while chunk := await self._call(key, body.read, self._chunk_size):
            yield chunk

    # --- helpers, in a thread -------------------------------------------------------

    def _open_spool(self) -> tuple[Path, IO[bytes]]:
        path = self._local_dir / f"spool-{uuid.uuid4().hex}"
        return path, open(path, "xb")  # noqa: SIM115 - closed by _finish_spool or _discard_spool

    def _download(self, key: str, target: Path) -> int:
        try:
            self._client.download_file(self._bucket, key, str(target), Config=self._transfer)
            return target.stat().st_size
        except BaseException:
            target.unlink(missing_ok=True)
            raise


def _port_error(key: str, exc: ClientError | BotoCoreError) -> Exception:
    """The port's error for a boto one. The message names the key and the reason, not the endpoint.

    An outage (unreachable endpoint, timeout, 5xx answer, throttling) is an
    ``ObjectStoreUnavailableError``, a 503 a job is retried on. Anything else,
    a refused credential or a missing bucket, is a plain ``ObjectStoreError``.
    """
    if isinstance(exc, ClientError):
        status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        code = str(exc.response.get("Error", {}).get("Code") or status)
        if code in _NOT_FOUND_CODES:
            return ObjectNotFoundError(f"No object under {key!r}.")
        if code == "InvalidRange":
            return InvalidByteRangeError(f"The byte range asked of {key!r} starts past its end.")
        logger.bind(key=key, error=str(exc)).warning("S3 error in the object store.")
        if code in _UNAVAILABLE_CODES or status in _UNAVAILABLE_STATUSES:
            return ObjectStoreUnavailableError(f"Object store unavailable for {key!r}: {code}.", key=key)
        return ObjectStoreError(f"Object store error on {key!r}: {code}.", key=key)
    # Connection and timeout errors name the endpoint: the log only.
    if isinstance(exc, _UNREACHABLE):
        logger.bind(key=key, error=str(exc)).warning("Could not reach the S3 object store.")
        return ObjectStoreUnavailableError(f"Object store unreachable for {key!r}: {type(exc).__name__}.", key=key)
    logger.bind(key=key, error=str(exc)).warning("S3 client error in the object store.")
    return ObjectStoreError(f"Object store error on {key!r}: {type(exc).__name__}.", key=key)


def _stored_metadata(digest: str, metadata: Mapping[str, str]) -> dict[str, str]:
    stored = {name: quote(value, safe="") for name, value in metadata.items()}
    stored[_SHA256_META] = digest
    return stored


def _read_metadata(stored: Mapping[str, str]) -> tuple[str | None, dict[str, str]]:
    """The SHA-256 and the caller's metadata from what S3 returns; the store's other entries are dropped."""
    digest = stored.get(_SHA256_META) or None
    user = {name: unquote(value) for name, value in stored.items() if not name.startswith(RESERVED_METADATA_PREFIX)}
    return digest, user


def _content_type(key: str) -> str:
    return mimetypes.guess_type(f"x{PurePosixPath(key).suffix}")[0] or "application/octet-stream"


def _finish_spool(file: IO[bytes], tail: bytes) -> None:
    with file:
        file.write(tail)


def _discard_spool(spool: tuple[Path, IO[bytes]]) -> None:
    path, file = spool
    try:
        file.close()
    finally:
        path.unlink(missing_ok=True)


def _close_body(response: Mapping[str, Any]) -> None:
    response["Body"].close()


def _remove(path: Path) -> None:
    path.unlink(missing_ok=True)


async def _wait_out(job: asyncio.Future[Any]) -> asyncio.CancelledError | None:
    """Wait for ``job`` to end, however often the caller is cancelled; return the first cancel."""
    cancelled: asyncio.CancelledError | None = None
    while not job.done():
        try:
            await asyncio.shield(job)
        except asyncio.CancelledError as exc:
            if not job.cancelled():
                cancelled = cancelled or exc
        except BaseException:
            break  # the job failed: its caller reads the error from it
    return cancelled


# --- this process's temporary directory ---------------------------------------------

_temp_bytes = 0
_temp_bytes_lock = threading.Lock()


def _temp_bytes_changed(delta: int) -> None:
    """Add ``delta`` to the bytes this process holds in its temporary directory, and publish the total."""
    global _temp_bytes
    with _temp_bytes_lock:
        _temp_bytes = max(_temp_bytes + delta, 0)
        total = _temp_bytes
    set_object_store_temp_bytes(store="s3", count=total)


_process_dirs: dict[tuple[int, Path], tuple[Path, IO[str]]] = {}
_process_dirs_lock = threading.Lock()


def process_temp_dir(temp_root: str | os.PathLike[str] | None = None) -> Path:
    """This process's directory for local copies and spooled writes, made once per process.

    Each directory has a lock file beside it, locked while its process lives.
    The first call in a process removes the directories whose lock is free:
    their process died without removing them at exit.
    """
    base = Path(temp_root or tempfile.gettempdir()) / _LOCAL_DIR_NAME
    with _process_dirs_lock:
        cached = _process_dirs.get((os.getpid(), base))
        if cached is not None:
            return cached[0]
        base.mkdir(parents=True, exist_ok=True)
        purge_dead_process_dirs(base)
        name, lock = _locked_name(base)
        directory = base / name
        directory.mkdir()
        _process_dirs[(os.getpid(), base)] = (directory, lock)
        atexit.register(_remove_process_dir, directory, lock)
        return directory


def _locked_name(base: Path) -> tuple[str, IO[str]]:
    """A fresh name whose lock file this process holds. The lock comes first: a directory is made once it's held."""
    while True:
        name = f"{os.getpid()}-{uuid.uuid4().hex[:12]}"
        lock_path = base / f"{name}.lock"
        lock = open(lock_path, "x")  # noqa: SIM115 - held for the life of the process
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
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
            lock_path.unlink(missing_ok=True)
            removed.append(lock_path.stem)
    return removed


def _remove_process_dir(directory: Path, lock: IO[str]) -> None:
    shutil.rmtree(directory, ignore_errors=True)
    with contextlib.suppress(OSError):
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
