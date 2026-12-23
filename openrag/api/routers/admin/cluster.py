import asyncio
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any

from api.dependencies.auth import require_admin
from core.config import load_config
from core.config.indexing_backend import uses_ray
from core.utils.exceptions import ConflictError, ServiceUnavailableError
from core.utils.logging import get_logger
from di.workers import list_ray_actors as list_ray_actor_states
from di.workers import restart_ray_actor
from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import JSONResponse

logger = get_logger()

# Ray's state API blocks, for minutes when its dashboard hangs (each query has a
# 30 s request timeout, and a listing makes five or more). The listing runs on
# this one thread, not in the default executor the API's other ``to_thread``
# calls share, and requests that arrive meanwhile wait for the listing in
# flight instead of starting another: an admin page polling a hung cluster holds
# one thread, whatever it does.
_listing_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ray-actor-listing")
_listing_lock = threading.Lock()
_listing_in_flight: Future | None = None

# How long a request waits for the listing. Past it the request answers 503 and
# the listing goes on; the next request waits for that same one. Longer than the
# Ray Client path's own 30 s, so a request that saw its listing start gets that
# path's answer, with its task cancelled.
_LISTING_WAIT_SECONDS = 35.0


router = APIRouter(dependencies=[Depends(require_admin)])


def _backend() -> str:
    """``ray`` or ``queue``. Read from the settings, not the container, as the
    metrics routes do: the answer must not depend on the container being up."""
    return "ray" if uses_ray(load_config()) else "queue"


@router.get(
    "/",
    name="list_ray_actors",
    description="""List all Ray actors and their current status.

**Permissions:**
- Requires admin role

**Response:**
- `actors`: list of Ray actors, each with:
  - `actor_id`: Unique actor identifier
  - `name`: Actor name
  - `class_name`: Actor class type
  - `state`: Current state (ALIVE, DEAD, etc.)
  - `namespace`: Ray namespace
- `complete`: `false` when Ray could not return every actor record (more than
  10,000 in one state across the cluster), so `actors` may be missing some.
- `backend`: the indexing backend, `ray` or `queue`. The queue backend runs no
  Ray actors: `actors` is then always empty.

**Errors:**
- `503`: Ray did not list the actors within 35 seconds (with
  `RAY_ADDRESS=ray://…`, a listing also gives up 30 seconds after it starts).
  Try again later.

**Note:** This shows the internal distributed computing actors used by OpenRAG.
""",
)
async def list_ray_actors():
    """List all known Ray actors and their status."""
    if _backend() == "queue":
        return JSONResponse(
            status_code=status.HTTP_200_OK, content={"actors": [], "complete": True, "backend": "queue"}
        )
    actors = await _list_ray_actors_off_the_loop()
    return JSONResponse(status_code=status.HTTP_200_OK, content={**actors, "backend": "ray"})


async def _list_ray_actors_off_the_loop() -> dict[str, Any]:
    """The listing in flight, or a new one on the listing thread; 503 past ``_LISTING_WAIT_SECONDS``."""
    global _listing_in_flight
    with _listing_lock:
        listing = _listing_in_flight
        if listing is None:
            listing = _listing_executor.submit(list_ray_actor_states)
            _listing_in_flight = listing
    # Outside the lock: on a listing already done, the callback runs here at once.
    # Before ``wrap_future``, whose callback tells this request: callbacks run in
    # the order they were added, so the listing is forgotten before any request
    # reads its outcome, and the next one starts afresh.
    listing.add_done_callback(_forget_listing)
    waiting = asyncio.wrap_future(listing)
    # Read whether or not this request still waits: one that timed out or was
    # cancelled would leave a failure unread, which asyncio logs as an error.
    waiting.add_done_callback(_discard_outcome)
    # ``asyncio.wait`` cancels nothing: past the deadline, or when this request
    # is cancelled, the listing goes on for the requests that share it.
    done, _ = await asyncio.wait({waiting}, timeout=_LISTING_WAIT_SECONDS)
    if not done:
        raise ServiceUnavailableError(
            f"Ray did not list the actors within {_LISTING_WAIT_SECONDS:.0f} s. Try again later."
        )
    return waiting.result()


def _discard_outcome(waiting: asyncio.Future) -> None:
    if not waiting.cancelled():
        waiting.exception()


def _forget_listing(listing: Future) -> None:
    """Let the next request start a listing of its own once this one has ended."""
    global _listing_in_flight
    with _listing_lock:
        if _listing_in_flight is listing:
            _listing_in_flight = None


def _forget_started_listing() -> None:
    """After a restart: the next request lists afresh, not with a listing that began before it.

    A listing still queued starts after the restart anyway, and stays: forgetting it
    too would queue one more behind the running one at every restart.
    """
    global _listing_in_flight
    with _listing_lock:
        # ``done()`` too: a listing that has just ended, in the instant before its own
        # ``_forget_listing`` runs, began before the restart as well.
        if _listing_in_flight is not None and (_listing_in_flight.running() or _listing_in_flight.done()):
            _listing_in_flight = None


@router.post(
    "/{actor_name}/restart",
    name="restart_ray_actor",
    description="""Restart a specific Ray actor.

**Parameters:**
- `actor_name`: Name of the actor to restart

**Permissions:**
- Requires admin role

**Available Actors:**
- `TaskStateManager`: Manages task states
- `MarkerPool-v2`: PDF processing actor pool
- `SerializerQueue`: Document serialization queue
- `llmSemaphore`: LLM request semaphore
- `vlmSemaphore`: Vision LM request semaphore

**Behavior:**
1. Kills the existing actor instance
2. Creates a new actor instance
3. Preserves actor configuration

**Response:**
Returns restart confirmation with the active actor ID.

**Warning:** Restarting actors may interrupt ongoing operations.

With the queue backend (`INDEXING_BACKEND=queue`) there are no actors to
restart: 409 with code `QUEUE_BACKEND_HAS_NO_ACTORS`.
""",
)
async def restart_actor(
    actor_name: str,
):
    """Restart a specific Ray actor by name."""
    if _backend() == "queue":
        raise ConflictError(
            "The queue indexing backend runs no Ray actors, so there is nothing to restart.",
            code="QUEUE_BACKEND_HAS_NO_ACTORS",
        )
    try:
        actor_id = await restart_ray_actor(actor_name)
    except KeyError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Unknown actor: {actor_name}")
    finally:
        # The page lists the actors again right after a restart. A restart that
        # fails may have killed the actor already: either way, not with a listing
        # that began before it.
        _forget_started_listing()

    logger.info(f"Restarted actor: {actor_name}")
    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content={
            "message": f"Actor {actor_name} restarted successfully.",
            "actor_name": actor_name,
            "actor_id": actor_id,
        },
    )
