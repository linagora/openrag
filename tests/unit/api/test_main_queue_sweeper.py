from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock

import pytest


@pytest.mark.asyncio
async def test_api_starts_queue_recovery_without_worker_bootstrap(monkeypatch: pytest.MonkeyPatch) -> None:
    from api import runtime_flags

    monkeypatch.setattr(runtime_flags, "WITH_CHAINLIT_UI", False)
    monkeypatch.setattr(runtime_flags, "WITH_OPENAI_API", False)
    from api import main

    repo = object()
    documents = object()
    vectors = object()
    settings = SimpleNamespace(vectordb=SimpleNamespace(collection_name="docs"))
    container = SimpleNamespace(
        job_repo=repo,
        document_repo=documents,
        vector_store=vectors,
        _require_settings=lambda: settings,
        initialize=Mock(),
        shutdown=Mock(),
    )

    async def initialize(*, seed_users: bool) -> None:
        assert seed_users is True

    async def shutdown() -> None:
        return None

    container.initialize = initialize
    container.shutdown = shutdown
    sweepers: list[SimpleNamespace] = []

    cleaner = object()
    container.originals_cleaner = cleaner

    class TestSweeper:
        def __init__(self, job_repo, *, document_repo, originals_cleaner, vector_store, collection) -> None:
            assert job_repo is repo
            assert originals_cleaner is cleaner
            assert document_repo is documents
            assert vector_store is vectors
            assert collection == "docs"
            self.started = False
            self.closed = False
            sweepers.append(self)

        async def start(self) -> None:
            self.started = True

        async def close(self) -> None:
            self.closed = True

    create_sweeper = main.ServiceContainer.create_queue_sweeper
    container.create_queue_sweeper = lambda: create_sweeper(container)

    monkeypatch.setattr(main.ray, "is_initialized", lambda: True)
    monkeypatch.setattr(main, "ensure_worker_bootstrap", Mock())
    monkeypatch.setattr(main, "ServiceContainer", lambda _settings: container)
    monkeypatch.setattr(main, "prime_max_model_tokens", _async_noop)
    monkeypatch.setattr(main, "set_container", Mock())
    monkeypatch.setattr(main, "describe_metrics_access", lambda _settings: None)
    monkeypatch.setattr(main, "print_startup_banner", Mock())
    monkeypatch.setattr("services.workers.queue_sweeper.QueueSweeper", TestSweeper)

    app = SimpleNamespace(state=SimpleNamespace())
    async with main.lifespan(app):
        assert app.state.queue_sweeper is sweepers[0]
        assert sweepers[0].started is True
        main.ensure_worker_bootstrap.assert_called_once_with(main.settings)

    assert sweepers[0].closed is True


async def _async_noop(*_args, **_kwargs) -> None:
    return None
