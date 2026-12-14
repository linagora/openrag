"""What a parser pool actor reads: a file on its own node, from the upload's key.

The pools (Marker, Docling, Whisper) are Ray actors that can run on another
node than the indexer worker or the API that dispatches to them. They are
handed a :class:`~core.models.document.PooledFile`: with the upload's key,
each actor that reads the file takes a local copy from the store on its own
node (on the filesystem, the stored file itself), so nothing depends on a
volume shared by every node. Without a key, the path is read where it is, as
before the object store.

The pools are detached actors found by name, so the name carries the version
of what they take: a release that hands them a key never reaches a pool of a
release that only takes a path.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from functools import lru_cache
from typing import TYPE_CHECKING

from core.models.document import PooledFile

if TYPE_CHECKING:
    from core.ports.object_store import ObjectStore

# v2: the pools take a PooledFile (an upload's key), not only a path.
POOL_PROTOCOL_VERSION = "v2"


def pool_actor_name(name: str) -> str:
    """The Ray name of the parser pool actor ``name`` (``MarkerPool``, ``WhisperActor``, ...)."""
    return f"{name}-{POOL_PROTOCOL_VERSION}"


@asynccontextmanager
async def local_path(file: PooledFile | str | os.PathLike[str]) -> AsyncIterator[str]:
    """A path on this node holding ``file``, valid until the context exits.

    The local copy of the upload's object when ``file`` has a key, ending
    with its ``suffix`` when it has one (on the filesystem, the stored file
    itself when its suffix is that one). The reads of one object that overlap
    in a process share one copy: a worker parsing a PDF's page chunks at once
    downloads it once, and the copy goes when the last of them ends.
    """
    key = file.key if isinstance(file, PooledFile) else None
    if key is None:
        yield os.fspath(file)
        return
    shared = (key, file.suffix)
    copy = await _acquire(shared)
    try:
        yield copy.path
    finally:
        await _release(shared, copy)


class _SharedCopy:
    """One local copy of an object, held while a read of this process uses it."""

    def __init__(self) -> None:
        self.users = 1
        self.path = ""
        self.stack = AsyncExitStack()
        # Set once the copy is on disk; cancelled, or set to the error, when taking it failed.
        self.ready: asyncio.Future[None] = asyncio.get_running_loop().create_future()


# Per process, on its event loop: the actors that read files are async actors.
# By key and the suffix the copy ends with (None: the key's own).
_copies: dict[tuple[str, str | None], _SharedCopy] = {}


async def _acquire(key: tuple[str, str | None]) -> _SharedCopy:
    while True:
        copy = _copies.get(key)
        if copy is None:
            copy = _copies[key] = _SharedCopy()
            try:
                copy.path = str(await copy.stack.enter_async_context(_upload_store().local_copy(*key)))
            except BaseException as exc:
                # Gone at once, so the next read takes a copy of its own.
                del _copies[key]
                if isinstance(exc, asyncio.CancelledError):
                    copy.ready.cancel()
                else:
                    copy.ready.set_exception(exc)
                    # Read by any waiting read; never reported as unread.
                    copy.ready.exception()
                await _release(key, copy)
                raise
            copy.ready.set_result(None)
            return copy
        copy.users += 1
        try:
            await asyncio.shield(copy.ready)
        except BaseException:
            await _release(key, copy)
            task = asyncio.current_task()
            if copy.ready.cancelled() and not (task is not None and task.cancelling()):
                # The read taking the copy was cancelled, not this one: take it here.
                continue
            raise
        return copy


async def _release(key: tuple[str, str | None], copy: _SharedCopy) -> None:
    copy.users -= 1
    if copy.users:
        return
    if _copies.get(key) is copy:
        del _copies[key]
    # Removed even when the last read is cancelled meanwhile.
    await asyncio.shield(copy.stack.aclose())


@lru_cache(maxsize=1)
def _upload_store() -> ObjectStore:
    # One per process: its S3 client holds the connection pool. Imported here so
    # a module that only names the pools doesn't load the store's client.
    from core.config import load_config
    from services.storage.upload_store import upload_store_for

    return upload_store_for(load_config())


__all__ = ["POOL_PROTOCOL_VERSION", "local_path", "pool_actor_name"]
