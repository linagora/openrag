"""Hand a pool's free slots out fairly across the files waiting for them (#1534).

No Ray and no parser imports: the Ray ``MarkerPool`` uses it today, and the
in-process PDF engine of the GPU lane can use the same class.
"""

from __future__ import annotations

import asyncio
import itertools
from collections import deque
from collections.abc import Hashable


class FairSlotQueue[T: Hashable]:
    """The free slots of a pool, given first to the file holding the fewest.

    ``MarkerPool`` kept its slots in an ``asyncio.Queue``, which serves waiters
    in arrival order, and a PDF queues one waiter per chunk at once. A 575-page
    PDF's 58 chunks were therefore all served before a one-page PDF that came
    after them: in production nothing finished for 11 minutes and a one-page file
    took 758 s (#1534).

    Here every waiter names its owner, one file's conversion, and a freed slot
    goes to the waiting owner that holds the fewest slots; among equals, to
    the one served least recently, a newcomer counting from its first wait: a
    round robin. Least recently served, not first arrived: the file that
    releases a slot is uncharged before the slot is handed out, so with as
    many large files as slots it ties with a waiting small file at zero, and
    first arrived would hand every slot back to a large file until one
    finished. Not fewest chunks left either: a steady stream of one-chunk
    files would then keep a large one from any slot until the stream stops.
    So a small file waits about one chunk per active file, a large file keeps
    its share however many small ones come, and a file alone still gets every
    free slot.

    The interface is the part of ``asyncio.Queue`` the pool uses, with ``get``
    taking the owner. Like ``asyncio.Queue``, it belongs to one event loop and
    is not thread-safe. A slot the pool gives up on (a recycle that keeps
    failing drops it on purpose) is ``discard``-ed: it no longer counts
    against its owner, so the owner's next chunks are ranked by what it
    really holds, and it is not handed out again.
    """

    def __init__(self) -> None:
        self._free: deque[T] = deque()
        # Insertion order is irrelevant: owners are ordered by ``_turn``.
        self._waiters: dict[Hashable, deque[asyncio.Future[T]]] = {}
        self._held: dict[Hashable, int] = {}
        self._holder: dict[T, Hashable] = {}
        # Rank among owners holding as many: when each was last granted a
        # slot, or for one never granted since it became active, when it
        # started waiting.
        self._turn: dict[Hashable, int] = {}
        self._sequence = itertools.count()

    def qsize(self) -> int:
        """How many slots are free."""
        return len(self._free)

    def empty(self) -> bool:
        """Whether no slot is free; waiters do not count."""
        return not self._free

    async def get(self, owner: Hashable | None = None) -> T:
        """Wait for a free slot on behalf of ``owner``; ``None`` is an owner of its own."""
        if owner is None:
            owner = object()
        # Free slots and waiters never coexist: ``put_nowait`` hands a freed
        # slot straight to a waiter, and a waiter is only queued without one.
        if self._free and not self._waiters:
            return self._grant(owner, self._free.popleft())
        future: asyncio.Future[T] = asyncio.get_running_loop().create_future()
        self._turn.setdefault(owner, next(self._sequence))
        self._waiters.setdefault(owner, deque()).append(future)
        self._dispatch()
        try:
            return await future
        except asyncio.CancelledError:
            if future.done() and not future.cancelled():
                # Granted as the waiter was cancelled: hand the slot on.
                self.put_nowait(future.result())
            else:
                self._forget_waiter(owner, future)
            raise

    def get_nowait(self, owner: Hashable | None = None) -> T:
        if not self._free or self._waiters:
            raise asyncio.QueueEmpty
        return self._grant(object() if owner is None else owner, self._free.popleft())

    async def put(self, slot: T) -> None:
        self.put_nowait(slot)

    def put_nowait(self, slot: T) -> None:
        self._release(slot)
        self._free.append(slot)
        self._dispatch()

    def discard(self, slot: T) -> None:
        """Forget a granted slot without making it free again.

        For a slot the pool will not use any more (its worker could not be
        recycled). Its owner stops being charged for it; leaving it charged
        would rank that file's next chunks behind files that hold more.
        """
        self._release(slot)

    # ----- internals -----

    def _release(self, slot: T) -> None:
        owner = self._holder.pop(slot, None)
        if owner is not None:
            self._held[owner] -= 1
            if not self._held[owner]:
                del self._held[owner]
                self._forget_owner_if_idle(owner)

    def _grant(self, owner: Hashable, slot: T) -> T:
        self._holder[slot] = owner
        self._held[owner] = self._held.get(owner, 0) + 1
        self._turn[owner] = next(self._sequence)
        return slot

    def _dispatch(self) -> None:
        while self._free:
            owner = self._next_owner()
            if owner is None:
                return
            future = self._waiters[owner].popleft()
            if not self._waiters[owner]:
                del self._waiters[owner]
            future.set_result(self._grant(owner, self._free.popleft()))

    def _drop_cancelled_waiters(self) -> None:
        # A waiter whose task was cancelled has its future cancelled at once,
        # before its ``except`` runs: such futures wait for nothing any more.
        for owner in list(self._waiters):
            waiting = self._waiters[owner]
            while waiting and waiting[0].done():
                waiting.popleft()
            if not waiting:
                del self._waiters[owner]
                self._forget_owner_if_idle(owner)

    def _next_owner(self) -> Hashable | None:
        self._drop_cancelled_waiters()
        if not self._waiters:
            return None
        return min(self._waiters, key=lambda owner: (self._held.get(owner, 0), self._turn[owner]))

    def _forget_waiter(self, owner: Hashable, future: asyncio.Future[T]) -> None:
        waiting = self._waiters.get(owner)
        if waiting is not None:
            try:
                waiting.remove(future)
            except ValueError:
                pass
            if not waiting:
                del self._waiters[owner]
        self._forget_owner_if_idle(owner)

    def _forget_owner_if_idle(self, owner: Hashable) -> None:
        if owner not in self._waiters and owner not in self._held:
            self._turn.pop(owner, None)
