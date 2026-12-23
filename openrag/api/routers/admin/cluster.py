import asyncio
from concurrent.futures import ThreadPoolExecutor

from api.dependencies.auth import require_admin
from core.config import load_config
from core.config.indexing_backend import uses_ray
from core.utils.exceptions import ConflictError
from core.utils.logging import get_logger
from di.workers import list_ray_actors as list_ray_actor_states
from di.workers import restart_ray_actor
from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import JSONResponse

logger = get_logger()


router = APIRouter(dependencies=[Depends(require_admin)])

# One thread for the listing, as readiness has one for its Ray lookup: with a hung
# dashboard each call blocks for minutes, and the admin UI keeps asking. The
# threads the API's other blocking calls share stay free.
_listing_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ray-actor-listing")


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

**Note:** This shows the internal distributed computing actors used by OpenRAG.
""",
)
async def list_ray_actors():
    """List all known Ray actors and their status."""
    if _backend() == "queue":
        return JSONResponse(
            status_code=status.HTTP_200_OK, content={"actors": [], "complete": True, "backend": "queue"}
        )
    # Ray's state API blocks: in a thread, so a slow answer doesn't hold up every other request.
    listing = await asyncio.get_running_loop().run_in_executor(_listing_executor, list_ray_actor_states)
    return JSONResponse(status_code=status.HTTP_200_OK, content={**listing, "backend": "ray"})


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

    logger.info(f"Restarted actor: {actor_name}")
    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content={
            "message": f"Actor {actor_name} restarted successfully.",
            "actor_name": actor_name,
            "actor_id": actor_id,
        },
    )
