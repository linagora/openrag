"""The API's startup with each indexing backend (#1599).

The first part of the no-Ray acceptance test (#1602): with ``INDEXING_BACKEND=queue`` the
lifespan neither starts nor joins Ray, nor creates the worker actors, so it runs
here with both made to fail. The container is a fake: what it builds without
Ray is the container wiring's own test (#1599).
"""

from __future__ import annotations

import ast
import importlib
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from core.config import indexing_backend
from core.utils.exceptions import ConfigError
from cryptography.fernet import Fernet
from services.inference import runtime


@pytest.fixture(scope="module")
def main():
    """``api.main``, imported without Chainlit, whose mount needs the app's working directory.

    The modules it replaces come back afterwards, in ``sys.modules`` and as the ``api`` package's
    attributes, so a later ``from api import main`` gets the original.
    """
    import api

    names = ("api.runtime_flags", "api.main")
    loaded = {name: sys.modules[name] for name in names if name in sys.modules}
    attributes = {
        name: getattr(api, name.rpartition(".")[2]) for name in loaded if hasattr(api, name.rpartition(".")[2])
    }
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("WITH_CHAINLIT_UI", "false")
        for name in names:
            sys.modules.pop(name, None)
        try:
            yield importlib.import_module("api.main")
        finally:
            for name in names:
                sys.modules.pop(name, None)
                attribute = name.rpartition(".")[2]
                if name in attributes:
                    setattr(api, attribute, attributes[name])
                elif hasattr(api, attribute):
                    delattr(api, attribute)
            sys.modules.update(loaded)


@pytest.fixture
def startup(main, monkeypatch):
    """Record what the lifespan starts; Ray and the worker bootstrap fail if it starts them."""
    calls: list[str] = []
    container = MagicMock()
    container.initialize = AsyncMock(side_effect=lambda **_: calls.append("container"))
    container.shutdown = AsyncMock()

    def ray_init(*args, **kwargs):
        calls.append("ray.init")
        raise AssertionError("Ray started")

    def bootstrap(settings):
        calls.append("worker bootstrap")

    monkeypatch.setattr(main.ray, "is_initialized", lambda: False)
    monkeypatch.setattr(main.ray, "init", ray_init)
    monkeypatch.setattr(main, "ensure_worker_bootstrap", bootstrap)

    def build_container(settings):
        # Whether the services the container builds find a concurrency limiter.
        calls.append("container built with a limiter" if runtime.concurrency_limiter() else "container built")
        return container

    monkeypatch.setattr(main, "ServiceContainer", build_container)
    monkeypatch.setattr(main, "prime_max_model_tokens", AsyncMock())
    monkeypatch.setattr(main, "set_container", lambda live: None)
    monkeypatch.delenv("RAY_ADDRESS", raising=False)
    monkeypatch.setenv("INDEXING_SECRETS_KEY", Fernet.generate_key().decode())
    return calls


def _audio_through_an_endpoint(settings, backend: str):
    """The queue backend refuses the local Whisper loader, which transcribes on Ray."""
    file_loaders = settings.loader.file_loaders
    if backend != "queue":
        return file_loaders
    local = {ext for ext, loader in file_loaders.model_dump().items() if loader == "LocalWhisperLoader"}
    return file_loaders.model_copy(update=dict.fromkeys(local, "OpenAIAudioLoader"))


def _backend(main, monkeypatch, backend: str) -> None:
    """Run with *backend* and Ray Serve off, whatever the environment sets."""
    settings = main.settings
    fences = "postgres" if backend == "queue" else settings.loader.file_fences
    loader = settings.loader.model_copy(
        update={
            "indexing_backend": backend,
            "file_fences": fences,
            "file_loaders": _audio_through_an_endpoint(settings, backend),
        }
    )
    ray_settings = settings.ray.model_copy(update={"serve": settings.ray.serve.model_copy(update={"enable": False})})
    monkeypatch.setattr(main, "settings", settings.model_copy(update={"loader": loader, "ray": ray_settings}))


async def _run_lifespan(main) -> None:
    async with main.lifespan(main.app):
        pass


async def test_the_queue_backend_starts_the_api_without_ray(main, monkeypatch, startup):
    monkeypatch.setattr(indexing_backend, "QUEUE_DISPATCHER_AVAILABLE", True)
    _backend(main, monkeypatch, "queue")

    await _run_lifespan(main)

    # Chat's map-reduce takes its permits from the process's limiter, not the Ray llmSemaphore.
    assert startup == ["container built with a limiter", "container"]


async def test_the_queue_backend_without_the_callback_key_stops_the_startup(main, monkeypatch, startup):
    monkeypatch.setattr(indexing_backend, "QUEUE_DISPATCHER_AVAILABLE", True)
    _backend(main, monkeypatch, "queue")
    monkeypatch.delenv("INDEXING_SECRETS_KEY")

    with pytest.raises(ConfigError, match="INDEXING_SECRETS_KEY"):
        await _run_lifespan(main)

    assert startup == []


async def test_the_ray_backend_starts_ray_then_the_workers_then_the_container(main, monkeypatch, startup):
    _backend(main, monkeypatch, "ray")
    monkeypatch.setattr(main, "_init_ray", lambda: startup.append("ray.init"))

    await _run_lifespan(main)

    assert startup == ["ray.init", "worker bootstrap", "container built", "container"]


async def test_a_backend_refused_stops_the_startup_before_anything_starts(main, monkeypatch, startup):
    _backend(main, monkeypatch, "queue")

    with pytest.raises(ConfigError, match="INDEXING_BACKEND=queue"):
        await _run_lifespan(main)

    assert startup == []


def test_the_ray_serve_launcher_checks_the_backend_before_ray_serve_starts(main):
    """``python -m api.main`` runs no lifespan before Ray Serve starts Ray: the launcher checks first."""
    tree = ast.parse(Path(main.__file__).read_text(encoding="utf-8"))
    launcher = next(
        node
        for node in tree.body
        if isinstance(node, ast.If) and ast.unparse(node.test).replace("'", '"') == '__name__ == "__main__"'
    )
    calls = [node for node in ast.walk(launcher) if isinstance(node, ast.Call)]
    checks = [call.lineno for call in calls if ast.unparse(call.func) == "check_indexing_backend"]
    serve_starts = [call.lineno for call in calls if ast.unparse(call.func) in {"serve.start", "_init_ray"}]

    assert checks, "the launcher never calls check_indexing_backend"
    assert serve_starts and min(checks) < min(serve_starts)
