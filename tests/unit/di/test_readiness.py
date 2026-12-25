import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from core.config.root import Settings
from core.models.readiness import ModelEndpointDiscovery
from di.readiness import _check_ray, create_readiness_service
from services.orchestrators.readiness_service import ReadinessService


@pytest.mark.parametrize("reranker_enabled", [False, True])
async def test_wiring_checks_core_dependencies_and_database_endpoint_discovery(monkeypatch, reranker_enabled):
    settings = Settings(
        rdb={"password": "test"},
        reranker={"provider": "infinity", "enabled": reranker_enabled},
        loader={"indexing_backend": "ray"},
    )
    postgres = AsyncMock(side_effect=RuntimeError("database down"))
    milvus = AsyncMock(side_effect=RuntimeError("Milvus down"))
    discovery = AsyncMock(return_value=ModelEndpointDiscovery())
    publisher = MagicMock()
    monkeypatch.setattr("di.readiness._check_ray", AsyncMock(side_effect=RuntimeError("Ray down")))
    monkeypatch.setattr(
        "di.readiness.MODEL_ENDPOINT_READINESS_METRICS",
        SimpleNamespace(publish=publisher),
        raising=False,
    )
    container = SimpleNamespace(
        _require_settings=lambda: settings,
        catalog_store=SimpleNamespace(check_health=postgres),
        vector_store=SimpleNamespace(check_health=milvus),
        model_endpoint_repo=SimpleNamespace(discover_readiness_targets=discovery),
    )
    service = create_readiness_service(container)
    expected = {
        "postgres": "unavailable",
        "milvus": "unavailable",
        "ray": "unavailable",
        "embedder": "unresolvable",
        "llm": "unresolvable",
        "model_endpoint_discovery": "ok",
    }
    if reranker_enabled:
        expected["reranker"] = "unresolvable"
    assert await service.check() == expected
    default_model_kinds = ("embedder", "llm", "vlm", "reranker") if reranker_enabled else ("embedder", "llm", "vlm")
    discovery.assert_awaited_once_with(default_model_kinds=default_model_kinds)
    publisher.assert_called_once()


@pytest.mark.parametrize("env_value,expected", [(None, False), ("true", True)])
def test_wiring_gates_on_the_embedder_only_when_the_env_opts_in(monkeypatch, tmp_path, env_value, expected):
    """READINESS_REQUIRE_EMBEDDER reaches the service /ready consults, and is off
    when unset (#1106): every replica shares the embedder."""
    from core.config import load_config

    (tmp_path / "config.yaml").write_text("retriever:\n  type: single\n", encoding="utf-8")
    monkeypatch.delenv("READINESS_REQUIRE_EMBEDDER", raising=False)
    if env_value is not None:
        monkeypatch.setenv("READINESS_REQUIRE_EMBEDDER", env_value)
    settings = load_config(config_path=tmp_path)
    container = SimpleNamespace(
        _require_settings=lambda: settings,
        catalog_store=SimpleNamespace(check_health=AsyncMock()),
        vector_store=SimpleNamespace(check_health=AsyncMock()),
        job_repo=SimpleNamespace(check_queue_readable=AsyncMock()),
        model_endpoint_repo=SimpleNamespace(discover_readiness_targets=AsyncMock()),
    )

    assert create_readiness_service(container).requires_embedder is expected


@pytest.mark.parametrize(
    ("loader", "kinds"),
    [
        ({"indexing_backend": "ray", "file_loaders": {"wav": "OpenAIAudioLoader"}}, ("stt",)),
        ({"indexing_backend": "ray"}, ()),
        # The queue's default audio loader (#1590).
        ({}, ("stt",)),
    ],
)
async def test_wiring_includes_stt_default_only_for_remote_audio_loader(monkeypatch, loader, kinds):
    settings = Settings(rdb={"password": "test"}, reranker={"provider": "infinity", "enabled": False}, loader=loader)
    discovery = AsyncMock(return_value=ModelEndpointDiscovery())
    monkeypatch.setattr("di.readiness._check_ray", AsyncMock())
    container = SimpleNamespace(
        _require_settings=lambda: settings,
        catalog_store=SimpleNamespace(check_health=AsyncMock()),
        vector_store=SimpleNamespace(check_health=AsyncMock()),
        job_repo=SimpleNamespace(check_queue_readable=AsyncMock()),
        model_endpoint_repo=SimpleNamespace(discover_readiness_targets=discovery),
    )

    await create_readiness_service(container).snapshot()

    discovery.assert_awaited_once_with(default_model_kinds=("embedder", "llm", "vlm", *kinds))


async def test_ray_probe_requires_a_successful_actor_call(monkeypatch):
    monkeypatch.setattr("di.readiness._ray_actor", None)
    monkeypatch.setattr("di.readiness.ray.is_initialized", lambda: True)
    method = AsyncMock(return_value={"pool_size": 1})
    actor = SimpleNamespace(get_pool_info=SimpleNamespace(remote=method))
    lookup = MagicMock(return_value=actor)
    monkeypatch.setattr("di.readiness.ray.get_actor", lookup)
    await _check_ray()
    lookup.assert_called_once_with("TaskStateManager", namespace="openrag")
    method.assert_awaited_once()


async def test_ray_probe_rejects_uninitialized_ray(monkeypatch):
    monkeypatch.setattr("di.readiness._ray_actor", None)
    monkeypatch.setattr("di.readiness.ray.is_initialized", lambda: False)
    with pytest.raises(RuntimeError, match="not initialized"):
        await _check_ray()


async def test_ray_probe_reuses_actor_handle_until_it_fails(monkeypatch):
    monkeypatch.setattr("di.readiness._ray_actor", None)
    monkeypatch.setattr("di.readiness.ray.is_initialized", lambda: True)
    method = AsyncMock(return_value={"pool_size": 1})
    actor = SimpleNamespace(get_pool_info=SimpleNamespace(remote=method))
    lookup = MagicMock(return_value=actor)
    monkeypatch.setattr("di.readiness.ray.get_actor", lookup)
    await _check_ray()
    await _check_ray()
    lookup.assert_called_once_with("TaskStateManager", namespace="openrag")
    assert method.await_count == 2


async def test_timed_out_ray_probe_reuses_the_in_flight_actor_lookup(monkeypatch):
    monkeypatch.setattr("di.readiness._ray_actor", None)
    monkeypatch.setattr("di.readiness.ray.is_initialized", lambda: True)
    release_lookup = threading.Event()
    lookup_started = threading.Event()
    method = AsyncMock(return_value={"pool_size": 1})
    actor = SimpleNamespace(get_pool_info=SimpleNamespace(remote=method))

    def blocked_lookup(*args, **kwargs):
        lookup_started.set()
        release_lookup.wait(timeout=1)
        return actor

    lookup = MagicMock(side_effect=blocked_lookup)
    monkeypatch.setattr("di.readiness.ray.get_actor", lookup)
    service = ReadinessService({"ray": _check_ray}, timeout=0.01, cache_ttl=0)

    try:
        assert await service.check() == {"ray": "timeout"}
        assert lookup_started.wait(timeout=1)
        assert await service.check() == {"ray": "timeout"}
        assert await service.check() == {"ray": "timeout"}
        assert lookup.call_count == 1
        assert await asyncio.wait_for(asyncio.to_thread(lambda: "available"), timeout=0.1) == "available"
    finally:
        release_lookup.set()


@pytest.mark.parametrize("queue_check", [None, RuntimeError("jobs table unreadable")])
async def test_queue_backend_checks_the_jobs_table_instead_of_ray(monkeypatch, queue_check):
    """With INDEXING_BACKEND=queue there is no task-state actor: the queue's own table is the dependency (#1600)."""
    settings = Settings(rdb={"password": "test"})
    settings = settings.model_copy(update={"loader": settings.loader.model_copy(update={"indexing_backend": "queue"})})
    ray_check = AsyncMock()
    monkeypatch.setattr("di.readiness._check_ray", ray_check)
    readable = AsyncMock(side_effect=queue_check)
    container = SimpleNamespace(
        _require_settings=lambda: settings,
        catalog_store=SimpleNamespace(check_health=AsyncMock()),
        vector_store=SimpleNamespace(check_health=AsyncMock()),
        job_repo=SimpleNamespace(check_queue_readable=readable),
        model_endpoint_repo=SimpleNamespace(
            discover_readiness_targets=AsyncMock(return_value=ModelEndpointDiscovery())
        ),
    )

    checks = await create_readiness_service(container).check()

    assert "ray" not in checks
    assert checks["queue"] == ("ok" if queue_check is None else "unavailable")
    readable.assert_awaited_once()
    ray_check.assert_not_awaited()
