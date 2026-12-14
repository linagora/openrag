"""An ObjectStore that records each call, then hands it to the store it wraps.

Wrapped around whichever store holds the uploads, so ``fs`` and ``s3`` report
the same series (:mod:`core.observability.object_store_metrics`): each port
call's outcome and latency, and the bytes written and read.

What a call's latency covers: the whole call, except for ``open_stream`` and
``local_copy``, where it is the time to open the object or download the copy.
The caller then reads at its own pace. Bytes count what the caller wrote with
``put_stream`` and what it read with ``open_stream`` and ``local_copy``; a
``copy`` moves nothing through this process.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import time
from collections.abc import AsyncIterable, AsyncIterator, Awaitable, Callable, Iterable, Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TypeVar

from core.observability.object_store_metrics import (
    record_object_store_bytes,
    record_object_store_call,
    start_object_store_series,
)
from core.ports.object_store import ByteRange, ListedObject, ObjectInfo, ObjectStore
from core.utils.exceptions import ObjectNotFoundError, ObjectStoreUnavailableError, ValidationError

_T = TypeVar("_T")


class InstrumentedObjectStore(ObjectStore):
    """Records every call of ``inner`` under the ``store`` label (``fs`` or ``s3``)."""

    def __init__(self, inner: ObjectStore, store: str) -> None:
        self._inner = inner
        self._store = store
        start_object_store_series(store)

    @property
    def inner(self) -> ObjectStore:
        return self._inner

    # --- writes -----------------------------------------------------------------

    async def put_stream(
        self,
        key: str,
        stream: AsyncIterable[bytes],
        metadata: Mapping[str, str] | None = None,
    ) -> ObjectInfo:
        aborted = False

        async def watched() -> AsyncIterator[bytes]:
            nonlocal aborted
            try:
                async for chunk in stream:
                    yield chunk
            except Exception:
                # The caller's stream failed, not the store.
                aborted = True
                raise

        info = await self._timed(
            "put_stream", lambda: self._inner.put_stream(key, watched(), metadata), lambda: aborted
        )
        record_object_store_bytes(store=self._store, direction="in", count=info.size)
        return info

    async def copy(self, src: str, dst: str) -> ObjectInfo:
        return await self._timed("copy", lambda: self._inner.copy(src, dst))

    async def delete(self, key: str) -> None:
        await self._timed("delete", lambda: self._inner.delete(key))

    async def delete_many(self, keys: Iterable[str]) -> None:
        await self._timed("delete_many", lambda: self._inner.delete_many(keys))

    # --- reads ------------------------------------------------------------------

    @asynccontextmanager
    async def open_stream(self, key: str, byte_range: ByteRange | None = None) -> AsyncIterator[AsyncIterator[bytes]]:
        """The latency is the time to open the read; its outcome is known once the read is over.

        A read that fails mid-body (a timeout, a dropped connection) or on
        close is the store's failure. An exception the caller raises inside
        the block is not: the read itself succeeded.
        """
        start = time.perf_counter()
        opened: float | None = None
        failures: list[BaseException] = []
        caller_error: BaseException | None = None
        try:
            async with self._inner.open_stream(key, byte_range) as chunks:
                opened = time.perf_counter() - start
                async with contextlib.aclosing(self._counted(chunks, failures)) as counted:
                    try:
                        yield counted
                    except BaseException as exc:
                        caller_error = exc
                        raise
        except BaseException as exc:
            if failures:
                outcome = _outcome(failures[0], False)
            elif opened is not None and exc is caller_error:
                outcome = "success"
            else:
                outcome = _outcome(exc, False)
            self._record_for("open_stream", outcome, opened if opened is not None else time.perf_counter() - start)
            raise
        self._record_for("open_stream", _outcome(failures[0], False) if failures else "success", opened)

    @asynccontextmanager
    async def local_copy(self, key: str, suffix: str | None = None) -> AsyncIterator[Path]:
        """The latency is the download's; the outcome is known once the copy is removed, as for ``open_stream``."""
        start = time.perf_counter()
        downloaded: float | None = None
        caller_error: BaseException | None = None
        try:
            async with self._inner.local_copy(key, suffix) as path:
                downloaded = time.perf_counter() - start
                with contextlib.suppress(OSError):
                    size = await asyncio.to_thread(os.path.getsize, path)
                    record_object_store_bytes(store=self._store, direction="out", count=size)
                try:
                    yield path
                except BaseException as exc:
                    caller_error = exc
                    raise
        except BaseException as exc:
            outcome = "success" if downloaded is not None and exc is caller_error else _outcome(exc, False)
            self._record_for(
                "local_copy", outcome, downloaded if downloaded is not None else time.perf_counter() - start
            )
            raise
        self._record_for("local_copy", "success", downloaded)

    async def stat(self, key: str) -> ObjectInfo:
        return await self._timed("stat", lambda: self._inner.stat(key))

    async def exists(self, key: str) -> bool:
        return await self._timed("exists", lambda: self._inner.exists(key))

    async def presign_get(
        self,
        key: str,
        ttl_seconds: int,
        *,
        content_type: str | None = None,
        content_disposition: str | None = None,
    ) -> str | None:
        return await self._timed(
            "presign_get",
            lambda: self._inner.presign_get(
                key, ttl_seconds, content_type=content_type, content_disposition=content_disposition
            ),
        )

    async def list_objects(self, prefix: str) -> AsyncIterator[ListedObject]:
        # One call: the whole listing, however many requests it takes. A caller
        # that stops reading ends it as a success.
        start = time.perf_counter()
        outcome = "success"
        try:
            async for listed in self._inner.list_objects(prefix):
                yield listed
        except GeneratorExit:
            raise
        except BaseException as exc:
            outcome = _outcome(exc, False)
            raise
        finally:
            self._record("list_objects", outcome, start)

    # --- sources: no I/O, nothing to record ------------------------------------------

    def source_for(self, key: str) -> str:
        return self._inner.source_for(key)

    def sources_for(self, key: str) -> list[str]:
        return self._inner.sources_for(key)

    def key_for_source(self, source: str) -> str | None:
        return self._inner.key_for_source(source)

    # --- helpers ------------------------------------------------------------------------

    async def _timed(
        self, method: str, call: Callable[[], Awaitable[_T]], aborted: Callable[[], bool] = lambda: False
    ) -> _T:
        start = time.perf_counter()
        try:
            result = await call()
        except BaseException as exc:
            self._record(method, _outcome(exc, aborted()), start)
            raise
        self._record(method, "success", start)
        return result

    def _record(self, method: str, outcome: str, start: float) -> None:
        self._record_for(method, outcome, time.perf_counter() - start)

    def _record_for(self, method: str, outcome: str, duration_seconds: float) -> None:
        record_object_store_call(store=self._store, method=method, outcome=outcome, duration_seconds=duration_seconds)

    async def _counted(self, chunks: AsyncIterator[bytes], failures: list[BaseException]) -> AsyncIterator[bytes]:
        """The chunks, counted out once closed; what the store raises while reading them goes in ``failures``."""
        read = 0
        try:
            while True:
                try:
                    chunk = await anext(chunks)
                except StopAsyncIteration:
                    return
                except BaseException as exc:
                    failures.append(exc)
                    raise
                read += len(chunk)
                yield chunk
        finally:
            record_object_store_bytes(store=self._store, direction="out", count=read)


def _outcome(exc: BaseException, aborted: bool) -> str:
    if isinstance(exc, asyncio.CancelledError):
        return "cancelled"
    if aborted:
        return "aborted"
    if isinstance(exc, ObjectNotFoundError):
        return "not_found"
    if isinstance(exc, ObjectStoreUnavailableError):
        return "unavailable"
    # A key, range, metadata or argument the port refuses: the caller's input.
    if isinstance(exc, ValidationError | ValueError):
        return "invalid"
    return "error"


__all__ = ["InstrumentedObjectStore"]
