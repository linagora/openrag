"""The admin actor routes answer for the indexing backend (#1600): the queue backend has no Ray actors."""

from __future__ import annotations

import asyncio
import gc
import threading
from unittest.mock import AsyncMock, MagicMock

import pytest
from api.dependencies.auth import require_admin
from api.error_handlers import register_error_handlers
from api.routers.admin import cluster
from core.config.root import Settings
from fastapi import FastAPI


def _app(monkeypatch, backend: str) -> FastAPI:
    settings = Settings(rdb={"password": "x"})
    settings = settings.model_copy(update={"loader": settings.loader.model_copy(update={"indexing_backend": backend})})
    monkeypatch.setattr(cluster, "load_config", lambda: settings)
    app = FastAPI()
    register_error_handlers(app)
    app.include_router(cluster.router, prefix="/actors")
    app.dependency_overrides[require_admin] = lambda: {"id": 1, "is_admin": True}
    return app


# Every event a test's listings wait on: set at teardown, so a test that fails
# before releasing its listings doesn't leave the listing thread blocked for the next.
_GATES: list[threading.Event] = []


@pytest.fixture(autouse=True)
def _no_listing_in_flight():
    """A listing left in flight by one test must not answer the next one."""
    cluster._listing_in_flight = None
    yield
    for gate in _GATES:
        gate.set()
    _GATES.clear()
    cluster._listing_executor.submit(lambda: None).result(10)
    cluster._listing_in_flight = None


def _started(event: threading.Event):
    async def wait() -> None:
        assert await asyncio.to_thread(event.wait, 5), "the listing never started"

    return wait()


@pytest.fixture
def ray_routes(monkeypatch):
    listing = MagicMock(return_value={"actors": [{"name": "TaskStateManager", "state": "ALIVE"}], "complete": True})
    restart = AsyncMock(return_value="actor-2")
    monkeypatch.setattr(cluster, "list_ray_actor_states", listing)
    monkeypatch.setattr(cluster, "restart_ray_actor", restart)
    return listing, restart


async def test_queue_lists_no_actors_and_never_asks_ray(monkeypatch, async_client_factory, ray_routes):
    listing, _ = ray_routes
    async with async_client_factory(_app(monkeypatch, "queue")) as client:
        response = await client.get("/actors/")

    assert response.status_code == 200
    assert response.json() == {"actors": [], "complete": True, "backend": "queue"}
    listing.assert_not_called()


async def test_queue_refuses_an_actor_restart_with_a_conflict(monkeypatch, async_client_factory, ray_routes):
    _, restart = ray_routes
    async with async_client_factory(_app(monkeypatch, "queue")) as client:
        response = await client.post("/actors/TaskStateManager/restart")

    assert response.status_code == 409
    assert response.json()["detail"].startswith("[QUEUE_BACKEND_HAS_NO_ACTORS]")
    restart.assert_not_awaited()


async def test_ray_lists_its_actors_and_names_its_backend(monkeypatch, async_client_factory, ray_routes):
    async with async_client_factory(_app(monkeypatch, "ray")) as client:
        listed = await client.get("/actors/")
        restarted = await client.post("/actors/TaskStateManager/restart")

    assert listed.json() == {
        "actors": [{"name": "TaskStateManager", "state": "ALIVE"}],
        "complete": True,
        "backend": "ray",
    }
    assert restarted.status_code == 200
    assert restarted.json()["actor_id"] == "actor-2"


def _blocking_listing(ray_routes):
    """Make the listing wait for ``release``; ``threads`` records where each one ran."""
    listing, _ = ray_routes
    release, started = threading.Event(), threading.Event()
    _GATES.append(release)
    threads: list[str] = []

    def blocked():
        threads.append(threading.current_thread().name)
        started.set()
        assert release.wait(5), "the test never released the listing"
        return {"actors": [], "complete": True}

    listing.side_effect = blocked
    return listing, release, started, threads


async def _until(condition, what: str) -> None:
    for _ in range(500):
        if condition():
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"timed out waiting until {what}")


def _waiting_requests() -> int:
    """Requests attached to the listing in flight: each adds two callbacks to it."""
    listing = cluster._listing_in_flight
    return 0 if listing is None else len(listing._done_callbacks) // 2


async def test_the_ray_listing_runs_on_its_own_thread_off_the_event_loop(monkeypatch, async_client_factory, ray_routes):
    """Ray's state API blocks: not on the loop, and not in the default executor the API's other calls share."""
    _listing, release, _, threads = _blocking_listing(ray_routes)
    release.set()

    async with async_client_factory(_app(monkeypatch, "ray")) as client:
        assert (await client.get("/actors/")).status_code == 200

    assert threads and threads[0].startswith("ray-actor-listing")


async def test_requests_during_a_listing_wait_for_it_instead_of_starting_another(
    monkeypatch, async_client_factory, ray_routes
):
    """The System page asks on every visit and every 15 s: a slow Ray must not stack up listings."""
    listing, release, started, _ = _blocking_listing(ray_routes)

    async with async_client_factory(_app(monkeypatch, "ray")) as client:
        first = asyncio.ensure_future(client.get("/actors/"))
        await _started(started)
        second = asyncio.ensure_future(client.get("/actors/"))
        await _until(lambda: _waiting_requests() == 2, "the second request joined the listing")
        release.set()
        responses = await asyncio.gather(first, second)

    assert [response.status_code for response in responses] == [200, 200]
    listing.assert_called_once()


async def test_a_listing_past_the_wait_answers_503_and_the_next_request_waits_for_it(
    monkeypatch, async_client_factory, ray_routes
):
    listing, release, started, _ = _blocking_listing(ray_routes)
    monkeypatch.setattr(cluster, "_LISTING_WAIT_SECONDS", 0.05)

    async with async_client_factory(_app(monkeypatch, "ray")) as client:
        timed_out = await client.get("/actors/")
        await _started(started)
        monkeypatch.setattr(cluster, "_LISTING_WAIT_SECONDS", 5.0)
        joined = asyncio.ensure_future(client.get("/actors/"))
        await _until(lambda: _waiting_requests() == 2, "the next request joined the listing")
        release.set()
        assert (await joined).status_code == 200

    assert timed_out.status_code == 503
    assert timed_out.json()["detail"].startswith("[SERVICE_UNAVAILABLE]")
    listing.assert_called_once()


async def test_a_failed_listing_answers_its_error_and_the_next_request_lists_again(
    monkeypatch, async_client_factory, ray_routes
):
    from core.utils.exceptions import ServiceUnavailableError

    listing, _ = ray_routes
    listing.side_effect = [
        ServiceUnavailableError("Ray did not list the actors within 30 s"),
        {"actors": [], "complete": True},
    ]

    async with async_client_factory(_app(monkeypatch, "ray")) as client:
        failed = await client.get("/actors/")
        listed = await client.get("/actors/")

    assert failed.status_code == 503
    assert listed.status_code == 200
    assert listing.call_count == 2


async def test_a_listing_that_fails_after_its_requests_gave_up_logs_nothing_unread(
    monkeypatch, async_client_factory, ray_routes
):
    """Nobody waits for it any more: its failure must not end up as asyncio's "never retrieved" error."""
    listing, release, started, _ = _blocking_listing(ray_routes)
    fail = listing.side_effect

    def blocked_then_fails():
        fail()
        raise RuntimeError("the dashboard went away")

    listing.side_effect = blocked_then_fails
    monkeypatch.setattr(cluster, "_LISTING_WAIT_SECONDS", 0.05)
    read: list[asyncio.Future] = []
    discard = cluster._discard_outcome
    monkeypatch.setattr(cluster, "_discard_outcome", lambda waiting: (discard(waiting), read.append(waiting)))
    unread: list[dict] = []
    loop = asyncio.get_running_loop()
    previous = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, context: unread.append(context))
    try:
        async with async_client_factory(_app(monkeypatch, "ray")) as client:
            assert (await client.get("/actors/")).status_code == 503
        await _started(started)
        release.set()
        await _until(lambda: read, "the request's copy of the failure was read")
        read.clear()
        gc.collect()
        await asyncio.sleep(0)
    finally:
        loop.set_exception_handler(previous)

    assert unread == []


async def test_a_restart_makes_the_next_listing_a_new_one(monkeypatch, async_client_factory, ray_routes):
    """The page lists the actors right after a restart: not with a listing that began before it."""
    listing, release, started, _ = _blocking_listing(ray_routes)

    async with async_client_factory(_app(monkeypatch, "ray")) as client:
        before = asyncio.ensure_future(client.get("/actors/"))
        await _started(started)
        listing_before = cluster._listing_in_flight
        assert (await client.post("/actors/TaskStateManager/restart")).status_code == 200
        after = asyncio.ensure_future(client.get("/actors/"))
        await _until(
            lambda: cluster._listing_in_flight not in (None, listing_before),
            "the request after the restart started a listing of its own",
        )
        release.set()
        assert [response.status_code for response in await asyncio.gather(before, after)] == [200, 200]

    assert listing.call_count == 2


def _gated_listings(ray_routes):
    """Listing ``i`` waits for ``gates[i]``; ``started[i]`` is set once it runs."""
    listing, _ = ray_routes
    gates = [threading.Event() for _ in range(3)]
    _GATES.extend(gates)
    started = [threading.Event() for _ in range(3)]
    calls = iter(range(3))

    def gated():
        i = next(calls)
        started[i].set()
        assert gates[i].wait(5), f"the test never released listing {i}"
        return {"actors": [], "complete": True}

    listing.side_effect = gated
    return listing, gates, started


async def test_restarts_queue_at_most_one_listing_behind_the_running_one(monkeypatch, async_client_factory, ray_routes):
    """A listing still queued starts after the restart: kept, so restarts in a row don't stack listings."""
    listing, gates, started = _gated_listings(ray_routes)

    async with async_client_factory(_app(monkeypatch, "ray")) as client:
        polls = [asyncio.ensure_future(client.get("/actors/"))]
        await _started(started[0])
        running = cluster._listing_in_flight
        assert (await client.post("/actors/TaskStateManager/restart")).status_code == 200
        polls.append(asyncio.ensure_future(client.get("/actors/")))
        await _until(lambda: cluster._listing_in_flight not in (None, running), "a listing queued behind it")
        queued = cluster._listing_in_flight
        assert (await client.post("/actors/TaskStateManager/restart")).status_code == 200
        assert cluster._listing_in_flight is queued
        polls.append(asyncio.ensure_future(client.get("/actors/")))
        await _until(lambda: _waiting_requests() == 2, "the third poll joined the queued listing")
        gates[0].set()
        await _started(started[1])
        # The listing the first restart forgot has ended: it must not forget the one after it.
        assert cluster._listing_in_flight is queued
        gates[1].set()
        assert [response.status_code for response in await asyncio.gather(*polls)] == [200, 200, 200]

    assert listing.call_count == 2


async def test_a_request_that_gives_up_on_a_queued_listing_leaves_it_to_the_others(
    monkeypatch, async_client_factory, ray_routes
):
    listing, gates, started = _gated_listings(ray_routes)

    async with async_client_factory(_app(monkeypatch, "ray")) as client:
        first = asyncio.ensure_future(client.get("/actors/"))
        await _started(started[0])
        assert (await client.post("/actors/TaskStateManager/restart")).status_code == 200
        monkeypatch.setattr(cluster, "_LISTING_WAIT_SECONDS", 0.05)
        assert (await client.get("/actors/")).status_code == 503
        queued = cluster._listing_in_flight
        assert queued is not None and not queued.cancelled()
        monkeypatch.setattr(cluster, "_LISTING_WAIT_SECONDS", 5.0)
        joined = asyncio.ensure_future(client.get("/actors/"))
        await _until(lambda: _waiting_requests() == 2, "the next request joined the queued listing")
        gates[0].set()
        gates[1].set()
        assert [response.status_code for response in await asyncio.gather(first, joined)] == [200, 200]

    assert listing.call_count == 2


async def test_a_failed_restart_also_makes_the_next_listing_a_new_one(monkeypatch, async_client_factory, ray_routes):
    """It may have killed the actor before failing: the listing that began before it is stale too."""
    from core.utils.exceptions import ServiceUnavailableError

    listing, restart = ray_routes
    listing_mock, release, started, _ = _blocking_listing(ray_routes)
    restart.side_effect = ServiceUnavailableError("the task state did not recover")

    async with async_client_factory(_app(monkeypatch, "ray")) as client:
        before = asyncio.ensure_future(client.get("/actors/"))
        await _started(started)
        listing_before = cluster._listing_in_flight
        assert (await client.post("/actors/TaskStateManager/restart")).status_code == 503
        after = asyncio.ensure_future(client.get("/actors/"))
        await _until(
            lambda: cluster._listing_in_flight not in (None, listing_before),
            "the request after the failed restart started a listing of its own",
        )
        release.set()
        assert [response.status_code for response in await asyncio.gather(before, after)] == [200, 200]

    assert listing_mock.call_count == 2
