"""The admin actor routes answer for the indexing backend (#1600): the queue backend has no Ray actors."""

from __future__ import annotations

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


async def test_the_ray_listing_runs_off_the_event_loop(monkeypatch, async_client_factory, ray_routes):
    """Ray's state API blocks, and the admin UI asks for this list often: it must not hold up other requests."""
    listing, _ = ray_routes
    ran_in: list[threading.Thread] = []
    listing.side_effect = lambda: ran_in.append(threading.current_thread()) or {"actors": [], "complete": True}

    async with async_client_factory(_app(monkeypatch, "ray")) as client:
        assert (await client.get("/actors/")).status_code == 200

    assert ran_in and ran_in[0] is not threading.current_thread()
    # A thread of its own: a hung Ray dashboard must not use up the ones other blocking calls share.
    assert ran_in[0].name.startswith("ray-actor-listing")
