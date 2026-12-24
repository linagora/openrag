"""Worker bootstrap accessors for API startup and admin controls."""

from __future__ import annotations

import functools
import os
import threading
from collections.abc import Callable, Mapping
from typing import Any

from core.utils.logging import get_logger

logger = get_logger()

# All OpenRag-managed actors are created in this Ray namespace (see
# services/workers/bootstrap.py).
OPENRAG_NAMESPACE = "openrag"

# Records per ``list_actors`` query. Ray's API server rejects a higher limit
# (``RAY_MAX_LIMIT_FROM_API_SERVER``), and it is also where Ray's data source
# stops reading. Ray's own default, 100, drops the rest without a word.
_ACTOR_LIST_LIMIT = 10_000

# Every actor state but DEAD, queried one by one (see ``list_ray_actors``).
_LIVE_STATES = ("DEPENDENCIES_UNREADY", "PENDING_CREATION", "ALIVE", "RESTARTING")

# How long the API waits for the listing it runs on the cluster.
_CLUSTER_LISTING_TIMEOUT_SECONDS = 30.0

# A resource Ray gives the head node alone; a task asking for a share of it runs there.
_HEAD_NODE_RESOURCE = "node:__internal_head__"

# The thread cancelling a listing task that timed out, while it runs. Ray Client
# waits for the head to acknowledge a cancel with no timeout (2.47.1,
# ``DataClient._blocking_send``): the cancel runs on this daemon thread, so it
# holds neither the caller nor the process's exit (the listing thread, which is
# no daemon, still can while a Ray call of its own blocks). One at a time: while
# one still waits, the connection is stalled and another would wait alike.
_cancel_lock = threading.Lock()
_cancel_thread: threading.Thread | None = None


def _list_openrag_actors_in(state: str) -> tuple[list[Any], bool]:
    """Return the ``openrag`` actors in ``state``, and whether Ray returned them all.

    Ray's data source applies a ``state =`` filter itself, so only actors in
    ``state`` count towards its cap; ``ray_namespace`` is applied after the cap,
    so the cap covers that state across every namespace. When Ray reports it
    stopped short, the actors it did return are listed rather than failing the
    whole listing. A full page counts as incomplete too, in case the data
    source's cap was raised above ``_ACTOR_LIST_LIMIT``.
    """
    from ray.util.state import list_actors
    from ray.util.state.exception import RayStateApiException

    filters = [("ray_namespace", "=", OPENRAG_NAMESPACE), ("state", "=", state)]
    try:
        actors = list_actors(filters=filters, limit=_ACTOR_LIST_LIMIT)
    except RayStateApiException as exc:
        # Usually the data source stopping short. Anything else (the API server
        # failing) fails the retry too, and raises as before.
        logger.warning(
            "Ray could not return every {} actor record, retrying without the completeness check: {}", state, exc
        )
        return list_actors(filters=filters, limit=_ACTOR_LIST_LIMIT, raise_on_missing_output=False), False
    return actors, len(actors) < _ACTOR_LIST_LIMIT


def list_ray_actors() -> dict[str, Any]:
    """List OpenRag-managed Ray actors without exposing Ray imports to API routers.

    A Ray Client driver (the API under uvicorn with ``RAY_ADDRESS=ray://…``) cannot
    ask Ray's state API itself: the state client takes ``RAY_ADDRESS`` from the
    environment before any address it is given, and for a ``ray://`` one calls
    ``ray.init``, which raises "Ray Client is already connected" (#1711). A Ray Serve
    replica with that ``RAY_ADDRESS`` (Serve on the chart's cluster) is no client,
    but there each query would connect one, which turns client mode on for the
    whole replica while other requests run. In both cases the listing runs as a Ray
    task on the head (``_list_ray_actors_on_cluster``) and comes back the same.
    Any other process attached to Ray lists here.

    Through the task, the head has ``_CLUSTER_LISTING_TIMEOUT_SECONDS`` to answer
    once the task is submitted: past it the task is cancelled, in the background,
    and the caller gets a 503. That bound is the head's: on a stalled Ray Client
    connection, the function's first upload and ``ray.get``'s wait for the task's
    id and its result can each block longer, as every other Ray call of the process
    does then. The route bounds what a request waits for
    (``api/routers/admin/cluster.py``).
    """
    import ray
    import ray.util.client

    if not ray.util.client.ray.is_connected() and not os.environ.get("RAY_ADDRESS", "").startswith("ray://"):
        return _list_ray_actors_here()

    from core.utils.exceptions import ServiceUnavailableError
    from ray.exceptions import GetTimeoutError

    try:
        # The first submission uploads the function to the head, which loads it
        # there by name: an image on the cluster older than the API's fails here.
        ref = _cluster_listing_task().remote()
    except Exception as exc:
        # Ray Client keeps a function whose upload raised as still uploading, and
        # never uploads it again (2.47.1, ``ClientRemoteFunc._ensure_ref``): the
        # next listing builds the task afresh.
        _cluster_listing_task.cache_clear()
        raise ServiceUnavailableError(f"Ray could not start the actor listing on the cluster: {exc}") from exc
    try:
        return ray.get(ref, timeout=_CLUSTER_LISTING_TIMEOUT_SECONDS)
    except GetTimeoutError as exc:
        _cancel_in_background(ref)
        raise ServiceUnavailableError(
            f"Ray did not list the actors within {_CLUSTER_LISTING_TIMEOUT_SECONDS:.0f} s"
        ) from exc


def _cancel_in_background(ref: Any) -> None:
    """Cancel the listing task on ``_cancel_thread``, unless a cancel is still waiting there."""
    global _cancel_thread
    with _cancel_lock:
        if _cancel_thread is not None and _cancel_thread.is_alive():
            logger.warning("An earlier listing's cancel is still waiting; leaving this listing's task to end")
            return
        _cancel_thread = threading.Thread(
            target=_cancel_listing_task, args=(ref,), name="ray-actor-listing-cancel", daemon=True
        )
        _cancel_thread.start()


def _cancel_listing_task(ref: Any) -> None:
    import ray

    try:
        ray.cancel(ref, force=True)
    except Exception:
        # The timeout may come from a lost connection, which the cancel then hits too.
        logger.warning("Could not cancel the actor listing task", exc_info=True)


@functools.cache
def _cluster_listing_task() -> Any:
    """``_list_ray_actors_on_cluster`` as a Ray task, built once per process.

    It takes no CPU, so a cluster busy indexing still runs it at once, and it is not
    retried: an admin can ask again. It runs on the head node, where Ray's dashboard
    is: by default the dashboard listens on 127.0.0.1 (the chart's
    ``ray.dashboardHost``, the external cluster's ``RAY_DASHBOARD_HOST``) and
    publishes that address, which no other node can reach.
    """
    import ray

    return ray.remote(num_cpus=0, max_retries=0, resources={_HEAD_NODE_RESOURCE: 0.001})(_list_ray_actors_on_cluster)


def _list_ray_actors_on_cluster() -> dict[str, Any]:
    """``_list_ray_actors_here``, run as a task on a cluster worker.

    The worker is no Ray Client, but it may have ``RAY_ADDRESS=ray://…`` in its
    environment: the Ray nodes of an external cluster load the app's ``.env``, and
    the chart's Ray pods its ``env.config``. Ray's state API would then open a new
    Ray Client session on the head for every query. For the listing,
    ``RAY_ADDRESS`` is the GCS address this worker is attached to, from which the
    state API finds the dashboard (which is why the task runs on the head); the
    previous value comes back afterwards. A task worker runs one task at a time, so
    nothing else sees the change.
    """
    import ray

    previous = os.environ.get("RAY_ADDRESS")
    os.environ["RAY_ADDRESS"] = ray.get_runtime_context().gcs_address
    try:
        return _list_ray_actors_here()
    finally:
        if previous is None:
            os.environ.pop("RAY_ADDRESS", None)
        else:
            os.environ["RAY_ADDRESS"] = previous


def _list_ray_actors_here() -> dict[str, Any]:
    """List the actors from this process; ``list_ray_actors`` says where that works.

    Returns ``{"actors": [...], "complete": bool}``. ``complete`` is false when
    Ray could not return every record a query matched; the list may then be
    missing actors.

    Restricted to the ``openrag`` namespace so Ray-internal actors (e.g.
    ``_ray_internal_job_actor_raysubmit_*`` job supervisors, which appear dead
    once their job finishes and have no creation function to restart) don't show
    up in the admin system view.

    The namespace is filtered server-side via ``list_actors(filters=...)`` so
    that the ``limit`` applies *within* the ``openrag`` namespace rather than
    across all namespaces — otherwise accumulated dead Ray-internal job actors
    could push OpenRag's own actors out of the result window. The
    in-comprehension check is kept as cheap defense-in-depth.

    ``restart_ray_actor`` replaces most actors with a new one, and Ray keeps the
    killed actor's record as ``DEAD``, so every restart would otherwise leave a
    dead row next to its live replacement (and count against "alive" in the
    admin overview). A ``DEAD`` record is hidden only once an actor holding its
    name is ``ALIVE`` — the replacement started successfully. While it is still
    pending or restarting, or if it failed, the dead record stays listed (once
    per name) so the admin can see the restart hasn't taken.

    Each state is its own query, with an ``=`` filter. Ray's data source reads
    at most ``_ACTOR_LIST_LIMIT`` records and applies only ``=`` filters before
    that cap, in no particular order, and it keeps up to 100k dead records
    across all namespaces. One query for every state but DEAD could therefore
    lose live actors behind dead records; one query per state only counts
    records in that state.
    """
    actors: list[Any] = []
    complete = True
    for state in _LIVE_STATES:
        in_state, returned_all = _list_openrag_actors_in(state)
        actors.extend(in_state)
        complete = complete and returned_all
    actors.sort(key=lambda actor: actor.actor_id)
    dead, returned_all = _list_openrag_actors_in("DEAD")
    complete = complete and returned_all

    # Names whose dead records add nothing: an ALIVE actor holds the name, or a
    # dead record for it is already listed.
    covered_names = {actor.name for actor in actors if actor.name and actor.state == "ALIVE"}
    for actor in dead:
        if actor.name and actor.name in covered_names:
            continue
        if actor.name:
            covered_names.add(actor.name)
        actors.append(actor)

    return {
        "actors": [
            {
                "actor_id": actor.actor_id,
                "name": actor.name,
                "class_name": actor.class_name,
                "state": actor.state,
                "namespace": actor.ray_namespace,
            }
            for actor in actors
            if actor.ray_namespace == OPENRAG_NAMESPACE
        ],
        "complete": complete,
    }


def ensure_worker_bootstrap(settings: Any) -> None:
    """Initialize the worker bootstrap after Ray has been initialized."""
    from services.workers.bootstrap import initialize_worker_bootstrap

    initialize_worker_bootstrap(settings)


def use_process_concurrency_limiter(settings: Any) -> None:
    """Take this process's inference permits from its own ``ConcurrencyLimiter``, not the Ray actors.

    For the API and the MCP server with ``INDEXING_BACKEND=queue``: chat's
    map-reduce then takes ``llm_chat`` permits, with this pod's share of
    ``LLM_SEMAPHORE``, instead of calling the Ray ``llmSemaphore``, which
    would start a Ray of its own.
    """
    from services.inference.runtime import use_concurrency_limiter

    use_concurrency_limiter(settings)


def get_actor_creation_map() -> Mapping[str, Callable[[], Any]]:
    """Return the Ray actor restart factories created by worker bootstrap."""
    from services.workers.bootstrap import actor_creation_map

    return actor_creation_map


async def restart_ray_actor(actor_name: str) -> str:
    """Restart a named Ray actor and return its actor id."""
    import asyncio

    import ray
    from core.utils.exceptions import ServiceUnavailableError
    from services.workers.ray_utils import call_ray_actor_method_with_timeout

    actor_creation_map = get_actor_creation_map()
    if actor_name not in actor_creation_map:
        raise KeyError(actor_name)

    try:
        actor = ray.get_actor(actor_name, namespace=OPENRAG_NAMESPACE)
    except ValueError:
        actor = None

    restart_capability = getattr(actor, "supports_in_place_restart", None) if actor is not None else None
    renewable_fences = getattr(actor, "renew_file_delete", None) if actor is not None else None
    if actor_name == "TaskStateManager" and restart_capability is not None and renewable_fences is not None:
        # This actor is shared through handles cached by API services and
        # indexer workers. Let Ray reconstruct the same actor incarnation;
        # replacing it with a new actor would leave every cached handle bound
        # to the dead one. Poll a normal actor method because Ray's built-in
        # readiness future can complete just before ordinary calls stop seeing
        # ActorUnavailableError.
        actor_id = actor._actor_id.hex()
        ray.kill(actor, no_restart=False)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 30
        while loop.time() < deadline:
            try:
                remaining = max(0.01, min(1.0, deadline - loop.time()))
                await call_ray_actor_method_with_timeout(
                    submit=lambda: actor.get_pool_info.remote(),
                    timeout=remaining,
                    task_description="TaskStateManager restart readiness",
                )
                return actor_id
            except (ServiceUnavailableError, TimeoutError):
                await asyncio.sleep(0.1)
        raise ServiceUnavailableError(
            "Task state manager did not recover after restart",
            code="TASK_STATE_RECOVERY_TIMEOUT",
        )

    if actor is not None:
        ray.kill(actor, no_restart=True)

    new_actor = actor_creation_map[actor_name]()
    return new_actor._actor_id.hex()
