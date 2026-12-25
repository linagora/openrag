from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from core.config.model_endpoints import ModelEndpointConfig
from core.models.catalog import CONTENT_CLAIM_TOKEN_METADATA_KEY
from core.utils import object_keys
from core.utils.exceptions import ConfigError, NoIndexableContentError, NotFoundError, ValidationError
from core.utils.failure_kind import Failure
from services.storage.fs_object_store import FsObjectStore


class _NativeChunker:
    def chunk(self, document, partition: str = "default"):
        return []


class _BrokenChunker:
    pass


class _NonCallableChunker:
    chunk = None


def test_indexer_worker_actor_is_ray_serializable() -> None:
    import ray.cloudpickle as cloudpickle
    from services.workers.indexer_pool import IndexerWorkerActor

    cloudpickle.dumps(IndexerWorkerActor.__ray_metadata__.modified_class)


@pytest.mark.asyncio
async def test_indexer_worker_actor_exposes_stage_writer_drain() -> None:
    from services.workers.indexer_pool import IndexerWorkerActor

    actor_class = IndexerWorkerActor.__ray_metadata__.modified_class
    actor = object.__new__(actor_class)
    worker = SimpleNamespace(close_stage_writer=AsyncMock())
    actor._worker = worker

    await actor.close_stage_writer()

    worker.close_stage_writer.assert_awaited_once_with()


def test_stage_progress_sidecar_is_optional_at_startup_and_reconnected_later(monkeypatch) -> None:
    from services.workers.indexer_pool import IndexerWorkerActor
    from services.workers.stage_progress_manager import TASK_STAGE_PROGRESS_MANAGER_NAME

    actor_class = IndexerWorkerActor.__ray_metadata__.modified_class
    actor = object.__new__(actor_class)
    actor._namespace = "custom-workers"
    actor._stage_progress_manager = None
    actor._logger = MagicMock()
    manager = object()
    get_actor = MagicMock(side_effect=[ValueError("actor not found"), TimeoutError("lookup timed out"), manager])
    monkeypatch.setattr("services.workers.indexer_pool.ray.get_actor", get_actor)

    assert actor._get_stage_progress_manager() is None
    assert actor._get_stage_progress_manager() is None
    assert actor._get_stage_progress_manager() is manager
    actor._logger.warning.assert_called_once()
    assert get_actor.call_args_list == [
        ((TASK_STAGE_PROGRESS_MANAGER_NAME,), {"namespace": "custom-workers"}),
        ((TASK_STAGE_PROGRESS_MANAGER_NAME,), {"namespace": "custom-workers"}),
        ((TASK_STAGE_PROGRESS_MANAGER_NAME,), {"namespace": "custom-workers"}),
    ]


def test_build_pipeline_timeouts_bounds_parse_from_config() -> None:
    """The pipeline must bound the parse stage at loader.parse_timeout so a wedged
    parse fails that file instead of stalling indexing (#571)."""
    from services.workers.indexer_pool import _build_pipeline_timeouts

    cfg = SimpleNamespace(loader=SimpleNamespace(parse_timeout=42))

    timeouts = _build_pipeline_timeouts(cfg)

    assert timeouts.parse == 42


def test_build_chunker_returns_native_chunker(monkeypatch: pytest.MonkeyPatch) -> None:
    import core.chunking.factory as factory
    from services.workers.indexer_pool import _build_chunker

    native = _NativeChunker()
    seen_windows: list[int | None] = []

    def create_chunker(_cfg, window: int | None = None):
        seen_windows.append(window)
        return native

    monkeypatch.setattr(factory, "create_chunker", create_chunker)

    assert _build_chunker(object(), 4096) is native
    assert seen_windows == [4096]


def test_build_chunker_from_config_forwards_embedder_window(monkeypatch: pytest.MonkeyPatch) -> None:
    import core.chunking.factory as factory
    from services.workers.indexer_pool import _build_chunker_from_config

    native = _NativeChunker()
    seen_windows: list[int | None] = []

    def create_chunker(_cfg, window: int | None = None):
        seen_windows.append(window)
        return native

    monkeypatch.setattr(factory, "create_chunker", create_chunker)

    assert _build_chunker_from_config(object(), 2048) is native
    assert seen_windows == [2048]


def test_build_chunker_rejects_invalid_chunker(monkeypatch: pytest.MonkeyPatch) -> None:
    import core.chunking.factory as factory
    from services.workers.indexer_pool import _build_chunker

    monkeypatch.setattr(factory, "create_chunker", lambda _cfg, _window=None: _BrokenChunker())

    with pytest.raises(TypeError, match="chunk"):
        _build_chunker(object())


def test_build_chunker_rejects_non_callable_chunk_attr(monkeypatch: pytest.MonkeyPatch) -> None:
    import core.chunking.factory as factory
    from services.workers.indexer_pool import _build_chunker

    monkeypatch.setattr(factory, "create_chunker", lambda _cfg, _window=None: _NonCallableChunker())

    with pytest.raises(TypeError, match="chunk"):
        _build_chunker(object())


@pytest.mark.asyncio
async def test_catalog_initialization_is_single_flight() -> None:
    from services.workers.indexer_pool import IndexerWorkerActor

    actor_class = IndexerWorkerActor.__ray_metadata__.modified_class
    pool = actor_class.__new__(actor_class)

    class Store:
        def __init__(self) -> None:
            self.calls = 0

        async def initialize(self) -> None:
            self.calls += 1
            await asyncio.sleep(0)

    store = Store()
    pool._catalog_store = store
    pool._catalog_initialized = False
    pool._catalog_init_lock = asyncio.Lock()

    await asyncio.gather(*(pool._ensure_catalog() for _ in range(20)))

    assert store.calls == 1
    assert pool._catalog_initialized is True


def test_build_indexer_pool_uses_current_protocol_dispatcher_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import core.config
    import services.workers.indexer_pool as module

    options_calls = []
    remote_calls = []

    class Options:
        def __init__(self, kwargs):
            self._kwargs = kwargs

        def remote(self, **rkwargs):
            remote_calls.append(rkwargs)
            return "dispatcher-actor"

    def fake_options(**kwargs):
        options_calls.append(kwargs)
        return Options(kwargs)

    cfg = SimpleNamespace(ray=SimpleNamespace(indexer=SimpleNamespace(pool_size=3, max_tasks_per_worker=4)))
    monkeypatch.setattr(core.config, "load_config", lambda: cfg)
    monkeypatch.setattr(module.IndexerPool, "options", fake_options)

    pool = module.build_indexer_pool()

    # A single shared dispatcher actor — not one client object per replica.
    assert pool == "dispatcher-actor"
    assert len(options_calls) == 1
    opts = options_calls[0]
    # A protocol-specific name prevents a rolling deployment from attaching to
    # a detached actor that still runs the previous claim implementation.
    assert opts["name"] == "IndexerPoolDispatcher-v27"
    assert opts["namespace"] == "openrag"
    assert opts["get_if_exists"] is True
    assert opts["lifetime"] == "detached"
    # max_concurrency bounds concurrent submit() calls → whole-fleet capacity.
    assert opts["max_concurrency"] == 12
    # Detached actors default to max_restarts=0: without this the dispatcher
    # stays dead after a crash until the next deploy (#846).
    assert opts["max_restarts"] == 5
    # pool_size / max_tasks_per_worker are passed to the actor constructor.
    assert remote_calls == [{"pool_size": 3, "max_tasks_per_worker": 4, "namespace": "openrag"}]


def test_indexer_pool_actor_spawns_pool_size_detached_workers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import services.workers.indexer_pool as module

    calls = []
    remote_calls = []

    class Options:
        def __init__(self, kwargs):
            self._kwargs = kwargs

        def remote(self, namespace):
            remote_calls.append(namespace)
            return f"actor-{self._kwargs['name']}"

    def fake_options(**kwargs):
        calls.append(kwargs)
        return Options(kwargs)

    monkeypatch.setattr(module.IndexerWorkerActor, "options", fake_options)

    actor_class = module.IndexerPool.__ray_metadata__.modified_class
    pool = actor_class(pool_size=3, max_tasks_per_worker=4, namespace="tenant-ray")

    # One detached worker actor per pool_size slot, each capped at max_tasks_per_worker.
    assert len(pool._workers) == 3
    assert {c["name"] for c in calls} == {
        "IndexerWorker-v27-0",
        "IndexerWorker-v27-1",
        "IndexerWorker-v27-2",
    }
    for c in calls:
        assert c["lifetime"] == "detached"
        assert c["max_concurrency"] == 4
        assert c["max_restarts"] == 5  # a worker that OOMs must come back (#846)
        assert c["get_if_exists"] is True
        assert c["namespace"] == "tenant-ray"
    assert remote_calls == ["tenant-ray", "tenant-ray", "tenant-ray"]


def test_build_topic_tagger_factory_resolves_named_llm(monkeypatch: pytest.MonkeyPatch) -> None:
    from core.llm import llm_registry
    from services.workers.indexer_pool import _build_topic_tagger_factory

    class ProbeLLM:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    llm_registry.register("topic-probe")(ProbeLLM)
    cfg = SimpleNamespace(
        models=SimpleNamespace(
            llm={
                "topic-a": ModelEndpointConfig(
                    endpoint="http://llm:8000/v1",
                    model_name="topic-model",
                    timeout=9.0,
                    extra={"implementation": "topic-probe", "temperature": 0.1},
                )
            }
        ),
        llm=SimpleNamespace(base_url="", model=""),
        semaphore=SimpleNamespace(llm_semaphore=7),
        paths=SimpleNamespace(prompts_dir="/tmp/prompts"),
        prompts=SimpleNamespace(topic_tagger="topic.txt"),
    )
    monkeypatch.setattr("core.prompts.load_template_by_key", lambda *_args: "extract topics")

    factory = _build_topic_tagger_factory(cfg)
    tagger = factory("topic-a")

    assert tagger._llm.kwargs["endpoint"] == "http://llm:8000/v1"
    assert tagger._llm.kwargs["model_name"] == "topic-model"
    assert tagger._llm.kwargs["temperature"] == 0.1
    # Topic tagging counts against the same cluster-wide LLM limit as
    # contextualization (#1364).
    assert (tagger._permit()._name, tagger._permit()._namespace) == ("llmSemaphore", "openrag")
    assert tagger._permit()._max_concurrent_ops == 7


def test_worker_factories_do_not_forward_the_env_managed_marker(monkeypatch: pytest.MonkeyPatch) -> None:
    """`managed_by` is bookkeeping, not a constructor kwarg — and never a request field.

    Every seeded endpoint now carries the marker in `extra`, and the worker
    factories splat `extra` straight into the client. Forwarding it would push
    `managed_by: "env"` into the provider payload, which a strict
    OpenAI-compatible service rejects with a 400 — failing indexing rather than
    anything visibly related to the marker.
    """
    from core.config.model_endpoints import (
        ENV_MANAGED_KEY,
        ENV_MANAGED_VALUE,
        LLM_CONTEXT_SIZE_KEY,
        LLM_OUTPUT_TOKENS_KEY,
    )
    from core.llm import llm_registry
    from services.workers.indexer_pool import _build_topic_tagger_factory

    class ProbeLLM:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    llm_registry.register("marker-probe")(ProbeLLM)
    cfg = SimpleNamespace(
        models=SimpleNamespace(
            llm={
                "topic-a": ModelEndpointConfig(
                    endpoint="http://llm:8000/v1",
                    model_name="topic-model",
                    timeout=9.0,
                    extra={
                        "implementation": "marker-probe",
                        "temperature": 0.1,
                        ENV_MANAGED_KEY: ENV_MANAGED_VALUE,
                        LLM_CONTEXT_SIZE_KEY: 8192,
                        LLM_OUTPUT_TOKENS_KEY: 1024,
                    },
                )
            }
        ),
        llm=SimpleNamespace(base_url="", model=""),
        semaphore=SimpleNamespace(llm_semaphore=7),
        paths=SimpleNamespace(prompts_dir="/tmp/prompts"),
        prompts=SimpleNamespace(topic_tagger="topic.txt"),
    )
    monkeypatch.setattr("core.prompts.load_template_by_key", lambda *_args: "extract topics")

    tagger = _build_topic_tagger_factory(cfg)("topic-a")

    assert ENV_MANAGED_KEY not in tagger._llm.kwargs
    assert "implementation" not in tagger._llm.kwargs
    # The LLM token budgets are the same class of control key. di/factories.py
    # already stripped them, but these worker factories did not — so they leaked
    # into every worker-issued request until both sides shared one set.
    assert LLM_CONTEXT_SIZE_KEY not in tagger._llm.kwargs
    assert LLM_OUTPUT_TOKENS_KEY not in tagger._llm.kwargs
    assert tagger._llm.kwargs["temperature"] == 0.1  # real kwargs still forwarded


def test_build_contextualizer_factory_returns_factory_for_later_hydration(tmp_path) -> None:
    # With no LLM configured at build time the factory is still returned (the
    # registry is hydrated from the DB later) — resolving an unknown name raises
    # KeyError, which the pipeline catches and skips. It must raise *before*
    # touching the prompt/semaphore, so neither is needed in this cfg.
    from services.workers.indexer_pool import _build_contextualizer_factory

    cfg = SimpleNamespace(
        models=SimpleNamespace(llm={}),
        llm=SimpleNamespace(base_url="", model="", api_key=""),
        chunker=SimpleNamespace(contextualization_timeout=12, max_concurrent_contextualization=3),
        paths=SimpleNamespace(prompts_dir=str(tmp_path)),
        prompts=SimpleNamespace(chunk_contextualizer="chunk_contextualizer_tmpl.txt"),
    )

    factory = _build_contextualizer_factory(cfg)
    assert factory is not None
    with pytest.raises(KeyError):
        factory("default")


def test_build_parser_factory_delegates_to_strategy_and_caches() -> None:
    # The parser factory must route a preset's parsing_strategy through the
    # dispatcher's for_pdf_strategy (so pymupdf/docling are honored, not the
    # global default) and cache per strategy so no backend/pool is duplicated.
    from services.workers.indexer_pool import _build_parser_factory

    calls: list[str] = []

    class _FakeDispatcher:
        def for_pdf_strategy(self, strategy: str):
            calls.append(strategy)
            return SimpleNamespace(strategy=strategy)

    factory = _build_parser_factory(_FakeDispatcher())

    first = factory("pymupdf")
    assert first.strategy == "pymupdf"
    assert factory("pymupdf") is first  # cached: built once per strategy
    assert factory("docling").strategy == "docling"
    assert calls == ["pymupdf", "docling"]  # no rebuild for the repeated strategy


def test_contextualizer_factory_reads_live_registry(tmp_path) -> None:
    # The factory holds a live reference to cfg.models.llm: a name added to the
    # registry AFTER the factory is built (mimicking the indexer's lazy DB
    # hydration) must resolve without rebuilding the factory.
    from core.config.model_endpoints import ModelEndpointConfig
    from core.llm import llm_registry
    from services.workers.indexer_pool import _build_contextualizer_factory

    class ProbeLLM:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    llm_registry.register("live-probe-llm")(ProbeLLM)
    try:
        (tmp_path / "ctx.txt").write_text("Context prompt", encoding="utf-8")
        registry: dict = {}
        cfg = SimpleNamespace(
            models=SimpleNamespace(llm=registry),
            llm=SimpleNamespace(base_url="", model="", api_key=""),
            chunker=SimpleNamespace(contextualization_timeout=12, max_concurrent_contextualization=3),
            semaphore=SimpleNamespace(llm_semaphore=4),
            paths=SimpleNamespace(prompts_dir=str(tmp_path)),
            prompts=SimpleNamespace(chunk_contextualizer="ctx.txt"),
        )

        factory = _build_contextualizer_factory(cfg)
        with pytest.raises(KeyError):
            factory("late")

        # Hydration mutates the same dict in place (dict.clear()+update()).
        registry["late"] = ModelEndpointConfig(
            endpoint="http://late.example/v1",
            model_name="late-model",
            extra={"implementation": "live-probe-llm"},
        )

        contextualizer = factory("late")
        assert contextualizer._llm.kwargs["endpoint"] == "http://late.example/v1"
        assert contextualizer._llm.kwargs["model_name"] == "late-model"
    finally:
        llm_registry._registry.pop("live-probe-llm", None)


def test_embedder_factory_reads_live_registry() -> None:
    from core.embeddings import embedder_registry
    from services.workers.indexer_pool import _build_embedder_factory

    class ProbeEmbedder:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    embedder_registry.register("live-probe-embedder")(ProbeEmbedder)
    try:
        registry: dict = {}
        cfg = SimpleNamespace(
            models=SimpleNamespace(embedder=registry),
            embedder=SimpleNamespace(base_url="", model_name="", api_key=""),
        )

        factory = _build_embedder_factory(cfg)
        assert factory is not None
        with pytest.raises(KeyError):
            factory("late")

        registry["late"] = ModelEndpointConfig(
            endpoint="http://embed.example/v1",
            model_name="embed-model",
            timeout=13,
            batch_size=7,
            extra={"implementation": "live-probe-embedder", "api_key": "embed-key", "max_model_len": 2047},
        )

        embedder = factory("late")
        assert embedder.kwargs["endpoint"] == "http://embed.example/v1"
        assert embedder.kwargs["model_name"] == "embed-model"
        assert embedder.kwargs["batch_size"] == 7
        assert embedder.kwargs["timeout"] == 13
        assert embedder.kwargs["api_key"] == "embed-key"
        assert embedder.kwargs["max_model_len"] == 2047
    finally:
        embedder_registry._registry.pop("live-probe-embedder", None)


def test_embedder_factory_backfills_max_model_len_from_settings() -> None:
    """A named endpoint whose `extra` omits max_model_len inherits it from the
    static embedder settings (an explicit per-endpoint value still wins)."""
    from core.embeddings import embedder_registry
    from services.workers.indexer_pool import _build_embedder_factory

    class ProbeEmbedder:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    embedder_registry.register("backfill-probe-embedder")(ProbeEmbedder)
    try:
        registry: dict = {
            "no-extra": ModelEndpointConfig(
                endpoint="http://embed.example/v1",
                model_name="embed-model",
                extra={"implementation": "backfill-probe-embedder", "api_key": "k"},
            ),
            "explicit": ModelEndpointConfig(
                endpoint="http://embed.example/v1",
                model_name="embed-model",
                extra={"implementation": "backfill-probe-embedder", "max_model_len": 4096},
            ),
            "saved-null": ModelEndpointConfig(
                endpoint="http://embed.example/v1",
                model_name="embed-model",
                extra={"implementation": "backfill-probe-embedder", "max_model_len": None},
            ),
        }
        cfg = SimpleNamespace(
            models=SimpleNamespace(embedder=registry),
            embedder=SimpleNamespace(max_model_len=2047, embed_concurrency=4),
        )

        factory = _build_embedder_factory(cfg)
        backfilled = factory("no-extra")
        assert backfilled.kwargs["max_model_len"] == 2047
        assert backfilled.kwargs["embed_concurrency"] == 4
        assert factory("explicit").kwargs["max_model_len"] == 4096  # per-endpoint extra wins
        assert factory("saved-null").kwargs["max_model_len"] is None
    finally:
        embedder_registry._registry.pop("backfill-probe-embedder", None)


def test_embedder_factory_rebuilds_on_api_key_rotation() -> None:
    from core.embeddings import embedder_registry
    from services.workers.indexer_pool import _build_embedder_factory

    class ProbeEmbedder:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    embedder_registry.register("key-probe-embedder")(ProbeEmbedder)
    try:
        registry = {
            "ep": ModelEndpointConfig(
                endpoint="http://embed.example/v1",
                model_name="embed-model",
                extra={"implementation": "key-probe-embedder", "api_key": "k1"},
            )
        }
        cfg = SimpleNamespace(
            models=SimpleNamespace(embedder=registry),
            embedder=SimpleNamespace(base_url="", model_name="", api_key=""),
        )

        factory = _build_embedder_factory(cfg)
        first = factory("ep")

        registry["ep"] = ModelEndpointConfig(
            endpoint="http://embed.example/v1",
            model_name="embed-model",
            extra={"implementation": "key-probe-embedder", "api_key": "k2"},
        )
        second = factory("ep")

        assert second is not first
        assert second.kwargs["api_key"] == "k2"
    finally:
        embedder_registry._registry.pop("key-probe-embedder", None)


def test_embedder_factory_stamps_each_client_with_the_config_it_was_built_from() -> None:
    """What the catalog write compares the partition's embedder with (#958). It
    rides on the client, so a registry reload mid-file cannot change it."""
    from core.config.model_endpoints import embedder_fingerprint
    from core.embeddings import embedder_registry
    from services.workers.indexer_pool import _build_embedder_factory

    class ProbeEmbedder:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    embedder_registry.register("stamp-probe-embedder")(ProbeEmbedder)
    try:
        extra = {"implementation": "stamp-probe-embedder", "max_model_len": 512}
        registry = {"ep": ModelEndpointConfig(endpoint="http://embed.example/v1", model_name="m1", extra=extra)}
        cfg = SimpleNamespace(
            models=SimpleNamespace(embedder=registry),
            embedder=SimpleNamespace(base_url="", model_name="", api_key=""),
        )
        factory = _build_embedder_factory(cfg)
        first = factory("ep")

        registry["ep"] = ModelEndpointConfig(endpoint="http://embed.example/v1", model_name="m2", extra=extra)
        second = factory("ep")

        assert first.vector_fingerprint == embedder_fingerprint("http://embed.example/v1", "m1", extra)
        assert second.vector_fingerprint == embedder_fingerprint("http://embed.example/v1", "m2", extra)
    finally:
        embedder_registry._registry.pop("stamp-probe-embedder", None)


def _edit_aware_pool(*, loaded: str, stored: str | None, default: bool = False):
    """A bare actor whose registry loaded model *loaded* while the DB now says *stored*."""
    from core.config.model_endpoints import ModelEndpointRow
    from services.workers.indexer_pool import IndexerWorkerActor

    actor_class = IndexerWorkerActor.__ray_metadata__.modified_class
    pool = actor_class.__new__(actor_class)
    name = "default" if default else "jina"

    def _config(model: str) -> ModelEndpointConfig:
        return ModelEndpointConfig(name="jina", endpoint="http://jina:8000/v1", model_name=model)

    registry = {name: _config(loaded)}
    row = (
        None
        if stored is None
        else ModelEndpointRow(
            name="jina",
            model_type="embedder",
            endpoint="http://jina:8000/v1",
            model_name=stored,
            is_default=True,
            created_at="2026-01-01T00:00:00Z",
            updated_at="2026-01-01T00:00:00Z",
        )
    )

    class Repo:
        async def get(self, name, model_type):
            return row

        async def list_all(self, model_type=None):
            return [row] if row is not None else []

    class Service:
        calls = 0

        async def load_all(self) -> None:
            Service.calls += 1
            await asyncio.sleep(0)
            if row is not None:
                registry[name] = _config(row.model_name)

    pool._cfg = SimpleNamespace(models=SimpleNamespace(embedder=registry), embedder=None)
    pool._catalog_store = SimpleNamespace(model_endpoint_repo=Repo())
    pool._model_endpoint_service = Service()
    pool._registry_lock = asyncio.Lock()
    pool._registry_loaded_at = 0.0
    pool._logger = SimpleNamespace(warning=lambda *a, **k: None)
    return pool, Service


@pytest.mark.asyncio
@pytest.mark.parametrize("default", [False, True], ids=["named", "alias"])
async def test_a_file_reloads_the_registry_when_its_embedder_was_edited(default: bool) -> None:
    """Without this, files started in the TTL window after an edit would embed
    with the old config and all be refused when they are recorded."""
    pool, service = _edit_aware_pool(loaded="jina-v3", stored="jina-v4", default=default)

    await asyncio.gather(*(pool._reload_if_embedder_edited(None if default else "jina") for _ in range(5)))

    assert service.calls == 1
    assert pool._cfg.models.embedder["default" if default else "jina"].model_name == "jina-v4"


@pytest.mark.asyncio
@pytest.mark.parametrize(("loaded", "stored"), [("jina-v3", "jina-v3"), ("jina-v3", None)], ids=["same", "unknown"])
async def test_a_file_keeps_the_registry_when_its_embedder_is_unchanged(loaded: str, stored: str | None) -> None:
    pool, service = _edit_aware_pool(loaded=loaded, stored=stored)

    await pool._reload_if_embedder_edited("jina")

    assert service.calls == 0


@pytest.mark.asyncio
async def test_a_failed_edit_check_never_fails_the_file() -> None:
    pool, service = _edit_aware_pool(loaded="jina-v3", stored="jina-v4")

    async def broken(*_a, **_k):
        raise OSError("db down")

    pool._catalog_store.model_endpoint_repo.get = broken

    await pool._reload_if_embedder_edited("jina")

    assert service.calls == 0


def test_vlm_factory_reads_live_registry() -> None:
    from core.vlm import vlm_registry
    from services.workers.indexer_pool import _build_vlm_factory

    class ProbeVLM:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    vlm_registry.register("live-probe-vlm")(ProbeVLM)
    try:
        registry: dict = {}
        cfg = SimpleNamespace(
            models=SimpleNamespace(vlm=registry),
            vlm=SimpleNamespace(base_url="", model="", api_key="", timeout=60, enable_thinking=None),
        )

        factory = _build_vlm_factory(cfg)
        with pytest.raises(KeyError):
            factory("late")

        registry["late"] = ModelEndpointConfig(
            endpoint="http://vlm.example/v1",
            model_name="vlm-model",
            timeout=17,
            extra={"implementation": "live-probe-vlm", "api_key": "vlm-key", "enable_thinking": False},
        )

        vlm = factory("late")
        assert vlm.kwargs["endpoint"] == "http://vlm.example/v1"
        assert vlm.kwargs["model_name"] == "vlm-model"
        assert vlm.kwargs["timeout"] == 17
        assert vlm.kwargs["api_key"] == "vlm-key"
        assert vlm.kwargs["enable_thinking"] is False
    finally:
        vlm_registry._registry.pop("live-probe-vlm", None)


def test_vlm_factory_rebuilds_on_endpoint_edit() -> None:
    from core.vlm import vlm_registry
    from services.workers.indexer_pool import _build_vlm_factory

    class ProbeVLM:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    vlm_registry.register("edit-probe-vlm")(ProbeVLM)
    try:
        registry = {
            "ep": ModelEndpointConfig(
                endpoint="http://vlm-v1.example/v1",
                model_name="vlm-v1",
                extra={"implementation": "edit-probe-vlm"},
            )
        }
        cfg = SimpleNamespace(
            models=SimpleNamespace(vlm=registry),
            vlm=SimpleNamespace(base_url="", model="", api_key="", timeout=60, enable_thinking=None),
        )

        factory = _build_vlm_factory(cfg)
        first = factory("ep")

        registry["ep"] = ModelEndpointConfig(
            endpoint="http://vlm-v2.example/v1",
            model_name="vlm-v2",
            extra={"implementation": "edit-probe-vlm"},
        )
        second = factory("ep")

        assert second is not first
        assert second.kwargs["endpoint"] == "http://vlm-v2.example/v1"
        assert second.kwargs["model_name"] == "vlm-v2"
    finally:
        vlm_registry._registry.pop("edit-probe-vlm", None)


def test_required_llm_names_mirrors_pipeline_selection() -> None:
    from services.workers.indexer_pool import _required_llm_names

    assert _required_llm_names(None) == []
    # Both topic tagging and contextualization default off.
    assert _required_llm_names({}) == []
    assert _required_llm_names({"enable_topic_tagging": False}) == []
    assert _required_llm_names({"enable_topic_tagging": True}) == ["default"]
    assert _required_llm_names(
        {
            "enable_contextualization": True,
            "contextualization_llm": "ctx",
            "enable_topic_tagging": True,
            "topic_tagging_llm": "tags",
        }
    ) == ["ctx", "tags"]


def test_required_model_endpoint_names_include_embedder_vlm_and_stt() -> None:
    from services.workers.indexer_pool import _required_model_endpoint_names

    required = _required_model_endpoint_names(
        {
            "enable_image_captioning": True,
            "vlm": "vlm-fast",
            "stt": "moss-transcribe-diarize",
            "enable_contextualization": True,
            "contextualization_llm": "ctx",
            "enable_topic_tagging": True,
            "topic_tagging_llm": "tags",
        },
        embedder_name="embed-fast",
    )

    assert required == {
        "embedder": ["embed-fast"],
        "llm": ["ctx", "tags"],
        "vlm": ["vlm-fast"],
        "stt": ["default", "moss-transcribe-diarize"],
    }


def test_required_model_endpoint_names_treat_blank_stt_selection_as_default() -> None:
    from services.workers.indexer_pool import _required_model_endpoint_names

    required = _required_model_endpoint_names({"stt": "   "}, embedder_name=None)

    # A blank selection already resolves through the global endpoint. It must
    # not masquerade as a named resource and trigger a registry miss reload.
    assert required["stt"] == ["default"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "original_filename", "audio_loader", "expected_stt_names"),
    [
        ("document.pdf", None, "OpenAIAudioLoader", ["default"]),
        ("recording.wav", None, "LocalWhisperLoader", ["default"]),
        ("opaque-upload", "recording.wav", "OpenAIAudioLoader", ["default", "retired-moss"]),
    ],
)
async def test_actor_hydrates_selected_stt_only_for_external_audio(
    path: str,
    original_filename: str | None,
    audio_loader: str,
    expected_stt_names: list[str],
) -> None:
    actor = _bare_worker_actor(save_uploaded_files=True, worker=_RecordingWorker())
    actor._cfg = SimpleNamespace(
        loader=SimpleNamespace(
            file_loaders=SimpleNamespace(wav=audio_loader, mp3=audio_loader),
        ),
    )
    required_registry_names = None

    async def record_registry_names(required):
        nonlocal required_registry_names
        required_registry_names = required

    actor._ensure_registry_fresh = record_registry_names

    await actor.process_file(
        task_id="t",
        path=path,
        metadata={"file_id": "f", "original_filename": original_filename},
        partition="p",
        indexation_config={"stt": "retired-moss"},
    )

    assert required_registry_names["stt"] == expected_stt_names


def test_registry_reload_decision_guards() -> None:
    from services.workers.indexer_pool import _registry_reload_decision

    # First use always loads.
    assert _registry_reload_decision(loaded_at=None, last_miss_at=None, now=100.0, ttl=60.0, missing=False) == "initial"
    # Hit path: fresh and nothing missing → no reload, no I/O.
    assert _registry_reload_decision(loaded_at=100.0, last_miss_at=None, now=110.0, ttl=60.0, missing=False) is None
    # TTL expiry refreshes (catches edits to existing endpoints).
    assert _registry_reload_decision(loaded_at=100.0, last_miss_at=None, now=161.0, ttl=60.0, missing=False) == "ttl"
    # A missing name within the window triggers one reload...
    assert _registry_reload_decision(loaded_at=100.0, last_miss_at=None, now=110.0, ttl=60.0, missing=True) == "miss"
    # ...but is rate-limited: a still-missing name can't reload again until the
    # next window, so a deleted/typo'd name can't storm the DB.
    assert _registry_reload_decision(loaded_at=100.0, last_miss_at=105.0, now=120.0, ttl=60.0, missing=True) is None
    # A missing name takes priority over a stale registry: it must block ("miss"),
    # not fall through to a background "ttl" refresh that would skip the stage.
    assert _registry_reload_decision(loaded_at=100.0, last_miss_at=None, now=200.0, ttl=60.0, missing=True) == "miss"
    # Rate-limited miss while ALSO stale → still refresh the stale registry in the
    # background ("ttl") rather than nothing.
    assert _registry_reload_decision(loaded_at=100.0, last_miss_at=150.0, now=200.0, ttl=60.0, missing=True) == "ttl"


def test_registry_reload_decision_rate_limits_only_same_missing_signature() -> None:
    from services.workers.indexer_pool import _registry_reload_decision

    previous_missing = (("embedder", ("missing-a",)),)
    same_missing = (("embedder", ("missing-a",)),)
    different_missing = (("embedder", ("missing-b",)),)

    assert (
        _registry_reload_decision(
            loaded_at=100.0,
            last_miss_at=105.0,
            last_miss_key=previous_missing,
            missing_key=same_missing,
            now=120.0,
            ttl=60.0,
            missing=True,
        )
        is None
    )
    assert (
        _registry_reload_decision(
            loaded_at=100.0,
            last_miss_at=105.0,
            last_miss_key=previous_missing,
            missing_key=different_missing,
            now=120.0,
            ttl=60.0,
            missing=True,
        )
        == "miss"
    )


def test_reload_decision_treats_default_global_fallback_as_resolvable() -> None:
    # "default" resolves via the global cfg.llm fallback even when the registry
    # has no is_default row → it must NOT be treated as missing, otherwise we'd
    # block-reload every window forever without converging.
    import time as _time

    from services.workers.indexer_pool import IndexerWorkerActor

    actor_class = IndexerWorkerActor.__ray_metadata__.modified_class

    def _pool(has_fallback: bool):
        pool = actor_class.__new__(actor_class)
        pool._cfg = SimpleNamespace(models=SimpleNamespace(llm={}))  # registry lacks "default"
        pool._has_default_fallback = has_fallback
        pool._registry_loaded_at = _time.monotonic()  # fresh, not stale
        pool._last_miss_reload_at = None
        return pool

    # Fallback present → "default" resolvable → hit path, no reload.
    assert _pool(True)._reload_decision(["default"]) is None
    # No fallback and not in registry → genuinely missing → reload.
    assert _pool(False)._reload_decision(["default"]) == "miss"
    # A *named* endpoint (not "default") is never covered by the fallback.
    assert _pool(True)._reload_decision(["acme-llm"]) == "miss"


@pytest.mark.asyncio
async def test_ensure_registry_fresh_is_single_flight() -> None:
    from services.workers.indexer_pool import IndexerWorkerActor

    actor_class = IndexerWorkerActor.__ray_metadata__.modified_class
    pool = actor_class.__new__(actor_class)

    class Service:
        def __init__(self) -> None:
            self.calls = 0

        async def load_all(self) -> None:
            self.calls += 1
            await asyncio.sleep(0)

    pool._cfg = SimpleNamespace(models=SimpleNamespace(llm={}))
    pool._model_endpoint_service = Service()
    pool._registry_loaded_at = None
    pool._last_miss_reload_at = None
    pool._registry_lock = asyncio.Lock()
    pool._registry_reload_task = None

    await asyncio.gather(*(pool._ensure_registry_fresh([]) for _ in range(20)))

    assert pool._model_endpoint_service.calls == 1
    assert pool._registry_loaded_at is not None


@pytest.mark.asyncio
async def test_ttl_refresh_runs_in_background_without_blocking() -> None:
    # A periodic TTL refresh must not sit on a file's critical path: the current
    # registry is still valid, so _ensure_registry_fresh returns immediately and
    # the reload runs in the background.
    import time as _time

    from services.workers.indexer_pool import _MODEL_REGISTRY_TTL_SECONDS, IndexerWorkerActor

    actor_class = IndexerWorkerActor.__ray_metadata__.modified_class
    pool = actor_class.__new__(actor_class)

    started = asyncio.Event()
    release = asyncio.Event()

    class SlowService:
        def __init__(self) -> None:
            self.calls = 0

        async def load_all(self) -> None:
            self.calls += 1
            started.set()
            await release.wait()

    pool._cfg = SimpleNamespace(models=SimpleNamespace(llm={"default": object()}))
    pool._model_endpoint_service = SlowService()
    pool._registry_loaded_at = _time.monotonic() - _MODEL_REGISTRY_TTL_SECONDS - 1  # stale → "ttl"
    pool._last_miss_reload_at = None
    pool._registry_lock = asyncio.Lock()
    pool._registry_reload_task = None

    # Returns promptly even though load_all is still blocked.
    await asyncio.wait_for(pool._ensure_registry_fresh(["default"]), timeout=0.5)
    await asyncio.wait_for(started.wait(), timeout=0.5)
    assert pool._registry_reload_task is not None and not pool._registry_reload_task.done()

    release.set()
    await pool._registry_reload_task
    assert pool._model_endpoint_service.calls == 1


def test_contextualizer_factory_rebuilds_on_endpoint_edit(tmp_path) -> None:
    # An edited endpoint (changed identity) must yield a fresh client; the cache
    # holds one entry per name (replaced, not accumulated), so it can't leak a
    # stale client per edit over the long-lived actor.
    from core.config.model_endpoints import ModelEndpointConfig
    from core.llm import llm_registry
    from services.workers.indexer_pool import _build_contextualizer_factory

    class ProbeLLM:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    llm_registry.register("edit-probe-llm")(ProbeLLM)
    try:
        (tmp_path / "ctx.txt").write_text("Context prompt", encoding="utf-8")
        registry = {
            "ep": ModelEndpointConfig(
                endpoint="http://v1.example/v1", model_name="m1", extra={"implementation": "edit-probe-llm"}
            )
        }
        cfg = SimpleNamespace(
            models=SimpleNamespace(llm=registry),
            llm=SimpleNamespace(base_url="", model="", api_key=""),
            chunker=SimpleNamespace(contextualization_timeout=12, max_concurrent_contextualization=3),
            semaphore=SimpleNamespace(llm_semaphore=4),
            paths=SimpleNamespace(prompts_dir=str(tmp_path)),
            prompts=SimpleNamespace(chunk_contextualizer="ctx.txt"),
        )

        factory = _build_contextualizer_factory(cfg)
        first = factory("ep")
        assert factory("ep") is first  # unchanged identity → cached

        # Edit the endpoint in place (mimicking a registry reload after a change).
        registry["ep"] = ModelEndpointConfig(
            endpoint="http://v2.example/v1", model_name="m2", extra={"implementation": "edit-probe-llm"}
        )
        second = factory("ep")
        assert second is not first
        assert second._llm.kwargs["endpoint"] == "http://v2.example/v1"
    finally:
        llm_registry._registry.pop("edit-probe-llm", None)


def test_endpoint_identity_covers_full_config() -> None:
    # The cache identity must change for ANY config edit — including an
    # extra-only change like an api-key rotation (same URL + model) — so the
    # client is rebuilt after a reload, matching the API's invalidate-on-change.
    from core.config.model_endpoints import ModelEndpointConfig
    from services.workers.indexer_pool import _endpoint_identity

    base = ModelEndpointConfig(endpoint="http://e/v1", model_name="m", extra={"api_key": "k1"})
    same = ModelEndpointConfig(endpoint="http://e/v1", model_name="m", extra={"api_key": "k1"})
    rotated_key = ModelEndpointConfig(endpoint="http://e/v1", model_name="m", extra={"api_key": "k2"})

    assert _endpoint_identity(base) == _endpoint_identity(same)
    assert _endpoint_identity(base) != _endpoint_identity(rotated_key)


def test_contextualizer_factory_rebuilds_on_api_key_rotation(tmp_path) -> None:
    # Same endpoint + model, only the api_key changes → the cached client must
    # still be rebuilt (the old key would otherwise persist until restart).
    from core.config.model_endpoints import ModelEndpointConfig
    from core.llm import llm_registry
    from services.workers.indexer_pool import _build_contextualizer_factory

    class ProbeLLM:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    llm_registry.register("key-probe-llm")(ProbeLLM)
    try:
        (tmp_path / "ctx.txt").write_text("Context prompt", encoding="utf-8")
        registry = {
            "ep": ModelEndpointConfig(
                endpoint="http://e/v1", model_name="m", extra={"implementation": "key-probe-llm", "api_key": "k1"}
            )
        }
        cfg = SimpleNamespace(
            models=SimpleNamespace(llm=registry),
            llm=SimpleNamespace(base_url="", model="", api_key=""),
            chunker=SimpleNamespace(contextualization_timeout=12, max_concurrent_contextualization=3),
            semaphore=SimpleNamespace(llm_semaphore=4),
            paths=SimpleNamespace(prompts_dir=str(tmp_path)),
            prompts=SimpleNamespace(chunk_contextualizer="ctx.txt"),
        )

        factory = _build_contextualizer_factory(cfg)
        first = factory("ep")

        registry["ep"] = ModelEndpointConfig(
            endpoint="http://e/v1", model_name="m", extra={"implementation": "key-probe-llm", "api_key": "k2"}
        )
        second = factory("ep")
        assert second is not first
        assert second._llm.kwargs["api_key"] == "k2"
    finally:
        llm_registry._registry.pop("key-probe-llm", None)


def test_global_llm_endpoint_config_carries_sampling_params() -> None:
    """The fallback LLM endpoint config must carry temperature/max_retries/
    logprobs so it behaves the same as a named endpoint (#720) — and
    ``logprobs`` must default to False (LLMParamsConfig's real default), not
    True.
    """
    from services.workers.indexer_pool import _global_llm_endpoint_config

    cfg = SimpleNamespace(
        llm=SimpleNamespace(
            base_url="http://llm.example/v1",
            model="mistral",
            api_key="llm-key",
            temperature=0.42,
            max_retries=9,
            logprobs=True,
            timeout=60,
        )
    )

    endpoint_cfg = _global_llm_endpoint_config(cfg)

    assert endpoint_cfg.extra["temperature"] == 0.42
    assert endpoint_cfg.extra["max_retries"] == 9
    assert endpoint_cfg.extra["logprobs"] is True


def test_global_llm_endpoint_config_logprobs_defaults_false() -> None:
    from services.workers.indexer_pool import _global_llm_endpoint_config

    cfg = SimpleNamespace(llm=SimpleNamespace(base_url="http://llm.example/v1", model="mistral"))

    endpoint_cfg = _global_llm_endpoint_config(cfg)

    assert endpoint_cfg.extra["logprobs"] is False


def test_global_vlm_endpoint_config_carries_sampling_params() -> None:
    """Mirrors the LLM fallback: the VLM fallback must also carry sampling
    params instead of dropping temperature/max_retries/logprobs entirely.
    """
    from services.workers.indexer_pool import _global_vlm_endpoint_config

    cfg = SimpleNamespace(
        vlm=SimpleNamespace(
            base_url="http://vlm.example/v1",
            model="pixtral",
            api_key="vlm-key",
            temperature=0.55,
            max_retries=4,
            logprobs=True,
            timeout=60,
        )
    )

    endpoint_cfg = _global_vlm_endpoint_config(cfg)

    assert endpoint_cfg.extra["temperature"] == 0.55
    assert endpoint_cfg.extra["max_retries"] == 4
    assert endpoint_cfg.extra["logprobs"] is True


def test_build_contextualizer_factory_uses_global_llm_fallback(tmp_path) -> None:
    from services.workers.indexer_pool import _build_contextualizer_factory

    (tmp_path / "chunk_contextualizer_tmpl.txt").write_text("Context prompt", encoding="utf-8")
    cfg = SimpleNamespace(
        models=SimpleNamespace(llm={}),
        llm=SimpleNamespace(
            base_url="http://llm.example/v1",
            model="mistral",
            api_key="llm-key",
            enable_thinking=False,
        ),
        chunker=SimpleNamespace(contextualization_timeout=12, max_concurrent_contextualization=3),
        semaphore=SimpleNamespace(llm_semaphore=7),
        paths=SimpleNamespace(prompts_dir=str(tmp_path)),
        prompts=SimpleNamespace(chunk_contextualizer="chunk_contextualizer_tmpl.txt"),
    )

    factory = _build_contextualizer_factory(cfg)

    contextualizer = factory("default")
    assert contextualizer is factory("default")
    assert contextualizer._system_prompt == "Context prompt"
    assert contextualizer._timeout == 12
    assert contextualizer._batch_size == 3
    assert contextualizer._llm._endpoint == "http://llm.example/v1"
    assert contextualizer._llm._model == "mistral"
    assert contextualizer._llm._api_key == "llm-key"
    assert contextualizer._llm._enable_thinking is False
    # _batch_size drives the per-document loop; _llm.chat is gated by the
    # injected cluster-wide "llmSemaphore".
    assert contextualizer._permit()._name == "llmSemaphore"
    assert contextualizer._permit()._max_concurrent_ops == 7


def test_build_contextualizer_factory_uses_named_llm_endpoint(tmp_path) -> None:
    from core.config.model_endpoints import ModelEndpointConfig
    from core.llm import llm_registry
    from services.workers.indexer_pool import _build_contextualizer_factory

    class FakeLLM:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        async def chat(self, messages, **kwargs):
            return {"choices": [{"message": {"content": "document context"}}]}

    llm_registry.register("test-contextualizer-llm")(FakeLLM)
    try:
        (tmp_path / "chunk_contextualizer_tmpl.txt").write_text("Context prompt", encoding="utf-8")
        cfg = SimpleNamespace(
            models=SimpleNamespace(
                llm={
                    "ctx": ModelEndpointConfig(
                        endpoint="http://ctx.example/v1",
                        model_name="ctx-model",
                        timeout=45,
                        extra={"implementation": "test-contextualizer-llm", "api_key": "ctx-key", "temperature": 0.2},
                    )
                }
            ),
            llm=SimpleNamespace(base_url="http://fallback.example/v1", model="fallback", api_key="fallback-key"),
            chunker=SimpleNamespace(contextualization_timeout=12, max_concurrent_contextualization=3),
            semaphore=SimpleNamespace(llm_semaphore=7),
            paths=SimpleNamespace(prompts_dir=str(tmp_path)),
            prompts=SimpleNamespace(chunk_contextualizer="chunk_contextualizer_tmpl.txt"),
        )

        factory = _build_contextualizer_factory(cfg)

        contextualizer = factory("ctx")
        assert contextualizer is factory("ctx")
        assert contextualizer._llm.kwargs == {
            "endpoint": "http://ctx.example/v1",
            "model_name": "ctx-model",
            "timeout": 45.0,
            "api_key": "ctx-key",
            "temperature": 0.2,
        }
        assert contextualizer._permit()._name == "llmSemaphore"
        assert contextualizer._permit()._max_concurrent_ops == 7
    finally:
        # FakeLLM lives only for this test — drop it so the shared llm_registry
        # doesn't leak into other tests in the same process.
        llm_registry._registry.pop("test-contextualizer-llm", None)


class _FakeWorker:
    """Stand-in for an ``IndexerWorkerActor`` handle.

    ``process_file.remote(**kwargs)`` returns an ``asyncio.Future`` that
    plays the role of a Ray ``ObjectRef`` (``asyncio.gather`` accepts both),
    so tests can drive task completion deterministically.
    """

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.futures: list[asyncio.Future] = []
        self.process_file = SimpleNamespace(remote=self._remote)

    def _remote(self, **kwargs):
        fut = asyncio.get_running_loop().create_future()
        self.calls.append(kwargs)
        self.futures.append(fut)
        return fut


def _bare_pool(workers: list) -> object:
    """An ``IndexerPool`` actor instance with ``__init__`` bypassed.

    The dispatch/release logic under test lives on the actor class; we set the
    fields it touches directly so tests can inject fake workers instead of
    spawning real Ray actors.
    """
    from services.workers.indexer_pool import IndexerPool

    actor_class = IndexerPool.__ray_metadata__.modified_class
    pool = actor_class.__new__(actor_class)
    pool._workers = list(workers)
    pool._worker_names = [f"test-worker-{index}" for index in range(len(workers))]
    pool._inflight = [0] * len(workers)
    pool._accepting_tasks = True
    pool._release_tasks = set()
    pool._claim_store = None
    pool._claim_store_lock = asyncio.Lock()
    pool._held_fences = {}
    pool._fence_renewal = None
    pool._namespace = "openrag"
    pool._task_state_manager = SimpleNamespace(
        set_object_ref=SimpleNamespace(remote=AsyncMock(return_value=True)),
        finish_rejected_submission=SimpleNamespace(remote=AsyncMock(return_value=True)),
    )
    return pool


async def _settle_pool_release_tasks(pool: object, *futures: asyncio.Future[object]) -> None:
    for fut in futures:
        if not fut.done():
            fut.set_result(None)
    release_tasks = list(getattr(pool, "_release_tasks"))
    if release_tasks:
        await asyncio.gather(*release_tasks)


@pytest.mark.asyncio
async def test_claim_repo_preserves_configured_catalog_database(monkeypatch: pytest.MonkeyPatch) -> None:
    import core.config
    import services.storage.postgres_store as postgres_store

    pool = _bare_pool([_FakeWorker()])
    rdb = SimpleNamespace(database="custom_catalog")
    cfg = SimpleNamespace(rdb=rdb, vectordb=SimpleNamespace(collection_name="ignored_collection"))
    repo = object()
    calls = []

    class Store:
        def __init__(self, config, *, run_migrations):
            self.document_repo = repo
            calls.append((config, run_migrations))

        async def initialize(self) -> None:
            calls.append("initialized")

    monkeypatch.setattr(core.config, "load_config", lambda: cfg)
    monkeypatch.setattr(postgres_store, "PostgresStore", Store)

    assert await pool._claim_document_repo() is repo
    assert calls == [(rdb, False), "initialized"]


def test_pool_requires_positive_pool_size() -> None:
    from services.workers.indexer_pool import IndexerPool

    actor_class = IndexerPool.__ray_metadata__.modified_class
    with pytest.raises(ValueError):
        actor_class(pool_size=0, max_tasks_per_worker=4)


@pytest.mark.asyncio
async def test_pool_dispatches_to_least_loaded_and_passes_ref_through() -> None:
    workers = [_FakeWorker(), _FakeWorker()]
    pool = _bare_pool(workers)

    ref0 = await pool.submit(task_id="a")  # tie -> worker 0
    await pool.submit(task_id="b")  # worker 0 busy -> worker 1
    await pool.submit(task_id="c")  # tie (1 each) -> worker 0

    assert len(workers[0].calls) == 2
    assert len(workers[1].calls) == 1
    # The ObjectRef is passed through wrapped in a one-element list (the
    # dispatcher unwraps it; the wrapper stops Ray auto-dereferencing the ref).
    assert ref0 == [workers[0].futures[0]]
    assert pool._task_state_manager.set_object_ref.remote.await_count == 3
    await _settle_pool_release_tasks(
        pool,
        workers[0].futures[0],
        workers[1].futures[0],
        workers[0].futures[1],
    )


@pytest.mark.asyncio
async def test_pool_drain_rejects_new_work_and_reports_accepted_work(monkeypatch: pytest.MonkeyPatch) -> None:
    import services.workers.indexer_pool as module

    worker = _FakeWorker()
    pool = _bare_pool([worker])
    repo = SimpleNamespace(release_content_sha256_claim=AsyncMock())
    pool._claim_store = SimpleNamespace(document_repo=repo)

    await pool.submit(task_id="accepted-before-drain")

    assert await pool.begin_drain() == {
        "protocol_version": "v27",
        "accepting_tasks": False,
        "inflight_jobs": 1,
        "worker_names": ["test-worker-0"],
    }
    recovered_task_state_manager = SimpleNamespace(
        finish_rejected_submission=SimpleNamespace(remote=AsyncMock(return_value=True))
    )
    pool._task_state_manager = None
    get_actor = MagicMock(return_value=recovered_task_state_manager)
    monkeypatch.setattr(module.ray, "get_actor", get_actor)
    with pytest.raises(RuntimeError, match="draining"):
        await pool.submit(
            task_id="rejected-after-drain",
            partition="tenant-a",
            metadata={
                "file_id": "file-1",
                "content_sha256": "abc123",
                CONTENT_CLAIM_TOKEN_METADATA_KEY: "attempt-1",
            },
        )
    assert len(worker.calls) == 1
    get_actor.assert_called_once_with("TaskStateManager", namespace="openrag")
    recovered_task_state_manager.finish_rejected_submission.remote.assert_awaited_once_with("rejected-after-drain")
    repo.release_content_sha256_claim.assert_awaited_once_with(
        file_id="file-1",
        partition="tenant-a",
        content_sha256="abc123",
        claim_token="attempt-1",
    )

    await _settle_pool_release_tasks(pool, worker.futures[0])
    assert await pool.status() == {
        "protocol_version": "v27",
        "accepting_tasks": False,
        "inflight_jobs": 0,
        "worker_names": ["test-worker-0"],
    }


@pytest.mark.asyncio
async def test_pool_finalizes_prelaunch_rejection_with_legacy_task_state_actor() -> None:
    from services.workers.indexer_pool import _REJECTED_SUBMISSION_ERROR

    pool = _bare_pool([_FakeWorker()])
    set_failed = AsyncMock(return_value=True)
    pool._task_state_manager = SimpleNamespace(
        _ray_actor_method_names={"set_failed_if_not_cancelled"},
        set_failed_if_not_cancelled=SimpleNamespace(remote=set_failed),
    )

    await pool.begin_drain()
    with pytest.raises(RuntimeError, match="draining"):
        await pool.submit(task_id="legacy-rejected-task")

    set_failed.assert_awaited_once_with("legacy-rejected-task", _REJECTED_SUBMISSION_ERROR)


@pytest.mark.asyncio
async def test_pool_abort_drain_restores_acceptance() -> None:
    worker = _FakeWorker()
    pool = _bare_pool([worker])

    await pool.begin_drain()
    with pytest.raises(RuntimeError, match="draining"):
        await pool.submit(task_id="rejected-while-draining")

    assert await pool.abort_drain() == {
        "protocol_version": "v27",
        "accepting_tasks": True,
        "inflight_jobs": 0,
        "worker_names": ["test-worker-0"],
    }

    await pool.submit(task_id="accepted-after-abort")
    assert len(worker.calls) == 1
    await _settle_pool_release_tasks(pool, worker.futures[0])


@pytest.mark.asyncio
async def test_pool_reports_current_protocol_version() -> None:
    pool = _bare_pool([_FakeWorker()])

    assert await pool.protocol_version() == "v27"


@pytest.mark.asyncio
async def test_pool_cancels_worker_when_ref_registration_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import services.workers.indexer_pool as module

    worker = _FakeWorker()
    pool = _bare_pool([worker])
    pool._task_state_manager.set_object_ref.remote.return_value = False
    cancellation_requested = asyncio.Event()
    cancel = MagicMock(side_effect=lambda *_args, **_kwargs: cancellation_requested.set())
    monkeypatch.setattr(module.ray, "cancel", cancel)

    submission = asyncio.create_task(pool.submit(task_id="task-1"))
    await asyncio.wait_for(cancellation_requested.wait(), timeout=1)

    cancel.assert_called_once_with(worker.futures[0], recursive=True)
    assert submission.done() is False

    worker.futures[0].set_result(None)
    with pytest.raises(RuntimeError, match="cancelled before worker ref registration"):
        await submission
    pool._task_state_manager.finish_rejected_submission.remote.assert_awaited_once_with("task-1")
    await _settle_pool_release_tasks(pool)


@pytest.mark.asyncio
async def test_pool_waits_for_worker_when_ref_registration_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import services.workers.indexer_pool as module

    worker = _FakeWorker()
    pool = _bare_pool([worker])
    pool._task_state_manager.set_object_ref.remote.side_effect = RuntimeError("task state unavailable")
    cancellation_requested = asyncio.Event()
    monkeypatch.setattr(
        module.ray,
        "cancel",
        MagicMock(side_effect=lambda *_args, **_kwargs: cancellation_requested.set()),
    )

    submission = asyncio.create_task(pool.submit(task_id="task-1"))
    await asyncio.wait_for(cancellation_requested.wait(), timeout=1)
    assert submission.done() is False

    worker.futures[0].set_result(None)
    with pytest.raises(RuntimeError, match="task state unavailable"):
        await submission
    pool._task_state_manager.finish_rejected_submission.remote.assert_awaited_once_with("task-1")
    await _settle_pool_release_tasks(pool)


@pytest.mark.asyncio
async def test_rejected_worker_settlement_survives_submit_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import services.workers.indexer_pool as module

    worker = _FakeWorker()
    pool = _bare_pool([worker])
    pool._task_state_manager.set_object_ref.remote.return_value = False
    cancellation_requested = asyncio.Event()
    monkeypatch.setattr(
        module.ray,
        "cancel",
        MagicMock(side_effect=lambda *_args, **_kwargs: cancellation_requested.set()),
    )

    submission = asyncio.create_task(pool.submit(task_id="task-1"))
    await asyncio.wait_for(cancellation_requested.wait(), timeout=1)
    submission.cancel()
    with pytest.raises(asyncio.CancelledError):
        await submission

    assert worker.futures[0].done() is False
    await _settle_pool_release_tasks(pool, worker.futures[0])
    pool._task_state_manager.finish_rejected_submission.remote.assert_awaited_once_with("task-1")
    assert pool._inflight == [0]


@pytest.mark.asyncio
async def test_pool_releases_inflight_when_task_settles() -> None:
    workers = [_FakeWorker(), _FakeWorker()]
    pool = _bare_pool(workers)

    await pool.submit(task_id="a")  # worker 0
    await pool.submit(task_id="b")  # worker 1
    assert pool._inflight == [1, 1]

    # One success, one failure — both must decrement the in-flight count.
    workers[0].futures[0].set_result({"ok": True})
    workers[1].futures[0].set_exception(RuntimeError("boom"))

    for _ in range(20):
        await asyncio.sleep(0)
        if pool._inflight == [0, 0]:
            break
    assert pool._inflight == [0, 0]

    # Freed workers are eligible again on the next dispatch.
    await pool.submit(task_id="c")
    assert pool._inflight[0] == 1
    await _settle_pool_release_tasks(pool, workers[0].futures[1])


@pytest.mark.asyncio
async def test_pool_rolls_back_inflight_when_submission_raises() -> None:
    # If process_file.remote raises (e.g. unserializable args or a dead actor),
    # the in-flight count must be rolled back so the worker isn't seen as busy.
    class _RaisingWorker:
        def __init__(self) -> None:
            def _boom(**_kwargs):
                raise RuntimeError("remote submission failed")

            self.process_file = SimpleNamespace(remote=_boom)

    pool = _bare_pool([_RaisingWorker()])

    with pytest.raises(RuntimeError, match="remote submission failed"):
        await pool.submit(task_id="a")

    assert pool._inflight == [0]
    pool._task_state_manager.finish_rejected_submission.remote.assert_awaited_once_with("a")


@pytest.mark.asyncio
async def test_pool_renews_content_claim_while_task_is_active(monkeypatch: pytest.MonkeyPatch) -> None:
    import services.workers.indexer_pool as module

    worker = _FakeWorker()
    pool = _bare_pool([worker])
    renewed = asyncio.Event()

    async def renew(**_kwargs):
        renewed.set()
        return True

    repo = SimpleNamespace(
        renew_content_sha256_claim=AsyncMock(side_effect=renew),
        release_content_sha256_claim=AsyncMock(),
    )
    pool._claim_store = SimpleNamespace(document_repo=repo)
    pool._claim_store_lock = asyncio.Lock()
    monkeypatch.setattr(module, "_CONTENT_CLAIM_RENEW_INTERVAL_SECONDS", 0.001)

    await pool.submit(
        task_id="task-1",
        partition="tenant-a",
        metadata={
            "file_id": "file-1",
            "content_sha256": "abc123",
            CONTENT_CLAIM_TOKEN_METADATA_KEY: "attempt-1",
        },
    )
    await asyncio.wait_for(renewed.wait(), timeout=1)
    await _settle_pool_release_tasks(pool, worker.futures[0])

    repo.renew_content_sha256_claim.assert_awaited()
    assert repo.renew_content_sha256_claim.await_args.kwargs == {
        "file_id": "file-1",
        "partition": "tenant-a",
        "content_sha256": "abc123",
        "claim_token": "attempt-1",
    }
    repo.release_content_sha256_claim.assert_awaited_once_with(
        file_id="file-1",
        partition="tenant-a",
        content_sha256="abc123",
        claim_token="attempt-1",
    )


@pytest.mark.asyncio
async def test_pool_keeps_content_claim_until_cancelled_task_settles() -> None:
    worker = _FakeWorker()
    pool = _bare_pool([worker])
    repo = SimpleNamespace(
        renew_content_sha256_claim=AsyncMock(return_value=True),
        release_content_sha256_claim=AsyncMock(),
    )
    pool._claim_store = SimpleNamespace(document_repo=repo)

    await pool.submit(
        task_id="task-1",
        partition="tenant-a",
        metadata={
            "file_id": "file-1",
            "content_sha256": "abc123",
            CONTENT_CLAIM_TOKEN_METADATA_KEY: "attempt-1",
        },
    )

    worker.futures[0].cancel()
    assert repo.release_content_sha256_claim.await_count == 0
    await _settle_pool_release_tasks(pool)

    repo.release_content_sha256_claim.assert_awaited_once_with(
        file_id="file-1",
        partition="tenant-a",
        content_sha256="abc123",
        claim_token="attempt-1",
    )


def test_indexer_pool_wires_contextualizer_factory_and_worker_namespace(monkeypatch: pytest.MonkeyPatch) -> None:
    import core.config
    import core.embeddings
    import services.storage.milvus_store as milvus_store
    import services.storage.postgres_store as postgres_store
    import services.workers.indexer_pool as module
    import services.workers.parsers.parser_dispatcher as parser_dispatcher
    import services.workers.pipeline_builder as pipeline_builder

    captured = {}
    contextualizer_factory = object()
    topic_tagger_factory = object()
    vlm_factory = object()

    class RDBConfig:
        database = "custom_catalog"

        def model_copy(self, *, update):
            return SimpleNamespace(**update)

    cfg = SimpleNamespace(
        embedder=SimpleNamespace(
            base_url="http://embedder/v1",
            model_name="embed-model",
            api_key="embed-key",
            max_model_len=2048,
            timeout=30,
            batch_size=32,
            embed_concurrency=2,
        ),
        loader=SimpleNamespace(
            parse_timeout=3600, save_uploaded_files=True, save_markdown=False, file_fences="postgres"
        ),
        paths=SimpleNamespace(data_dir="/tmp/data"),
        upload_store=SimpleNamespace(type="fs"),
        ray=SimpleNamespace(indexer=SimpleNamespace(max_tasks_per_worker=50)),
        semaphore=SimpleNamespace(vlm_semaphore=7),
        vectordb=SimpleNamespace(collection_name="vdb_test"),
        rdb=RDBConfig(),
    )

    class Store:
        document_repo = object()
        topic_tag_repo = object()
        job_repo = object()
        file_fence_repo = object()

    class Worker:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    def fake_build_pipeline(**kwargs):
        captured.update(kwargs)
        return object()

    def fake_postgres_store(config, *, run_migrations):
        captured["catalog_config"] = config
        captured["catalog_run_migrations"] = run_migrations
        return Store()

    monkeypatch.setattr(core.config, "load_config", lambda: cfg)
    monkeypatch.setattr(module, "_build_chunker", lambda _cfg, _window=None: object())
    monkeypatch.setattr(module, "_build_embedder_factory", lambda _cfg: object())
    monkeypatch.setattr(module, "_build_vlm_factory", lambda _cfg: vlm_factory)
    monkeypatch.setattr(module, "_build_contextualizer_factory", lambda _cfg: contextualizer_factory)
    monkeypatch.setattr(module, "_build_topic_tagger_factory", lambda _cfg: topic_tagger_factory)
    monkeypatch.setattr(core.embeddings.embedder_registry, "create", lambda *args, **kwargs: object())
    monkeypatch.setattr(milvus_store, "MilvusVectorStore", lambda _cfg: object())
    monkeypatch.setattr(postgres_store, "PostgresStore", fake_postgres_store)
    pymupdf_pool_configs = []
    monkeypatch.setattr(parser_dispatcher, "configure_pymupdf_pool", pymupdf_pool_configs.append)
    monkeypatch.setattr(parser_dispatcher, "build_parser_dispatcher", lambda _cfg, **_kwargs: object())
    monkeypatch.setattr(parser_dispatcher, "build_caption_vlm", lambda _cfg: object())
    monkeypatch.setattr(pipeline_builder, "build_indexing_pipeline", fake_build_pipeline)
    actor_calls = []

    def fake_get_actor(*args, **kwargs):
        actor_calls.append((args, kwargs))
        return object()

    monkeypatch.setattr(module.ray, "get_actor", fake_get_actor)
    monkeypatch.setattr(module, "IndexerWorker", Worker)

    actor_class = module.IndexerWorkerActor.__ray_metadata__.modified_class
    actor = actor_class(namespace="tenant-ray")

    assert actor_calls
    assert actor_calls[0][0][0] == "TaskStateManager"
    assert actor_calls[0][1].get("namespace") == "tenant-ray"
    # One cleaner over the actor's own catalog, for the worker's replaces and
    # the failed jobs this actor settles.
    assert actor._worker.kwargs["originals_cleaner"] is actor._originals_cleaner
    assert actor._originals_cleaner._document_repo is Store.document_repo
    assert actor._originals_cleaner._store is actor._upload_store
    # The worker reads its uploads from that same store.
    assert actor._worker.kwargs["upload_store"] is actor._upload_store
    assert actor._upload_store.inner.root == Path("/tmp/data").resolve()
    assert captured["contextualizer_factory"] is contextualizer_factory
    assert captured["topic_tagger_factory"] is topic_tagger_factory
    assert captured["vlm_factory"] is vlm_factory
    assert captured["catalog_config"] is cfg.rdb
    assert captured["catalog_config"].database == "custom_catalog"
    assert captured["catalog_run_migrations"] is False
    # The per-document caption cap is the VLM gate's own budget: no point letting
    # one document queue more of its images on that gate than it will ever admit.
    # Without this the actor could stop forwarding it and every test still passed.
    assert captured["caption_concurrency"] == 7
    assert captured["caption_concurrency"] == cfg.semaphore.vlm_semaphore
    # The PyMuPDF process pool belongs to the indexer: the API replicas build the
    # same dispatcher and must keep the single thread (#997).
    assert pymupdf_pool_configs == [cfg]


def test_indexer_pool_loads_caption_prompt_without_global_vlm_default(monkeypatch: pytest.MonkeyPatch) -> None:
    # A preset can caption through a *named* VLM endpoint (resolved per-row via
    # vlm_factory) even when no global default VLM is configured. The caption
    # prompt must still be loaded in that case, or that preset silently falls
    # back to the VLM client's bare default (#692 regression for named VLMs).
    import core.config
    import core.embeddings
    import services.storage.milvus_store as milvus_store
    import services.storage.postgres_store as postgres_store
    import services.workers.indexer_pool as module
    import services.workers.parsers.parser_dispatcher as parser_dispatcher
    import services.workers.pipeline_builder as pipeline_builder

    captured = {}

    class RDBConfig:
        database = None

        def model_copy(self, *, update):
            return SimpleNamespace(**update)

    cfg = SimpleNamespace(
        embedder=SimpleNamespace(
            base_url="http://embedder/v1",
            model_name="embed-model",
            api_key="embed-key",
            max_model_len=2048,
            timeout=30,
            batch_size=32,
            embed_concurrency=2,
        ),
        loader=SimpleNamespace(parse_timeout=3600, save_uploaded_files=True, save_markdown=False, file_fences="ray"),
        paths=SimpleNamespace(data_dir="/tmp/data"),
        upload_store=SimpleNamespace(type="fs"),
        ray=SimpleNamespace(indexer=SimpleNamespace(max_tasks_per_worker=50)),
        semaphore=SimpleNamespace(vlm_semaphore=10),
        vectordb=SimpleNamespace(collection_name="vdb_test"),
        rdb=RDBConfig(),
    )

    class Store:
        document_repo = object()
        topic_tag_repo = object()
        job_repo = object()
        file_fence_repo = object()

    class Worker:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    def fake_build_pipeline(**kwargs):
        captured.update(kwargs)
        return object()

    monkeypatch.setattr(core.config, "load_config", lambda: cfg)
    monkeypatch.setattr(module, "_build_chunker", lambda _cfg, _window=None: object())
    monkeypatch.setattr(module, "_build_embedder_factory", lambda _cfg: object())
    monkeypatch.setattr(module, "_build_vlm_factory", lambda _cfg: object())
    monkeypatch.setattr(module, "_build_contextualizer_factory", lambda _cfg: object())
    monkeypatch.setattr(module, "_build_topic_tagger_factory", lambda _cfg: object())
    monkeypatch.setattr(core.embeddings.embedder_registry, "create", lambda *args, **kwargs: object())
    monkeypatch.setattr(milvus_store, "MilvusVectorStore", lambda _cfg: object())
    monkeypatch.setattr(postgres_store, "PostgresStore", lambda *args, **kwargs: Store())
    monkeypatch.setattr(parser_dispatcher, "configure_pymupdf_pool", lambda _cfg: None)
    monkeypatch.setattr(parser_dispatcher, "build_parser_dispatcher", lambda _cfg, **_kwargs: object())
    # No global default VLM endpoint configured.
    monkeypatch.setattr(parser_dispatcher, "build_caption_vlm", lambda _cfg: None)
    monkeypatch.setattr(parser_dispatcher, "load_caption_prompt", lambda _cfg: "TEMPLATE TEXT")
    monkeypatch.setattr(pipeline_builder, "build_indexing_pipeline", fake_build_pipeline)
    monkeypatch.setattr(module.ray, "get_actor", lambda *args, **kwargs: object())
    monkeypatch.setattr(module, "IndexerWorker", Worker)

    actor_class = module.IndexerWorkerActor.__ray_metadata__.modified_class
    actor_class()

    assert captured["vlm"] is None
    assert captured["caption_prompt"] == "TEMPLATE TEXT"


# ---------------------------------------------------------------------------
# Tests — IndexerWorkerActor.process_file upload cleanup (SAVE_UPLOADED_FILES)
#
# The actor owns raw-upload disposal (not the inner IndexerWorker) so cleanup
# also covers failures that never reach the worker — catalog/registry init or
# the SERIALIZING state update.
# ---------------------------------------------------------------------------


class _RecordingWorker:
    """Stand-in for the inner IndexerWorker: counts calls, optionally raises."""

    def __init__(self, *, error: Exception | None = None) -> None:
        self._error = error
        self.calls = 0
        self.last_kwargs = None
        self.released: list[dict] = []
        self.renewals: list[dict] = []
        self.renewal_stopped = False

    async def process_file(self, **kwargs) -> dict:
        self.calls += 1
        self.last_kwargs = kwargs
        if self._error is not None:
            raise self._error
        # The real worker runs the hook after its catalog write, before it
        # releases the fence and reports the outcome.
        if kwargs.get("before_success") is not None:
            await kwargs["before_success"]()
        return {"stored_count": 1, "stage": "stored"}

    async def release_file_fence(self, **kwargs) -> None:
        self.released.append(kwargs)

    async def keep_file_fence_alive(self, **kwargs) -> None:
        self.renewals.append(kwargs)
        try:
            await asyncio.Event().wait()
        finally:
            self.renewal_stopped = True


def _AsyncReturn(value):
    """A stub coroutine function returning *value* for any arguments."""

    async def _call(*_a, **_k):
        return value

    return _call


def _bare_worker_actor(
    *, save_uploaded_files: bool, worker: _RecordingWorker, originals_cleaner=None, upload_root=None
):
    """Bare IndexerWorkerActor with only the attributes process_file touches.

    ``upload_root`` is the filesystem store's root: a test file under it is an
    upload the store keeps.
    """
    from services.workers.indexer_pool import IndexerWorkerActor

    actor_class = IndexerWorkerActor.__ray_metadata__.modified_class
    actor = actor_class.__new__(actor_class)
    actor._namespace = "openrag"
    # This helper exercises file processing without a Ray runtime or the
    # optional sidecar; its startup/reconnect behavior has a dedicated test.
    actor._stage_progress_manager = SimpleNamespace()

    async def _noop(*_a, **_k):
        return None

    actor._ensure_catalog = _noop
    actor._ensure_registry_fresh = _noop
    actor._worker = worker
    actor._cfg = SimpleNamespace(
        loader=SimpleNamespace(
            file_loaders=SimpleNamespace(wav="LocalWhisperLoader", mp3="LocalWhisperLoader"),
        ),
    )
    actor._task_state_manager = SimpleNamespace(
        get_object_ref=SimpleNamespace(remote=AsyncMock(return_value={"ref": object()})),
        set_failed_if_not_cancelled=SimpleNamespace(remote=AsyncMock(return_value=True)),
    )
    actor._catalog_store = SimpleNamespace(
        workspace_repo=SimpleNamespace(add_files_to_workspace=AsyncMock(return_value=[])),
        document_repo=SimpleNamespace(
            release_content_sha256_claim=AsyncMock(),
            mark_file_independently_indexed=AsyncMock(return_value=True),
            finalize_file_workspace_ownership=AsyncMock(return_value=True),
        ),
        job_repo=SimpleNamespace(drop_ray_callback=AsyncMock(return_value=True)),
    )
    actor._save_uploaded_files = save_uploaded_files
    actor._originals_cleaner = originals_cleaner
    actor._upload_store = FsObjectStore(upload_root) if upload_root is not None else None
    actor._logger = MagicMock()
    actor._tsm = SimpleNamespace(set_failed_if_not_cancelled=SimpleNamespace(remote=lambda *a: "ref"))
    actor._active_indexation_config = ContextVar("test_active_indexation_config", default=None)
    # These build the actor with __new__, so __init__ never runs. Captioning is
    # enabled by default, so ingest now resolves its prompt even for a config
    # that omits the flag — stub the service these tests don't exercise.
    actor._prompt_service = SimpleNamespace(
        resolve_prompt=_AsyncReturn("prompt"),
    )
    return actor


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "reason"),
    [(RuntimeError("ws1 {unavailable}"), {"error_reason": "RuntimeError: ws1 {unavailable}"}), (["f"], {})],
)
async def test_actor_protects_file_when_some_workspace_attachments_fail(tmp_path, failure, reason) -> None:
    path = tmp_path / "doc.txt"
    path.write_bytes(b"x")
    actor = _bare_worker_actor(save_uploaded_files=True, worker=_RecordingWorker())
    actor._catalog_store.workspace_repo.add_files_to_workspace = AsyncMock(side_effect=[failure, []])

    result = await actor.process_file(
        task_id="t",
        path=str(path),
        metadata={"file_id": "f"},
        partition="p",
        workspace_ids=["ws1", "ws2"],
    )

    assert result == {"stored_count": 1, "stage": "stored"}
    actor._catalog_store.document_repo.mark_file_independently_indexed.assert_awaited_once_with("f", "p")
    actor._catalog_store.document_repo.finalize_file_workspace_ownership.assert_not_awaited()
    actor._logger.bind.assert_called_once_with(file_id="f", partition="p", task_id="t", workspace_id="ws1", **reason)
    warning = actor._logger.bind.return_value.warning
    warning.assert_called_once()
    assert "Failed to attach indexed file to workspace 'ws1'" in warning.call_args.args[0]
    assert str(failure) in warning.call_args.args[0]
    # Keyword arguments would make loguru str.format the exception text.
    assert warning.call_args.kwargs == {}


@pytest.mark.asyncio
async def test_actor_logs_a_workspace_attachment_failure_after_indexing(tmp_path) -> None:
    path = tmp_path / "doc.txt"
    path.write_bytes(b"x")
    actor = _bare_worker_actor(save_uploaded_files=True, worker=_RecordingWorker())
    actor._catalog_store.workspace_repo.add_files_to_workspace = AsyncMock(side_effect=[RuntimeError("ws1 down")])
    actor._catalog_store.document_repo.mark_file_independently_indexed = AsyncMock(return_value=False)

    with pytest.raises(RuntimeError, match="Cannot protect indexed file 'f'"):
        await actor.process_file(
            task_id="t", path=str(path), metadata={"file_id": "f"}, partition="p", workspace_ids=["ws1"]
        )

    actor._logger.bind.assert_called_with(file_id="f", partition="p", task_id="t")
    error = actor._logger.bind.return_value.opt.return_value.error
    error.assert_called_once()
    assert error.call_args.args == ("Workspace attachment failed after indexing.",)
    assert error.call_args.kwargs["error_reason"].startswith("RuntimeError: Cannot protect indexed file 'f'")


@pytest.mark.asyncio
async def test_actor_attaches_inside_the_run_with_a_postgres_fence(tmp_path) -> None:
    """The attachment is the file's last write: it runs before the worker frees the file and reports (#1430)."""
    path = tmp_path / "doc.txt"
    path.write_bytes(b"x")
    worker = _RecordingWorker()
    actor = _bare_worker_actor(save_uploaded_files=True, worker=worker)
    events: list[str] = []
    actor._catalog_store.workspace_repo.add_files_to_workspace = AsyncMock(
        side_effect=lambda *_: events.append("attached") or []
    )
    worker.release_file_fence = AsyncMock(side_effect=lambda **_: events.append("released"))

    await actor.process_file(
        task_id="t",
        path=str(path),
        metadata={"file_id": "f"},
        partition="p",
        workspace_ids=["ws1"],
        fence_holder_id="t",
    )

    assert worker.last_kwargs["before_success"] is not None
    assert events == ["attached", "released"]
    worker.release_file_fence.assert_awaited_once_with(partition="p", file_id="f", holder_id="t")


@pytest.mark.asyncio
@pytest.mark.parametrize("workspace_ids", [None, ["ws1"]])
async def test_actor_leaves_the_release_to_the_worker_without_an_attachment(tmp_path, workspace_ids) -> None:
    path = tmp_path / "doc.txt"
    path.write_bytes(b"x")
    worker = _RecordingWorker()
    actor = _bare_worker_actor(save_uploaded_files=True, worker=worker)

    await actor.process_file(
        task_id="t",
        path=str(path),
        metadata={"file_id": "f"},
        partition="p",
        workspace_ids=workspace_ids,
        replace=workspace_ids is not None,
        fence_holder_id="t",
    )

    assert worker.last_kwargs["before_success"] is None
    assert worker.released == []


@pytest.mark.asyncio
async def test_actor_attaches_after_the_run_without_a_postgres_fence(tmp_path) -> None:
    """With the Ray fences the run is reported first, as before #1430."""
    path = tmp_path / "doc.txt"
    path.write_bytes(b"x")
    events: list[str] = []

    class _OrderedWorker(_RecordingWorker):
        async def process_file(self, **kwargs) -> dict:
            result = await super().process_file(**kwargs)
            events.append("run reported")
            return result

    worker = _OrderedWorker()
    actor = _bare_worker_actor(save_uploaded_files=True, worker=worker)
    actor._catalog_store.workspace_repo.add_files_to_workspace = AsyncMock(
        side_effect=lambda *_: events.append("attached") or []
    )

    await actor.process_file(
        task_id="t", path=str(path), metadata={"file_id": "f"}, partition="p", workspace_ids=["ws1"]
    )

    assert worker.last_kwargs["before_success"] is None
    assert events == ["run reported", "attached"]


@pytest.mark.asyncio
async def test_actor_does_not_fail_a_file_a_delete_took_during_its_attachment(tmp_path) -> None:
    path = tmp_path / "doc.txt"
    path.write_bytes(b"x")
    worker = _RecordingWorker()
    actor = _bare_worker_actor(save_uploaded_files=True, worker=worker)
    actor._catalog_store.file_fence_repo = SimpleNamespace(get=AsyncMock(return_value=None))
    actor._catalog_store.workspace_repo.add_files_to_workspace = AsyncMock(return_value=["f"])
    actor._catalog_store.document_repo.mark_file_independently_indexed = AsyncMock(return_value=False)

    result = await actor.process_file(
        task_id="t",
        path=str(path),
        metadata={"file_id": "f"},
        partition="p",
        workspace_ids=["ws1"],
        fence_holder_id="t",
    )

    assert result == {"stored_count": 1, "stage": "stored"}
    actor._logger.bind.return_value.info.assert_called_once_with("File deleted during its workspace attachment.")


@pytest.mark.asyncio
@pytest.mark.parametrize("fails", [False, True])
async def test_actor_renews_the_fence_while_it_works_and_stops_after(tmp_path, fails) -> None:
    """The pool renews too, but only while the pool actor lives (#1430)."""
    path = tmp_path / "doc.txt"
    path.write_bytes(b"x")

    class _YieldingWorker(_RecordingWorker):
        async def process_file(self, **kwargs) -> dict:
            await asyncio.sleep(0)  # lets the renewal start, as real work does
            return await super().process_file(**kwargs)

    worker = _YieldingWorker(error=RuntimeError("boom") if fails else None)
    actor = _bare_worker_actor(save_uploaded_files=True, worker=worker)

    try:
        await actor.process_file(
            task_id="t", path=str(path), metadata={"file_id": "f"}, partition="p", fence_holder_id="t"
        )
    except RuntimeError:
        assert fails

    assert worker.renewals == [{"partition": "p", "file_id": "f", "holder_id": "t"}]
    assert worker.renewal_stopped


@pytest.mark.asyncio
async def test_actor_renews_nothing_without_a_fence(tmp_path) -> None:
    path = tmp_path / "doc.txt"
    path.write_bytes(b"x")
    worker = _RecordingWorker()
    actor = _bare_worker_actor(save_uploaded_files=True, worker=worker)

    await actor.process_file(task_id="t", path=str(path), metadata={"file_id": "f"}, partition="p")

    assert worker.renewals == []


@pytest.mark.asyncio
async def test_actor_transfers_ownership_only_after_all_attachments_succeed(tmp_path) -> None:
    path = tmp_path / "doc.txt"
    path.write_bytes(b"x")
    actor = _bare_worker_actor(save_uploaded_files=True, worker=_RecordingWorker())
    attach = actor._catalog_store.workspace_repo.add_files_to_workspace

    async def transfer(*args):
        assert attach.await_count == 2
        return True

    finalize = actor._catalog_store.document_repo.finalize_file_workspace_ownership
    finalize.side_effect = transfer
    await actor.process_file(
        task_id="t", path=str(path), metadata={"file_id": "f"}, partition="p", workspace_ids=["ws1", "ws2"]
    )
    finalize.assert_awaited_once_with("f", "p", ["ws1", "ws2"])
    # Attachment is keyed on the file's partition: workspace ids are only unique there.
    attach.assert_any_await("p", "ws1", ["f"])
    attach.assert_any_await("p", "ws2", ["f"])
    actor._catalog_store.document_repo.mark_file_independently_indexed.assert_not_awaited()


@pytest.mark.asyncio
async def test_actor_propagates_workspace_attachment_cancellation(tmp_path) -> None:
    path = tmp_path / "doc.txt"
    path.write_bytes(b"x")
    actor = _bare_worker_actor(save_uploaded_files=True, worker=_RecordingWorker())
    actor._catalog_store.workspace_repo.add_files_to_workspace = AsyncMock(side_effect=asyncio.CancelledError())

    with pytest.raises(asyncio.CancelledError):
        await actor.process_file(
            task_id="t",
            path=str(path),
            metadata={"file_id": "f"},
            partition="p",
            workspace_ids=["ws1"],
        )

    actor._catalog_store.document_repo.mark_file_independently_indexed.assert_not_awaited()


@contextmanager
def _active_indexation_config(actor, config):
    """Run the block as if a file carrying *config* were dispatched to the actor."""
    token = actor._active_indexation_config.set(config)
    try:
        yield
    finally:
        actor._active_indexation_config.reset(token)


@pytest.mark.asyncio
async def test_actor_resolves_the_default_asr_prompt_without_a_preset_selection() -> None:
    actor = _bare_worker_actor(save_uploaded_files=True, worker=_RecordingWorker())
    resolve_prompt = AsyncMock(return_value="prompt")
    actor._prompt_service = SimpleNamespace(resolve_prompt=resolve_prompt)

    assert await actor._resolve_transcription_prompt() == "prompt"
    resolve_prompt.assert_awaited_once_with("asr_transcription")


@pytest.mark.asyncio
async def test_actor_uses_native_asr_prompt_when_resolution_fails() -> None:
    actor = _bare_worker_actor(save_uploaded_files=True, worker=_RecordingWorker())
    resolve_prompt = AsyncMock(side_effect=RuntimeError("database unavailable"))
    actor._prompt_service = SimpleNamespace(resolve_prompt=resolve_prompt)

    assert await actor._resolve_transcription_prompt() is None
    resolve_prompt.assert_awaited_once_with("asr_transcription")


@pytest.mark.asyncio
async def test_actor_resolves_the_preset_asr_prompt_before_the_default() -> None:
    actor = _bare_worker_actor(save_uploaded_files=True, worker=_RecordingWorker())
    actor._prompt_service.resolve_prompt = AsyncMock(return_value="preset prompt")

    with _active_indexation_config(actor, {"asr_transcription_prompt_name": "meeting-diarization"}):
        assert await actor._resolve_transcription_prompt() == "preset prompt"

    actor._prompt_service.resolve_prompt.assert_awaited_once_with(
        "asr_transcription",
        names=["meeting-diarization"],
        strict_names=True,
    )


@pytest.mark.asyncio
async def test_actor_rejects_an_unavailable_selected_asr_prompt() -> None:
    actor = _bare_worker_actor(save_uploaded_files=True, worker=_RecordingWorker())

    class PromptService:
        async def resolve_prompt(
            self,
            _prompt_type: str,
            names: list[str] | None = None,
            *,
            strict_names: bool = False,
        ) -> str:
            if names == ["retired-asr"] and strict_names:
                raise NotFoundError("Selected ASR prompt 'retired-asr' no longer exists")
            return "default prompt"

    actor._prompt_service = PromptService()

    with _active_indexation_config(actor, {"asr_transcription_prompt_name": "retired-asr"}):
        with pytest.raises(NotFoundError, match="retired-asr"):
            await actor._resolve_transcription_prompt()


@pytest.mark.asyncio
async def test_actor_uses_the_global_asr_prompt_when_an_active_preset_has_no_selection() -> None:
    actor = _bare_worker_actor(save_uploaded_files=True, worker=_RecordingWorker())
    actor._prompt_service.resolve_prompt = AsyncMock(return_value="global prompt")

    with _active_indexation_config(actor, {}):
        assert await actor._resolve_transcription_prompt() == "global prompt"

    # An absent preset selection takes the prompt service's global-default path.
    actor._prompt_service.resolve_prompt.assert_awaited_once_with("asr_transcription")


def test_actor_resolves_the_preset_stt_endpoint_before_the_default() -> None:
    actor = _bare_worker_actor(save_uploaded_files=True, worker=_RecordingWorker())
    default = ModelEndpointConfig(endpoint="http://whisper:8000/v1", model_name="whisper")
    moss = ModelEndpointConfig(endpoint="http://moss:8000/v1", model_name="moss-transcribe-diarize")
    actor._cfg = SimpleNamespace(models=SimpleNamespace(stt={"default": default, "moss": moss}))

    assert actor._resolve_transcription_endpoint() is default

    with _active_indexation_config(actor, {"stt": "moss"}):
        assert actor._resolve_transcription_endpoint() is moss


def test_actor_rejects_an_unavailable_selected_stt_endpoint() -> None:
    actor = _bare_worker_actor(save_uploaded_files=True, worker=_RecordingWorker())
    default = ModelEndpointConfig(endpoint="http://whisper:8000/v1", model_name="whisper")
    actor._cfg = SimpleNamespace(models=SimpleNamespace(stt={"default": default}))

    with _active_indexation_config(actor, {"stt": "retired-moss"}):
        with pytest.raises(KeyError, match="retired-moss"):
            actor._resolve_transcription_endpoint()


@pytest.mark.parametrize(
    ("model_name", "endpoint_url"),
    [(None, "http://moss:8000/v1"), ("", "http://moss:8000/v1"), ("   ", "http://moss:8000/v1"), ("moss", "   ")],
)
def test_actor_rejects_an_incomplete_selected_stt_endpoint(model_name: str | None, endpoint_url: str) -> None:
    """An incomplete selection must fail the file, not degrade to TRANSCRIBER_*.

    OpenAIAudioClient reads a missing endpoint/model as "no endpoint configured"
    and transcribes with the env fallback, dropping the selection's ``extra``
    request options too — so the file would *succeed* while a different provider
    produced the transcript. seed_defaults writes STT rows straight from
    TRANSCRIBER_MODEL, bypassing the API's validate_stt_fields guard, so a blank
    model name can reach the registry.
    """
    actor = _bare_worker_actor(save_uploaded_files=True, worker=_RecordingWorker())
    default = ModelEndpointConfig(endpoint="http://whisper:8000/v1", model_name="whisper")
    incomplete = ModelEndpointConfig(endpoint=endpoint_url, model_name=model_name)
    actor._cfg = SimpleNamespace(models=SimpleNamespace(stt={"default": default, "moss": incomplete}))

    with _active_indexation_config(actor, {"stt": "moss"}):
        with pytest.raises(KeyError, match="incomplete"):
            actor._resolve_transcription_endpoint()


def test_actor_keeps_an_incomplete_global_default_stt_endpoint() -> None:
    """Without an explicit selection the parser's TRANSCRIBER_* fallback stands.

    Only a *named* selection carries the promise that this exact provider runs;
    the unset path must keep degrading rather than failing files on deployments
    that never registered a complete STT endpoint.
    """
    actor = _bare_worker_actor(save_uploaded_files=True, worker=_RecordingWorker())
    incomplete = ModelEndpointConfig(endpoint="http://whisper:8000/v1", model_name=None)
    actor._cfg = SimpleNamespace(models=SimpleNamespace(stt={"default": incomplete}))

    with _active_indexation_config(actor, {}):
        assert actor._resolve_transcription_endpoint() is incomplete


def test_actor_rejects_a_selected_stt_endpoint_when_the_registry_is_unavailable() -> None:
    actor = _bare_worker_actor(save_uploaded_files=True, worker=_RecordingWorker())
    actor._cfg = SimpleNamespace(models=SimpleNamespace(stt=None))

    with _active_indexation_config(actor, {"stt": "moss"}):
        with pytest.raises(KeyError, match="moss"):
            actor._resolve_transcription_endpoint()


def test_actor_trims_a_preset_stt_selection_before_resolving_it() -> None:
    actor = _bare_worker_actor(save_uploaded_files=True, worker=_RecordingWorker())
    default = ModelEndpointConfig(endpoint="http://whisper:8000/v1", model_name="whisper")
    moss = ModelEndpointConfig(endpoint="http://moss:8000/v1", model_name="moss-transcribe-diarize")
    actor._cfg = SimpleNamespace(models=SimpleNamespace(stt={"default": default, "moss": moss}))

    with _active_indexation_config(actor, {"stt": " moss "}):
        assert actor._resolve_transcription_endpoint() is moss


@pytest.mark.asyncio
async def test_actor_trims_a_preset_asr_prompt_selection_before_resolving_it() -> None:
    actor = _bare_worker_actor(save_uploaded_files=True, worker=_RecordingWorker())

    async def resolve_prompt(
        _prompt_type: str,
        names: list[str] | None = None,
        *,
        strict_names: bool = False,
    ) -> str:
        return "meeting prompt" if names == ["meeting"] else "default prompt"

    actor._prompt_service = SimpleNamespace(resolve_prompt=resolve_prompt)

    with _active_indexation_config(actor, {"asr_transcription_prompt_name": " meeting "}):
        assert await actor._resolve_transcription_prompt() == "meeting prompt"


@pytest.mark.asyncio
async def test_actor_keeps_concurrent_preset_transcription_settings_task_local(tmp_path) -> None:
    """A parse timeout must not lose or cross-contaminate task-local preset settings."""
    from core.models.document import Document, ProcessedDocument
    from services.workers.indexer_actor import IndexerWorker
    from services.workers.ray_task_state import RayTaskState
    from services.workers.stages.parse import parse_stage

    seen: dict[str, tuple[str, str]] = {}
    barrier = asyncio.Barrier(2)

    class ResolverParser:
        async def parse(self, document: Document) -> ProcessedDocument:
            await barrier.wait()
            endpoint = actor._resolve_transcription_endpoint()
            prompt = await actor._resolve_transcription_prompt()
            assert endpoint is not None
            assert prompt is not None
            seen[document.id] = (endpoint.model_name or "", prompt)
            return ProcessedDocument(document_id=document.id)

    class ParsingPipeline:
        async def run(self, row: dict[str, object]) -> dict[str, object]:
            await parse_stage(row, ResolverParser(), timeout=0.5)
            row["stored_count"] = 1
            row["stage"] = "stored"
            return row

    worker_task_state = SimpleNamespace(
        set_state=SimpleNamespace(remote=AsyncMock(return_value=True)),
        complete_with_degraded_stages=SimpleNamespace(remote=AsyncMock(return_value="completed")),
        set_failed_if_not_cancelled=SimpleNamespace(remote=AsyncMock(return_value=True)),
    )
    worker = IndexerWorker(pipeline=ParsingPipeline(), task_state=RayTaskState(worker_task_state))

    actor = _bare_worker_actor(save_uploaded_files=True, worker=worker)
    actor._cfg = SimpleNamespace(
        loader=SimpleNamespace(file_loaders=SimpleNamespace(wav="LocalWhisperLoader", mp3="LocalWhisperLoader")),
        models=SimpleNamespace(
            stt={
                "default": ModelEndpointConfig(endpoint="http://default:8000/v1", model_name="default"),
                "moss-a": ModelEndpointConfig(endpoint="http://moss-a:8000/v1", model_name="moss-a"),
                "moss-b": ModelEndpointConfig(endpoint="http://moss-b:8000/v1", model_name="moss-b"),
            }
        ),
    )

    async def resolve_prompt(
        _prompt_type: str,
        names: list[str] | None = None,
        *,
        strict_names: bool = False,
    ) -> str:
        return f"prompt:{names[0]}" if names else "prompt:default"

    actor._prompt_service = SimpleNamespace(resolve_prompt=resolve_prompt)
    actor._resolve_ingest_prompts = _AsyncReturn({})
    first_path = tmp_path / "a.mp3"
    second_path = tmp_path / "b.mp3"
    first_path.write_bytes(b"audio")
    second_path.write_bytes(b"audio")

    await asyncio.gather(
        actor.process_file(
            task_id="a",
            path=str(first_path),
            metadata={"file_id": "a"},
            partition="a",
            indexation_config={"stt": "moss-a", "asr_transcription_prompt_name": "prompt-a"},
        ),
        actor.process_file(
            task_id="b",
            path=str(second_path),
            metadata={"file_id": "b"},
            partition="b",
            indexation_config={"stt": "moss-b", "asr_transcription_prompt_name": "prompt-b"},
        ),
    )

    assert seen == {
        "a": ("moss-a", "prompt:prompt-a"),
        "b": ("moss-b", "prompt:prompt-b"),
    }


@pytest.mark.asyncio
async def test_actor_does_not_start_without_registered_worker_ref(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    import services.workers.indexer_pool as module

    path = tmp_path / "doc.txt"
    path.write_bytes(b"x")
    worker = _RecordingWorker()
    actor = _bare_worker_actor(save_uploaded_files=True, worker=worker)
    actor._task_state_manager.get_object_ref.remote.return_value = None
    monkeypatch.setattr(module, "_WORKER_REF_REGISTRATION_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(module, "_WORKER_REF_REGISTRATION_POLL_SECONDS", 0.001)

    with pytest.raises(RuntimeError, match="registered task reference"):
        await actor.process_file(task_id="t", path=str(path), metadata={"file_id": "f"}, partition="p")

    worker_ref_error = module._MISSING_WORKER_REF_ERROR
    actor._task_state_manager.set_failed_if_not_cancelled.remote.assert_awaited_once_with("t", worker_ref_error)
    assert worker.calls == 0
    # #1296: the failure is logged with the task's context, not only recorded in the TSM.
    actor._logger.bind.assert_called_once_with(file_id="f", partition="p", task_id="t")
    actor._logger.bind.return_value.opt.return_value.error.assert_called_once()


@pytest.mark.asyncio
async def test_worker_polls_registration_without_fetching_its_own_ref(tmp_path) -> None:
    """#1296: a worker that fetched its own task ref would make Ray print each failure as unhandled."""
    path = tmp_path / "doc.txt"
    path.write_bytes(b"x")
    worker = _RecordingWorker()
    actor = _bare_worker_actor(save_uploaded_files=True, worker=worker)
    actor._task_state_manager.has_object_ref = SimpleNamespace(remote=AsyncMock(return_value=True))

    await actor.process_file(task_id="t", path=str(path), metadata={"file_id": "f"}, partition="p")

    actor._task_state_manager.has_object_ref.remote.assert_awaited_with("t")
    actor._task_state_manager.get_object_ref.remote.assert_not_awaited()
    assert worker.calls == 1


@pytest.mark.asyncio
async def test_worker_does_not_start_while_has_object_ref_is_false(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    import services.workers.indexer_pool as module

    path = tmp_path / "doc.txt"
    path.write_bytes(b"x")
    worker = _RecordingWorker()
    actor = _bare_worker_actor(save_uploaded_files=True, worker=worker)
    actor._task_state_manager.has_object_ref = SimpleNamespace(remote=AsyncMock(return_value=False))
    monkeypatch.setattr(module, "_WORKER_REF_REGISTRATION_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(module, "_WORKER_REF_REGISTRATION_POLL_SECONDS", 0.001)

    with pytest.raises(RuntimeError, match="registered task reference"):
        await actor.process_file(task_id="t", path=str(path), metadata={"file_id": "f"}, partition="p")

    assert worker.calls == 0


@pytest.mark.asyncio
async def test_missing_worker_reference_records_a_canonical_reason(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    import services.workers.indexer_pool as module

    path = tmp_path / "doc.txt"
    path.write_bytes(b"x")
    actor = _bare_worker_actor(save_uploaded_files=True, worker=_RecordingWorker())
    actor._task_state_manager.get_object_ref.remote.return_value = None
    set_failed = AsyncMock(return_value=True)
    actor._task_state_manager._ray_actor_method_names = {
        "set_failed_if_not_cancelled",
        "set_failed_with_reason_if_not_cancelled",
    }
    actor._task_state_manager.set_failed_with_reason_if_not_cancelled = SimpleNamespace(remote=set_failed)
    monkeypatch.setattr(module, "_WORKER_REF_REGISTRATION_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(module, "_WORKER_REF_REGISTRATION_POLL_SECONDS", 0.001)

    with pytest.raises(RuntimeError, match="registered task reference"):
        await actor.process_file(task_id="t", path=str(path), metadata={"file_id": "f"}, partition="p")

    assert set_failed.await_args.args == ("t", module._MISSING_WORKER_REF_ERROR, module._MISSING_WORKER_REF_ERROR)


@pytest.mark.asyncio
async def test_actor_keeps_upload_by_default(tmp_path) -> None:
    path = tmp_path / "doc.txt"
    path.write_bytes(b"x")
    actor = _bare_worker_actor(save_uploaded_files=True, worker=_RecordingWorker())

    await actor.process_file(task_id="t", path=str(path), metadata={"file_id": "f"}, partition="p")

    # Default: the raw upload stays on disk so the source-download route can
    # serve it back for Chainlit source viewing.
    assert path.exists()


@pytest.mark.asyncio
async def test_actor_releases_content_claim_after_indexing(tmp_path) -> None:
    path = tmp_path / "doc.txt"
    path.write_bytes(b"x")
    worker = _RecordingWorker()
    actor = _bare_worker_actor(save_uploaded_files=True, worker=worker)

    await actor.process_file(
        task_id="t",
        path=str(path),
        metadata={
            "file_id": "f",
            "content_sha256": "abc123",
            CONTENT_CLAIM_TOKEN_METADATA_KEY: "attempt-1",
        },
        partition="p",
    )

    actor._catalog_store.document_repo.release_content_sha256_claim.assert_awaited_once_with(
        file_id="f",
        partition="p",
        content_sha256="abc123",
        claim_token="attempt-1",
    )
    assert CONTENT_CLAIM_TOKEN_METADATA_KEY not in worker.last_kwargs["metadata"]


@pytest.mark.asyncio
@pytest.mark.parametrize("sent", [None, {"file_id": "f"}])
async def test_actor_hands_the_worker_what_its_callback_echoes(tmp_path, sent) -> None:
    path = tmp_path / "doc.txt"
    path.write_bytes(b"x")
    worker = _RecordingWorker()
    actor = _bare_worker_actor(save_uploaded_files=True, worker=worker)
    metadata = {"file_id": "f", "doc_rev": "3-abc", CONTENT_CLAIM_TOKEN_METADATA_KEY: "attempt-1"}

    await actor.process_file(task_id="t", path=str(path), metadata=metadata, partition="p", callback_metadata=sent)

    # Without one, the callback echoes the metadata indexed, as before.
    expected = sent if sent is not None else {"file_id": "f", "doc_rev": "3-abc"}
    assert worker.last_kwargs["callback_metadata"] == expected


@pytest.mark.asyncio
async def test_actor_purges_upload_when_disabled(tmp_path) -> None:
    path = tmp_path / "doc.txt"
    path.write_bytes(b"x")
    actor = _bare_worker_actor(save_uploaded_files=False, upload_root=tmp_path, worker=_RecordingWorker())

    await actor.process_file(task_id="t", path=str(path), metadata={"file_id": "f"}, partition="p")

    # save_uploaded_files=False (client manages its own files): purged on success.
    assert not path.exists()


@pytest.mark.asyncio
async def test_actor_purges_upload_on_worker_failure(tmp_path) -> None:
    path = tmp_path / "doc.txt"
    path.write_bytes(b"x")
    actor = _bare_worker_actor(
        save_uploaded_files=False, upload_root=tmp_path, worker=_RecordingWorker(error=RuntimeError("boom"))
    )

    with pytest.raises(RuntimeError, match="boom"):
        await actor.process_file(task_id="t", path=str(path), metadata={"file_id": "f"}, partition="p")

    # The finally runs on failure too — don't leave the client's file behind.
    assert not path.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [None, RuntimeError("boom")])
async def test_actor_keeps_markdown_copy_when_purging_upload(tmp_path, error) -> None:
    # SAVE_MARKDOWN is independent of save_uploaded_files: inspecting parser
    # output must not require keeping every raw upload.
    path = tmp_path / "doc.pdf"
    path.write_bytes(b"x")
    sidecar = tmp_path / "doc.pdf.md"
    sidecar.write_text("parsed", encoding="utf-8")
    actor = _bare_worker_actor(save_uploaded_files=False, upload_root=tmp_path, worker=_RecordingWorker(error=error))

    if error is None:
        await actor.process_file(task_id="t", path=str(path), metadata={"file_id": "f"}, partition="p")
    else:
        with pytest.raises(RuntimeError, match="boom"):
            await actor.process_file(task_id="t", path=str(path), metadata={"file_id": "f"}, partition="p")

    assert not path.exists()
    assert sidecar.read_text(encoding="utf-8") == "parsed"


@pytest.mark.asyncio
async def test_actor_keeps_markdown_copy_when_saving(tmp_path) -> None:
    path = tmp_path / "doc.pdf"
    path.write_bytes(b"x")
    sidecar = tmp_path / "doc.pdf.md"
    sidecar.write_text("parsed", encoding="utf-8")
    actor = _bare_worker_actor(save_uploaded_files=True, worker=_RecordingWorker())

    await actor.process_file(task_id="t", path=str(path), metadata={"file_id": "f"}, partition="p")

    assert path.exists()
    assert sidecar.read_text(encoding="utf-8") == "parsed"


@pytest.mark.asyncio
async def test_actor_purges_upload_on_pre_worker_failure(tmp_path) -> None:
    # The gap the old worker-level finally missed: catalog/registry init (or the
    # SERIALIZING state update) fails *before* the worker runs. The upload must
    # still be purged, and the worker must never be entered.
    path = tmp_path / "doc.txt"
    path.write_bytes(b"x")
    worker = _RecordingWorker()
    actor = _bare_worker_actor(save_uploaded_files=False, upload_root=tmp_path, worker=worker)

    async def _boom(*_a, **_k):
        raise RuntimeError("pg down")

    actor._ensure_catalog = _boom

    with pytest.raises(RuntimeError, match="pg down"):
        await actor.process_file(task_id="t", path=str(path), metadata={"file_id": "f"}, partition="p")

    assert not path.exists()
    assert worker.calls == 0


@pytest.mark.asyncio
async def test_actor_keeps_upload_on_pre_worker_failure_when_saving(tmp_path) -> None:
    # Mirror image: with saving on, a pre-worker failure must not delete the file.
    path = tmp_path / "doc.txt"
    path.write_bytes(b"x")
    actor = _bare_worker_actor(save_uploaded_files=True, worker=_RecordingWorker())

    async def _boom(*_a, **_k):
        raise RuntimeError("pg down")

    actor._ensure_catalog = _boom

    with pytest.raises(RuntimeError, match="pg down"):
        await actor.process_file(task_id="t", path=str(path), metadata={"file_id": "f"}, partition="p")

    assert path.exists()


class _FailedUploadCleaner:
    """Stands in for OriginalsCleaner at the settle: records what a job asks it to delete."""

    def __init__(self) -> None:
        self.deleted: list[list[str]] = []

    async def delete_unreferenced(self, sources) -> int:
        self.deleted.append(list(sources))
        return 0


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["worker", "pre-worker"])
async def test_a_failed_job_deletes_its_upload_unless_referenced(tmp_path, where) -> None:
    path = tmp_path / "doc.txt"
    path.write_bytes(b"x")
    cleaner = _FailedUploadCleaner()
    worker = _RecordingWorker(error=RuntimeError("boom") if where == "worker" else None)
    actor = _bare_worker_actor(save_uploaded_files=True, worker=worker, originals_cleaner=cleaner, upload_root=tmp_path)
    if where == "pre-worker":

        async def _boom(*_a, **_k):
            raise RuntimeError("boom")

        actor._ensure_catalog = _boom

    with pytest.raises(RuntimeError, match="boom"):
        await actor.process_file(task_id="t", path=str(path), metadata={"file_id": "f"}, partition="p")

    # The cleaner keeps it if the job wrote its row before it failed.
    assert cleaner.deleted == [["legacy/doc.txt"]]


@pytest.mark.asyncio
async def test_a_successful_job_keeps_its_upload(tmp_path) -> None:
    path = tmp_path / "doc.txt"
    path.write_bytes(b"x")
    cleaner = _FailedUploadCleaner()
    actor = _bare_worker_actor(
        save_uploaded_files=True, worker=_RecordingWorker(), originals_cleaner=cleaner, upload_root=tmp_path
    )

    await actor.process_file(task_id="t", path=str(path), metadata={"file_id": "f"}, partition="p")

    assert cleaner.deleted == []
    assert path.exists()


@pytest.mark.asyncio
async def test_without_saving_uploads_a_failed_job_is_purged_as_before(tmp_path) -> None:
    path = tmp_path / "doc.txt"
    path.write_bytes(b"x")
    cleaner = _FailedUploadCleaner()
    worker = _RecordingWorker(error=RuntimeError("boom"))
    actor = _bare_worker_actor(
        save_uploaded_files=False, upload_root=tmp_path, worker=worker, originals_cleaner=cleaner
    )

    with pytest.raises(RuntimeError, match="boom"):
        await actor.process_file(task_id="t", path=str(path), metadata={"file_id": "f"}, partition="p")

    assert not path.exists()
    assert cleaner.deleted == []


async def _stored_upload(root: Path, key: str) -> str:
    store = FsObjectStore(root)
    await store.put_bytes(key, b"x")
    return store.source_for(key)


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [None, RuntimeError("boom")])
async def test_an_upload_the_key_says_is_not_kept_goes_whatever_the_workers_setting(tmp_path, error) -> None:
    # A worker created while SAVE_UPLOADED_FILES was true keeps that value
    # after an upgrade sets it to false: the key says the upload goes.
    key = object_keys.upload_key(object_keys.new_upload_id(), ".txt")
    source = await _stored_upload(tmp_path, key)
    cleaner = _FailedUploadCleaner()
    actor = _bare_worker_actor(
        save_uploaded_files=True, upload_root=tmp_path, worker=_RecordingWorker(error=error), originals_cleaner=cleaner
    )

    kwargs = {"task_id": "t", "path": source, "object_key": key, "metadata": {"file_id": "f"}, "partition": "p"}
    if error is None:
        await actor.process_file(**kwargs)
    else:
        with pytest.raises(RuntimeError, match="boom"):
            await actor.process_file(**kwargs)

    assert not await FsObjectStore(tmp_path).exists(key)
    assert cleaner.deleted == []


@pytest.mark.asyncio
async def test_an_original_the_key_says_is_kept_stays_whatever_the_workers_setting(tmp_path) -> None:
    # A worker created while SAVE_UPLOADED_FILES was false keeps that value
    # after an upgrade sets it to true: the key says the original stays.
    key = object_keys.original_key("p", "f", object_keys.new_upload_id(), ".txt")
    source = await _stored_upload(tmp_path, key)
    actor = _bare_worker_actor(save_uploaded_files=False, upload_root=tmp_path, worker=_RecordingWorker())

    await actor.process_file(task_id="t", path=source, object_key=key, metadata={"file_id": "f"}, partition="p")

    assert await FsObjectStore(tmp_path).exists(key)


@pytest.mark.asyncio
async def test_a_task_whose_upload_the_store_does_not_keep_is_logged(tmp_path) -> None:
    elsewhere = tmp_path / "elsewhere.txt"
    elsewhere.write_bytes(b"x")
    actor = _bare_worker_actor(save_uploaded_files=False, upload_root=tmp_path / "data", worker=_RecordingWorker())

    await actor.process_file(task_id="t", path=str(elsewhere), metadata={"file_id": "f"}, partition="p")

    assert elsewhere.exists()
    assert "doesn't keep" in actor._logger.warning.call_args.args[0]


@pytest.mark.asyncio
async def test_preflight_failure_sends_the_error_callback_and_sets_failed(tmp_path, monkeypatch) -> None:
    """IndexerWorker.process_file owns the success-path callback and is never
    reached here, but the pre-flight path must still report a terminal state —
    otherwise the callback says "error" while GET task-status shows QUEUED
    forever, and a client trusting either source disagrees with the other."""
    import services.workers.indexer_pool as module

    path = tmp_path / "doc.txt"
    path.write_bytes(b"x")
    worker = _RecordingWorker()
    actor = _bare_worker_actor(save_uploaded_files=True, worker=worker)

    async def _boom(*_a, **_k):
        raise RuntimeError("postgres down")

    actor._ensure_catalog = _boom
    actor._await_worker_ref_registration = AsyncMock(return_value=None)
    callback = AsyncMock()
    monkeypatch.setattr(module, "send_indexing_callback", callback)
    mark_failed = AsyncMock(return_value=True)
    monkeypatch.setattr(module, "retry_idempotent_ray_actor_method", mark_failed)

    metadata = {"file_id": "f", "doc_rev": "3-abc"}
    with pytest.raises(RuntimeError, match="postgres down"):
        await actor.process_file(
            task_id="t",
            path=str(path),
            metadata=metadata,
            partition="p",
            callback_url="https://cozy.example.com/ai/index/status",
            callback_token="jwt",
        )

    assert worker.calls == 0
    mark_failed.assert_awaited_once()
    assert mark_failed.await_args.kwargs["task_description"] == "set_failed_if_not_cancelled(t)"
    callback.assert_awaited_once_with(
        "https://cozy.example.com/ai/index/status",
        "p",
        "f",
        "error",
        metadata,
        callback_token="jwt",
        failure=Failure("fatal", "unexpected", retryable=False),
    )


@pytest.mark.asyncio
async def test_preflight_failure_of_a_replace_echoes_the_callers_own_metadata(tmp_path, monkeypatch) -> None:
    import services.workers.indexer_pool as module

    path = tmp_path / "doc.txt"
    path.write_bytes(b"x")
    worker = _RecordingWorker()
    actor = _bare_worker_actor(save_uploaded_files=True, worker=worker)

    async def _boom(*_a, **_k):
        raise RuntimeError("postgres down")

    actor._ensure_catalog = _boom
    actor._await_worker_ref_registration = AsyncMock(return_value=None)
    callback = AsyncMock()
    monkeypatch.setattr(module, "send_indexing_callback", callback)
    monkeypatch.setattr(module, "retry_idempotent_ray_actor_method", AsyncMock(return_value=True))
    sent = {"file_id": "f"}

    with pytest.raises(RuntimeError, match="postgres down"):
        await actor.process_file(
            task_id="t",
            path=str(path),
            metadata={**sent, "doc_rev": "3-abc"},
            partition="p",
            replace=True,
            callback_url="https://cozy.example.com/ai/index/status",
            callback_metadata=sent,
        )

    assert callback.await_args.args == ("https://cozy.example.com/ai/index/status", "p", "f", "error", sent)


@pytest.mark.asyncio
async def test_preflight_failure_captures_reason_with_new_task_state_actor(tmp_path) -> None:
    path = tmp_path / "doc.txt"
    path.write_bytes(b"x")
    actor = _bare_worker_actor(save_uploaded_files=True, worker=_RecordingWorker())

    async def _boom(*_args, **_kwargs):
        raise RuntimeError("postgres down\n<html>\n</html>")

    actor._ensure_catalog = _boom
    actor._await_worker_ref_registration = AsyncMock(return_value=None)
    set_failed = AsyncMock(return_value=True)
    actor._tsm = SimpleNamespace(
        _ray_actor_method_names={
            "set_failed_if_not_cancelled",
            "set_failed_with_reason_if_not_cancelled",
        },
        set_failed_if_not_cancelled=SimpleNamespace(remote=AsyncMock(return_value=True)),
        set_failed_with_reason_if_not_cancelled=SimpleNamespace(remote=set_failed),
    )

    with pytest.raises(RuntimeError, match="postgres down"):
        await actor.process_file(task_id="t", path=str(path), metadata={"file_id": "f"}, partition="p")

    failure = set_failed.await_args.args
    assert failure[0] == "t"
    assert "postgres down" in failure[1]
    assert failure[2] == "RuntimeError: postgres down"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("transition", "reported"),
    [
        (AsyncMock(return_value=True), True),
        (AsyncMock(side_effect=RuntimeError("tsm down")), True),
        (AsyncMock(return_value=False), False),
    ],
    ids=["accepted", "task-state-unreachable", "already-cancelled"],
)
async def test_preflight_failure_logs_only_when_the_task_really_failed(
    tmp_path, monkeypatch, transition, reported
) -> None:
    import services.workers.indexer_pool as module

    path = tmp_path / "doc.txt"
    path.write_bytes(b"x")
    callback = AsyncMock()
    monkeypatch.setattr(module, "send_indexing_callback", callback)
    actor = _bare_worker_actor(save_uploaded_files=True, worker=_RecordingWorker())
    actor._ensure_catalog = AsyncMock(side_effect=RuntimeError("postgres down"))
    actor._tsm = SimpleNamespace(set_failed_if_not_cancelled=SimpleNamespace(remote=transition))

    with pytest.raises(RuntimeError, match="postgres down"):
        await actor.process_file(
            task_id="t", path=str(path), metadata={"file_id": "f"}, partition="p", callback_url="https://cb"
        )

    opt = actor._logger.bind.return_value.opt
    assert opt.return_value.error.call_count == callback.await_count == int(reported)
    if reported:
        assert str(opt.call_args.kwargs["exception"]) == "postgres down"


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [NoIndexableContentError("empty"), ValidationError("invalid")], ids=repr)
async def test_preflight_file_outcome_warns_once_without_a_traceback(tmp_path, error) -> None:
    path = tmp_path / "doc.txt"
    path.write_bytes(b"x")
    actor = _bare_worker_actor(save_uploaded_files=True, worker=_RecordingWorker())
    actor._ensure_catalog = AsyncMock(side_effect=error)
    actor._tsm = SimpleNamespace(set_failed_if_not_cancelled=SimpleNamespace(remote=AsyncMock(return_value=True)))

    with pytest.raises(type(error)):
        await actor.process_file(task_id="t", path=str(path), metadata={"file_id": "f"}, partition="p")

    bound = actor._logger.bind.return_value
    bound.warning.assert_called_once()
    assert bound.warning.call_args.args == ("File indexing failed.",)
    bound.opt.assert_not_called()


@pytest.mark.asyncio
async def test_preflight_failure_logs_before_the_callback_a_cancellation_can_interrupt(tmp_path, monkeypatch) -> None:
    import services.workers.indexer_pool as module

    path = tmp_path / "doc.txt"
    path.write_bytes(b"x")
    monkeypatch.setattr(module, "send_indexing_callback", AsyncMock(side_effect=asyncio.CancelledError()))
    actor = _bare_worker_actor(save_uploaded_files=True, worker=_RecordingWorker())
    actor._ensure_catalog = AsyncMock(side_effect=RuntimeError("postgres down"))
    actor._tsm = SimpleNamespace(set_failed_if_not_cancelled=SimpleNamespace(remote=AsyncMock(return_value=True)))

    with pytest.raises(asyncio.CancelledError):
        await actor.process_file(task_id="t", path=str(path), metadata={"file_id": "f"}, partition="p")

    actor._logger.bind.return_value.opt.return_value.error.assert_called_once()


@pytest.mark.asyncio
async def test_preflight_failure_keeps_its_reason_when_a_cancellation_interrupts_the_report(
    tmp_path, monkeypatch
) -> None:
    path = tmp_path / "doc.txt"
    path.write_bytes(b"x")
    monkeypatch.setattr("services.workers.ray_utils.ray.cancel", lambda *_a, **_k: None)
    actor = _bare_worker_actor(save_uploaded_files=True, worker=_RecordingWorker())
    actor._ensure_catalog = AsyncMock(side_effect=RuntimeError("postgres down"))
    actor._tsm = SimpleNamespace(
        set_failed_if_not_cancelled=SimpleNamespace(remote=AsyncMock(side_effect=asyncio.CancelledError()))
    )

    with pytest.raises(asyncio.CancelledError):
        await actor.process_file(task_id="t", path=str(path), metadata={"file_id": "f"}, partition="p")

    opt = actor._logger.bind.return_value.opt
    assert str(opt.call_args.kwargs["exception"]) == "postgres down"
    opt.return_value.warning.assert_called_once()
    assert opt.return_value.warning.call_args.args == ("Indexing error interrupted by a cancellation.",)
    opt.return_value.error.assert_not_called()


@pytest.mark.asyncio
async def test_lease_lost_during_a_preflight_report_logs_one_failure_and_keeps_the_reason(
    tmp_path, monkeypatch
) -> None:
    """The lost lease is the task's one failure line; the error it interrupted stays in the logs."""
    import services.workers.indexer_pool as module
    from services.workers.worker_lease import WorkerLeaseLostError

    path = tmp_path / "doc.txt"
    path.write_bytes(b"x")
    monkeypatch.setattr(module, "worker_lease_loss", lambda _lease: WorkerLeaseLostError("lease lost"))
    monkeypatch.setattr("services.workers.ray_utils.ray.cancel", lambda *_a, **_k: None)
    actor = _bare_worker_actor(save_uploaded_files=True, worker=_RecordingWorker())
    actor._ensure_catalog = AsyncMock(side_effect=RuntimeError("postgres down"))
    actor._tsm = SimpleNamespace(
        set_failed_if_not_cancelled=SimpleNamespace(remote=AsyncMock(side_effect=[asyncio.CancelledError(), True]))
    )

    with pytest.raises(WorkerLeaseLostError):
        await actor.process_file(task_id="t", path=str(path), metadata={"file_id": "f"}, partition="p")

    opt = actor._logger.bind.return_value.opt
    assert [str(call.kwargs["exception"]) for call in opt.call_args_list] == ["postgres down", "lease lost"]
    assert opt.return_value.warning.call_args.args == ("Indexing error interrupted by a cancellation.",)
    opt.return_value.error.assert_called_once()
    assert opt.return_value.error.call_args.args == ("File indexing failed.",)


@pytest.mark.asyncio
async def test_preflight_failure_without_callback_url_still_sets_failed(tmp_path, monkeypatch) -> None:
    import services.workers.indexer_pool as module

    path = tmp_path / "doc.txt"
    path.write_bytes(b"x")
    actor = _bare_worker_actor(save_uploaded_files=True, worker=_RecordingWorker())

    async def _boom(*_a, **_k):
        raise RuntimeError("postgres down")

    actor._ensure_catalog = _boom
    actor._await_worker_ref_registration = AsyncMock(return_value=None)
    callback = AsyncMock()
    monkeypatch.setattr(module, "send_indexing_callback", callback)
    mark_failed = AsyncMock(return_value=True)
    monkeypatch.setattr(module, "retry_idempotent_ray_actor_method", mark_failed)

    with pytest.raises(RuntimeError, match="postgres down"):
        await actor.process_file(task_id="t", path=str(path), metadata={"file_id": "f"}, partition="p")

    mark_failed.assert_awaited_once()
    callback.assert_awaited_once()
    assert callback.await_args[0][0] is None


@pytest.mark.asyncio
async def test_preflight_failure_still_notifies_when_the_tsm_is_unreachable(tmp_path, monkeypatch) -> None:
    """If the TSM is down, set_failed_if_not_cancelled can't run either, but a
    client waiting on the callback must not be left with neither signal."""
    import services.workers.indexer_pool as module

    path = tmp_path / "doc.txt"
    path.write_bytes(b"x")
    actor = _bare_worker_actor(save_uploaded_files=True, worker=_RecordingWorker())

    async def _boom(*_a, **_k):
        raise RuntimeError("postgres down")

    actor._ensure_catalog = _boom
    actor._await_worker_ref_registration = AsyncMock(return_value=None)
    callback = AsyncMock()
    monkeypatch.setattr(module, "send_indexing_callback", callback)
    monkeypatch.setattr(
        module, "retry_idempotent_ray_actor_method", AsyncMock(side_effect=RuntimeError("tsm unreachable"))
    )

    with pytest.raises(RuntimeError, match="postgres down"):
        await actor.process_file(
            task_id="t",
            path=str(path),
            metadata={"file_id": "f"},
            partition="p",
            callback_url="https://cozy.example.com/ai/index/status",
        )

    callback.assert_awaited_once()


@pytest.mark.asyncio
async def test_cancelled_preflight_sends_no_callback(tmp_path, monkeypatch) -> None:
    """A cancelled task notifies nothing — the worker's gate says the same."""
    import services.workers.indexer_pool as module

    path = tmp_path / "doc.txt"
    path.write_bytes(b"x")
    actor = _bare_worker_actor(save_uploaded_files=True, worker=_RecordingWorker())

    async def _cancelled(*_a, **_k):
        raise asyncio.CancelledError()

    actor._ensure_catalog = _cancelled
    callback = AsyncMock()
    monkeypatch.setattr(module, "send_indexing_callback", callback)

    with pytest.raises(asyncio.CancelledError):
        await actor.process_file(
            task_id="t",
            path=str(path),
            metadata={"file_id": "f"},
            partition="p",
            callback_url="https://cozy.example.com/ai/index/status",
        )

    callback.assert_not_awaited()


def _preflight_failing_actor(tmp_path, monkeypatch, *, was_failed=True):
    """A bare actor whose pre-flight fails, recording the drop and the send in order."""
    import services.workers.indexer_pool as module

    path = tmp_path / "doc.txt"
    path.write_bytes(b"x")
    actor = _bare_worker_actor(save_uploaded_files=True, worker=_RecordingWorker())
    actor._await_worker_ref_registration = AsyncMock(side_effect=RuntimeError("postgres down"))
    events: list[str] = []
    actor._catalog_store.job_repo.drop_ray_callback = AsyncMock(side_effect=lambda _id: events.append("dropped"))
    callback = AsyncMock(side_effect=lambda *_a, **_k: events.append("sent"))
    monkeypatch.setattr(module, "send_indexing_callback", callback)
    monkeypatch.setattr(module, "retry_idempotent_ray_actor_method", AsyncMock(return_value=was_failed))
    return actor, str(path), events


@pytest.mark.asyncio
async def test_a_preflight_failure_drops_the_kept_callback_before_sending_its_own(tmp_path, monkeypatch) -> None:
    """Else a restart before the FAILED write lands fails the task again and the client gets a second error."""
    actor, path, events = _preflight_failing_actor(tmp_path, monkeypatch)

    with pytest.raises(RuntimeError, match="postgres down"):
        await actor.process_file(
            task_id="t", path=path, metadata={"file_id": "f"}, partition="p", callback_url="https://cozy.example.com/s"
        )

    actor._catalog_store.job_repo.drop_ray_callback.assert_awaited_once_with("t")
    assert events == ["dropped", "sent"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("callback_url", "was_failed"), [(None, True), ("https://cozy.example.com/s", False)], ids=["no-url", "not-failed"]
)
async def test_a_preflight_failure_drops_nothing_when_it_sends_nothing(
    tmp_path, monkeypatch, callback_url, was_failed
) -> None:
    """Nothing was kept without a URL; a task already settled had its callback dropped by the settle."""
    actor, path, _events = _preflight_failing_actor(tmp_path, monkeypatch, was_failed=was_failed)

    with pytest.raises(RuntimeError, match="postgres down"):
        await actor.process_file(
            task_id="t", path=path, metadata={"file_id": "f"}, partition="p", callback_url=callback_url
        )

    actor._catalog_store.job_repo.drop_ray_callback.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_failed_drop_of_the_kept_callback_still_sends_the_error(tmp_path, monkeypatch) -> None:
    import services.workers.indexer_pool as module

    actor, path, _events = _preflight_failing_actor(tmp_path, monkeypatch)
    actor._catalog_store.job_repo.drop_ray_callback = AsyncMock(side_effect=RuntimeError("postgres down"))
    callback = AsyncMock()
    monkeypatch.setattr(module, "send_indexing_callback", callback)

    with pytest.raises(RuntimeError, match="postgres down"):
        await actor.process_file(
            task_id="t", path=path, metadata={"file_id": "f"}, partition="p", callback_url="https://cozy.example.com/s"
        )

    callback.assert_awaited_once()
    actor._logger.bind.return_value.warning.assert_any_call(
        "Failed to drop the kept indexing callback", error_type="RuntimeError"
    )


# ---------------------------------------------------------------------------
# _build_vector_field_resolver
# ---------------------------------------------------------------------------


def _vector_field_resolver():
    from services.workers.indexer_pool import _build_vector_field_resolver

    embedders = {
        # Renamed since creation: the field is read from the registry, not derived from the name.
        "renamed": ModelEndpointConfig(name="renamed", endpoint="http://x/v1", vector_field="vector_original"),
        "unmigrated": ModelEndpointConfig(name="unmigrated", endpoint="http://x/v1"),
    }
    # No endpoint is the default, but the global config names an embedder.
    global_embedder = SimpleNamespace(base_url="http://embedder/v1", model_name="embed-model")
    return _build_vector_field_resolver(
        SimpleNamespace(models=SimpleNamespace(embedder=embedders), embedder=global_embedder)
    )


@pytest.mark.parametrize(("embedder", "field"), [("renamed", "vector_original"), ("unmigrated", None)])
def test_a_registered_embedder_resolves_to_its_own_field_or_to_nothing(embedder, field) -> None:
    assert _vector_field_resolver()(embedder) == field


@pytest.mark.parametrize(
    ("embedder", "error"),
    [("default", "Mark one embedder endpoint as the default"), ("never-registered", "'never-registered' is not")],
)
def test_an_unregistered_embedder_has_no_field_to_index_into(embedder, error) -> None:
    # The global config was never given a field: any field its vectors went to would hide them from search.
    with pytest.raises(ConfigError, match=error):
        _vector_field_resolver()(embedder)


def test_a_missing_default_embedder_reloads_the_registry_despite_a_global_embedder_config() -> None:
    import time as _time

    from services.workers.indexer_pool import IndexerWorkerActor, _default_fallbacks

    actor_class = IndexerWorkerActor.__ray_metadata__.modified_class
    pool = actor_class.__new__(actor_class)
    pool._cfg = SimpleNamespace(
        models=SimpleNamespace(embedder={}),  # the registry lacks "default"
        embedder=SimpleNamespace(base_url="http://embedder/v1", model_name="embed-model"),
    )
    pool._has_default_fallbacks = _default_fallbacks(pool._cfg)
    pool._registry_loaded_at = _time.monotonic()  # fresh, not stale
    pool._last_miss_reload_at = None

    assert pool._reload_decision({"embedder": ["default"]}) == "miss"


class _BlockingWorker(_RecordingWorker):
    def __init__(self) -> None:
        super().__init__()
        self.release = asyncio.Event()

    async def process_file(self, **kwargs) -> dict:
        await self.release.wait()
        return await super().process_file(**kwargs)


@pytest.mark.asyncio
async def test_actor_renews_the_worker_lease_only_while_the_file_is_processing(monkeypatch, tmp_path) -> None:
    """The lease is how the task state tells a live worker from a dead one once the pool actor died."""
    import services.workers.worker_lease as worker_lease

    monkeypatch.setattr(worker_lease, "WORKER_LEASE_RENEW_INTERVAL_SECONDS", 0.01)
    worker = _BlockingWorker()
    actor = _bare_worker_actor(save_uploaded_files=True, worker=worker)
    renew = AsyncMock(return_value=True)
    actor._task_state_manager.renew_worker_lease = SimpleNamespace(remote=renew)

    processing = asyncio.create_task(
        actor.process_file(task_id="t", path=str(tmp_path / "doc.txt"), metadata={"file_id": "f"}, partition="p")
    )
    while renew.await_count < 3:
        await asyncio.sleep(0.01)
    worker.release.set()
    assert await processing == {"stored_count": 1, "stage": "stored"}
    renewals = renew.await_count
    await asyncio.sleep(0.05)

    assert renew.await_count == renewals
    renew.assert_awaited_with("t")


def _renewals(outcomes: list[Any], then: Any) -> Callable[[str], Awaitable[Any]]:
    """A renew_worker_lease answering ``outcomes`` in turn, then ``then`` for good; exceptions are raised."""
    answers = iter(outcomes)

    async def renew(_task_id: str) -> Any:
        answer = next(answers, then)
        if isinstance(answer, Exception):
            raise answer
        return answer

    return renew


class _StartRecordingWorker(_BlockingWorker):
    def __init__(self) -> None:
        super().__init__()
        self.started_at: float | None = None
        self.cancelled_at: float | None = None

    async def process_file(self, **kwargs) -> dict:
        self.started_at = asyncio.get_running_loop().time()
        try:
            return await super().process_file(**kwargs)
        except asyncio.CancelledError:
            self.cancelled_at = asyncio.get_running_loop().time()
            raise


def _lease_timing(monkeypatch, *, interval: float, ttl: float) -> None:
    import services.workers.worker_lease as worker_lease

    monkeypatch.setattr(worker_lease, "WORKER_LEASE_RENEW_INTERVAL_SECONDS", interval)
    monkeypatch.setattr(worker_lease, "_WORKER_LEASE_TTL_SECONDS", ttl)


@pytest.mark.asyncio
async def test_actor_keeps_processing_when_a_lease_renewal_fails(monkeypatch, tmp_path) -> None:
    _lease_timing(monkeypatch, interval=0.01, ttl=5.0)
    worker = _BlockingWorker()
    actor = _bare_worker_actor(save_uploaded_files=True, worker=worker)
    renew = AsyncMock(side_effect=_renewals([True, RuntimeError("task state unavailable")], then=True))
    actor._task_state_manager.renew_worker_lease = SimpleNamespace(remote=renew)

    processing = asyncio.create_task(
        actor.process_file(task_id="t", path=str(tmp_path / "doc.txt"), metadata={"file_id": "f"}, partition="p")
    )
    while renew.await_count < 4:
        await asyncio.sleep(0.01)
    worker.release.set()

    assert await processing == {"stored_count": 1, "stage": "stored"}


@pytest.mark.asyncio
async def test_lease_lost_during_a_preflight_callback_reports_the_failure_once(monkeypatch, tmp_path) -> None:
    """A second report would log and notify again, and overwrite the reason with the lease loss."""
    import services.workers.indexer_pool as module

    _lease_timing(monkeypatch, interval=0.01, ttl=0.05)

    async def slow_callback(*_a, **_k) -> None:
        await asyncio.sleep(0.2)

    callback = AsyncMock(side_effect=slow_callback)
    monkeypatch.setattr(module, "send_indexing_callback", callback)
    actor = _bare_worker_actor(save_uploaded_files=True, worker=_RecordingWorker())
    actor._ensure_catalog = AsyncMock(side_effect=RuntimeError("postgres down"))
    set_failed = AsyncMock(return_value=True)
    actor._tsm = SimpleNamespace(set_failed_if_not_cancelled=SimpleNamespace(remote=set_failed))
    actor._task_state_manager.renew_worker_lease = SimpleNamespace(
        remote=_renewals([True], then=RuntimeError("task state unavailable"))
    )

    with pytest.raises(RuntimeError, match="postgres down"):
        await actor.process_file(task_id="t", path=str(tmp_path / "doc.txt"), metadata={"file_id": "f"}, partition="p")

    assert callback.await_count == set_failed.await_count == 1
    assert "postgres down" in set_failed.await_args.args[1]
    actor._logger.bind.return_value.opt.return_value.error.assert_called_once()


@pytest.mark.asyncio
async def test_lease_lost_while_the_worker_reports_its_failure_reports_it_once(monkeypatch, tmp_path) -> None:
    """The inner worker reports its own failures: from then on the lease must leave it alone."""
    _lease_timing(monkeypatch, interval=0.01, ttl=0.05)

    class _ReportingWorker(_RecordingWorker):
        async def process_file(self, **kwargs) -> dict:
            kwargs["on_failure_report"]()
            await asyncio.sleep(0.2)
            raise RuntimeError("parser exploded")

    actor = _bare_worker_actor(save_uploaded_files=True, worker=_ReportingWorker())
    set_failed = AsyncMock(return_value=True)
    actor._tsm = SimpleNamespace(set_failed_if_not_cancelled=SimpleNamespace(remote=set_failed))
    actor._task_state_manager.renew_worker_lease = SimpleNamespace(
        remote=_renewals([True], then=RuntimeError("task state unavailable"))
    )

    with pytest.raises(RuntimeError, match="parser exploded"):
        await actor.process_file(task_id="t", path=str(tmp_path / "doc.txt"), metadata={"file_id": "f"}, partition="p")

    set_failed.assert_not_awaited()


@pytest.mark.asyncio
async def test_actor_starts_only_once_a_failed_first_renewal_is_answered(monkeypatch, tmp_path) -> None:
    """Until the task state recorded the pickup, it may settle the task as abandoned and release its file."""
    _lease_timing(monkeypatch, interval=0.01, ttl=5.0)
    worker = _StartRecordingWorker()
    worker.release.set()
    actor = _bare_worker_actor(save_uploaded_files=True, worker=worker)
    attempts: list[float] = []

    async def renew(_task_id: str) -> bool:
        attempts.append(asyncio.get_running_loop().time())
        if len(attempts) <= 2:
            raise RuntimeError("task state unavailable")
        return True

    actor._task_state_manager.renew_worker_lease = SimpleNamespace(remote=renew)

    result = await actor.process_file(
        task_id="t", path=str(tmp_path / "doc.txt"), metadata={"file_id": "f"}, partition="p"
    )

    assert result == {"stored_count": 1, "stage": "stored"}
    assert worker.started_at is not None
    assert worker.started_at >= attempts[2]


@pytest.mark.asyncio
async def test_actor_fails_a_task_whose_first_renewal_is_never_answered(monkeypatch, tmp_path) -> None:
    from services.workers.worker_lease import WorkerLeaseLostError

    _lease_timing(monkeypatch, interval=0.01, ttl=0.1)
    worker = _StartRecordingWorker()
    actor = _bare_worker_actor(save_uploaded_files=True, worker=worker)
    renew = AsyncMock(side_effect=RuntimeError("task state unavailable"))
    end = AsyncMock()
    set_failed = AsyncMock(return_value=True)
    actor._task_state_manager.renew_worker_lease = SimpleNamespace(remote=renew)
    actor._task_state_manager.end_worker_lease = SimpleNamespace(remote=end)
    actor._tsm = SimpleNamespace(set_failed_if_not_cancelled=SimpleNamespace(remote=set_failed))

    with pytest.raises(WorkerLeaseLostError):
        await asyncio.wait_for(
            actor.process_file(task_id="t", path=str(tmp_path / "doc.txt"), metadata={"file_id": "f"}, partition="p"),
            timeout=5,
        )

    assert worker.started_at is None
    assert renew.await_count >= 2
    actor._task_state_manager.get_object_ref.remote.assert_not_awaited()
    set_failed.assert_awaited_once()
    assert set_failed.await_args.args[0] == "t"
    end.assert_awaited_once_with("t")


@pytest.mark.asyncio
async def test_actor_stops_before_its_lease_lapses_when_renewals_keep_failing(monkeypatch, tmp_path) -> None:
    """The task state releases the file once the lease lapses; a worker still writing then could undo a delete."""
    from services.workers.worker_lease import WorkerLeaseLostError

    ttl = 0.3
    _lease_timing(monkeypatch, interval=0.05, ttl=ttl)
    worker = _StartRecordingWorker()
    actor = _bare_worker_actor(save_uploaded_files=True, worker=worker)
    sent_at: list[float] = []

    async def renew(_task_id: str) -> bool:
        sent_at.append(asyncio.get_running_loop().time())
        if len(sent_at) > 2:
            raise RuntimeError("task state unavailable")
        return True

    end = AsyncMock()
    set_failed = AsyncMock(return_value=True)
    actor._task_state_manager.renew_worker_lease = SimpleNamespace(remote=renew)
    actor._task_state_manager.end_worker_lease = SimpleNamespace(remote=end)
    actor._tsm = SimpleNamespace(set_failed_if_not_cancelled=SimpleNamespace(remote=set_failed))

    with pytest.raises(WorkerLeaseLostError):
        await asyncio.wait_for(
            actor.process_file(task_id="t", path=str(tmp_path / "doc.txt"), metadata={"file_id": "f"}, partition="p"),
            timeout=5,
        )

    last_answered = sent_at[1]
    assert worker.cancelled_at is not None
    assert worker.cancelled_at < last_answered + ttl
    assert worker.calls == 0
    set_failed.assert_awaited_once()
    end.assert_awaited_once_with("t")


@pytest.mark.asyncio
async def test_a_lost_lease_of_a_replace_echoes_the_callers_own_metadata(monkeypatch, tmp_path) -> None:
    import services.workers.indexer_pool as module
    from services.workers.worker_lease import WorkerLeaseLostError

    _lease_timing(monkeypatch, interval=0.05, ttl=0.3)
    actor = _bare_worker_actor(save_uploaded_files=True, worker=_StartRecordingWorker())
    renewals = 0

    async def renew(_task_id: str) -> bool:
        nonlocal renewals
        renewals += 1
        if renewals > 2:
            raise RuntimeError("task state unavailable")
        return True

    actor._task_state_manager.renew_worker_lease = SimpleNamespace(remote=renew)
    actor._task_state_manager.end_worker_lease = SimpleNamespace(remote=AsyncMock())
    actor._tsm = SimpleNamespace(set_failed_if_not_cancelled=SimpleNamespace(remote=AsyncMock(return_value=True)))
    callback = AsyncMock()
    monkeypatch.setattr(module, "send_indexing_callback", callback)
    sent = {"file_id": "f"}

    with pytest.raises(WorkerLeaseLostError):
        await asyncio.wait_for(
            actor.process_file(
                task_id="t",
                path=str(tmp_path / "doc.txt"),
                metadata={**sent, "doc_rev": "3-abc"},
                partition="p",
                replace=True,
                callback_url="https://cozy.example.com/ai/index/status",
                callback_metadata=sent,
            ),
            timeout=5,
        )

    assert callback.await_args.args == ("https://cozy.example.com/ai/index/status", "p", "f", "error", sent)
    # The lease-loss report sends its own error: the one the dispatch kept goes.
    actor._catalog_store.job_repo.drop_ray_callback.assert_awaited_once_with("t")


@pytest.mark.asyncio
async def test_actor_reports_the_worker_returned_once_the_file_settles(monkeypatch, tmp_path) -> None:
    """Ending the lease settles an orphaned ref at once instead of after the TTL."""
    import services.workers.worker_lease as worker_lease

    monkeypatch.setattr(worker_lease, "WORKER_LEASE_RENEW_INTERVAL_SECONDS", 0.01)
    events: list[str] = []
    worker = _BlockingWorker()
    actor = _bare_worker_actor(save_uploaded_files=True, worker=worker)

    async def renew(_task_id: str) -> bool:
        events.append("renew")
        return True

    async def end(_task_id: str) -> None:
        events.append("end")

    actor._task_state_manager.renew_worker_lease = SimpleNamespace(remote=renew)
    actor._task_state_manager.end_worker_lease = SimpleNamespace(remote=end)

    processing = asyncio.create_task(
        actor.process_file(task_id="t", path=str(tmp_path / "doc.txt"), metadata={"file_id": "f"}, partition="p")
    )
    while "renew" not in events:
        await asyncio.sleep(0.01)
    worker.release.set()
    await processing

    assert events[0] == "renew"
    assert events[-1] == "end"
    assert events.count("end") == 1


@pytest.mark.asyncio
async def test_actor_stops_its_own_file_once_the_task_is_cancelled(monkeypatch, tmp_path) -> None:
    """ray.cancel cannot reach a worker whose ref lost its owner; the lease renewal is how it learns."""
    import services.workers.worker_lease as worker_lease

    monkeypatch.setattr(worker_lease, "WORKER_LEASE_RENEW_INTERVAL_SECONDS", 0.01)
    worker = _BlockingWorker()
    actor = _bare_worker_actor(save_uploaded_files=True, worker=worker)
    renew = AsyncMock(side_effect=[True, True, False])
    end = AsyncMock()
    actor._task_state_manager.renew_worker_lease = SimpleNamespace(remote=renew)
    actor._task_state_manager.end_worker_lease = SimpleNamespace(remote=end)

    processing = asyncio.create_task(
        actor.process_file(task_id="t", path=str(tmp_path / "doc.txt"), metadata={"file_id": "f"}, partition="p")
    )

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(processing, timeout=5)
    assert renew.await_count == 3
    assert worker.calls == 0
    end.assert_awaited_once_with("t")


@pytest.mark.asyncio
async def test_pool_registers_the_worker_actor_with_the_ref(monkeypatch) -> None:
    """The task state needs the worker actor to settle a task that is still queued when the pool dies."""
    import services.workers.worker_lease as worker_lease
    from services.workers.task_state import WORKER_ACTOR_ID_KEY, WORKER_RESTARTS_KEY

    monkeypatch.setattr(worker_lease, "read_worker_actor_state", lambda actor_id: (True, 3))
    loop = asyncio.get_running_loop()
    ref = loop.create_future()
    worker = SimpleNamespace(
        process_file=SimpleNamespace(remote=lambda **_kwargs: ref),
        _actor_id=SimpleNamespace(hex=lambda: "ab" * 16),
    )
    pool = _bare_pool([worker])

    assert await pool.submit(task_id="task-1", path="/tmp/doc.txt", metadata={}, partition="p") == [ref]

    pool._task_state_manager.set_object_ref.remote.assert_awaited_once_with(
        "task-1", {"ref": ref, WORKER_ACTOR_ID_KEY: "ab" * 16, WORKER_RESTARTS_KEY: 3}
    )
    await _settle_pool_release_tasks(pool, ref)


@pytest.mark.asyncio
async def test_pool_reads_the_worker_registration_off_the_event_loop(monkeypatch) -> None:
    """A slow GCS read must not stall other submissions; their slots are reserved meanwhile."""
    import threading

    import services.workers.worker_lease as worker_lease

    loop_thread = threading.get_ident()
    read_threads: list[int] = []
    first_read_started = threading.Event()
    release_first_read = threading.Event()

    def slow_read(actor_id: str) -> tuple[bool, int]:
        read_threads.append(threading.get_ident())
        if actor_id == "ab" * 16:
            first_read_started.set()
            release_first_read.wait(timeout=5)
        return True, 0

    monkeypatch.setattr(worker_lease, "read_worker_actor_state", slow_read)
    loop = asyncio.get_running_loop()
    refs = [loop.create_future(), loop.create_future()]
    workers = [
        SimpleNamespace(
            process_file=SimpleNamespace(remote=lambda _ref=ref, **_kwargs: _ref),
            _actor_id=SimpleNamespace(hex=lambda _hex=hex_id: _hex),
        )
        for ref, hex_id in zip(refs, ("ab" * 16, "cd" * 16))
    ]
    pool = _bare_pool(workers)

    first = asyncio.create_task(pool.submit(task_id="task-1", metadata={}, partition="p"))
    assert await asyncio.to_thread(first_read_started.wait, 5)
    # The loop is free while the first read blocks, and the first slot is taken.
    assert (await pool.status())["inflight_jobs"] == 1
    assert await pool.submit(task_id="task-2", metadata={}, partition="p") == [refs[1]]
    release_first_read.set()
    assert await first == [refs[0]]

    assert pool._inflight == [1, 1]
    assert loop_thread not in read_threads
    await _settle_pool_release_tasks(pool, *refs)


@pytest.mark.asyncio
async def test_pool_rolls_back_inflight_when_the_registration_read_raises(monkeypatch) -> None:
    import services.workers.worker_lease as worker_lease

    def failing_read(_actor_id: str) -> tuple[bool, int]:
        raise RuntimeError("gcs unavailable")

    monkeypatch.setattr(worker_lease, "read_worker_actor_state", failing_read)
    submitted = []
    worker = SimpleNamespace(
        process_file=SimpleNamespace(remote=lambda **kwargs: submitted.append(kwargs)),
        _actor_id=SimpleNamespace(hex=lambda: "ab" * 16),
    )
    pool = _bare_pool([worker])

    with pytest.raises(RuntimeError, match="gcs unavailable"):
        await pool.submit(task_id="a", metadata={}, partition="p")

    assert submitted == []
    assert pool._inflight == [0]
    pool._task_state_manager.finish_rejected_submission.remote.assert_awaited_once_with("a")


@pytest.mark.asyncio
async def test_pool_reads_the_worker_restart_count_before_it_submits(monkeypatch) -> None:
    """Read after, a restart that drops the task would count as its incarnation and hold its file for good."""
    import services.workers.worker_lease as worker_lease
    from services.workers.task_state import WORKER_RESTARTS_KEY

    restarts = [3]
    monkeypatch.setattr(worker_lease, "read_worker_actor_state", lambda actor_id: (True, restarts[0]))
    ref = asyncio.get_running_loop().create_future()

    def submit_then_restart(**_kwargs: Any) -> asyncio.Future[Any]:
        # The worker actor restarts right after the task is sent, dropping it.
        restarts[0] += 1
        return ref

    worker = SimpleNamespace(
        process_file=SimpleNamespace(remote=submit_then_restart),
        _actor_id=SimpleNamespace(hex=lambda: "ab" * 16),
    )
    pool = _bare_pool([worker])

    await pool.submit(task_id="task-1", path="/tmp/doc.txt", metadata={}, partition="p")

    (_task_id, registration), _ = pool._task_state_manager.set_object_ref.remote.await_args
    assert registration[WORKER_RESTARTS_KEY] == 3
    await _settle_pool_release_tasks(pool, ref)


def test_worker_registration_omits_the_restart_count_when_the_gcs_cannot_be_read(monkeypatch) -> None:
    import services.workers.worker_lease as worker_lease
    from services.workers.task_state import WORKER_ACTOR_ID_KEY

    monkeypatch.setattr(worker_lease, "read_worker_actor_state", lambda actor_id: None)
    worker = SimpleNamespace(_actor_id=SimpleNamespace(hex=lambda: "cd" * 16))

    assert worker_lease.worker_registration(worker) == {WORKER_ACTOR_ID_KEY: "cd" * 16}
    assert worker_lease.worker_registration(SimpleNamespace()) == {}


@pytest.mark.asyncio
async def test_worker_lease_warns_that_an_older_task_state_manager_needs_a_ray_restart() -> None:
    from services.workers.worker_lease import keep_worker_lease

    logger = MagicMock()
    started = asyncio.Event()

    await keep_worker_lease(SimpleNamespace(), "t", worker_task=MagicMock(), logger=logger, started=started)

    assert started.is_set()
    logger.warning.assert_called_once()
    assert "restart the Ray cluster" in logger.warning.call_args.args[0]


@pytest.mark.asyncio
async def test_failed_lease_renewal_log_names_the_exception_type() -> None:
    """TimeoutError() has an empty str(); without its type the warning ends in a bare colon (#1300)."""
    from services.workers.worker_lease import keep_worker_lease

    logger = MagicMock()
    task_state_manager = SimpleNamespace(
        renew_worker_lease=SimpleNamespace(remote=_renewals([TimeoutError()], then=False))
    )

    await keep_worker_lease(
        task_state_manager, "t", worker_task=MagicMock(), logger=logger, renew_interval=0.01, lease_ttl=5.0
    )

    failure = next(c.args[0] for c in logger.warning.call_args_list if "Failed to renew" in c.args[0])
    assert "TimeoutError" in failure


@pytest.mark.asyncio
async def test_failed_lease_end_log_names_the_exception_type() -> None:
    from services.workers.worker_lease import end_worker_lease

    logger = MagicMock()
    task_state_manager = SimpleNamespace(end_worker_lease=SimpleNamespace(remote=AsyncMock(side_effect=TimeoutError())))

    await end_worker_lease(task_state_manager, "t", logger=logger, timeout=1.0)

    logger.warning.assert_called_once()
    assert "TimeoutError" in logger.warning.call_args.args[0]


@pytest.mark.asyncio
async def test_actor_drops_a_task_whose_pickup_the_task_state_refuses(monkeypatch, tmp_path) -> None:
    """A queued orphan already settled by its worker actor's restart count must not index late."""
    import services.workers.worker_lease as worker_lease

    monkeypatch.setattr(worker_lease, "WORKER_LEASE_RENEW_INTERVAL_SECONDS", 0.01)
    worker = _RecordingWorker()
    actor = _bare_worker_actor(save_uploaded_files=True, worker=worker)
    renew = AsyncMock(return_value=False)
    end = AsyncMock()
    actor._task_state_manager.renew_worker_lease = SimpleNamespace(remote=renew)
    actor._task_state_manager.end_worker_lease = SimpleNamespace(remote=end)

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(
            actor.process_file(
                task_id="t",
                path=str(tmp_path / "doc.txt"),
                metadata={"file_id": "f", "content_sha256": "abc123", CONTENT_CLAIM_TOKEN_METADATA_KEY: "attempt-1"},
                partition="p",
            ),
            timeout=5,
        )

    assert worker.calls == 0
    renew.assert_awaited_once_with("t")
    actor._task_state_manager.get_object_ref.remote.assert_not_awaited()
    actor._catalog_store.document_repo.release_content_sha256_claim.assert_awaited_once_with(
        file_id="f", partition="p", content_sha256="abc123", claim_token="attempt-1"
    )
    end.assert_awaited_once_with("t")


@pytest.mark.asyncio
async def test_a_cancelling_renewal_during_cleanup_does_not_cut_it_short(monkeypatch, tmp_path) -> None:
    """Once the file settled, a late False must not cancel the claim release or skip ending the lease."""
    import services.workers.worker_lease as worker_lease

    monkeypatch.setattr(worker_lease, "WORKER_LEASE_RENEW_INTERVAL_SECONDS", 0.01)
    worker = _RecordingWorker()
    actor = _bare_worker_actor(save_uploaded_files=True, worker=worker)
    cleaning_up = asyncio.Event()
    released: list[str] = []

    async def renew(_task_id: str) -> bool:
        return not cleaning_up.is_set()

    async def release(**_kwargs) -> None:
        cleaning_up.set()
        await asyncio.sleep(0.1)
        released.append("claim")

    end = AsyncMock()
    actor._task_state_manager.renew_worker_lease = SimpleNamespace(remote=renew)
    actor._task_state_manager.end_worker_lease = SimpleNamespace(remote=end)
    actor._catalog_store.document_repo.release_content_sha256_claim = release

    result = await asyncio.wait_for(
        actor.process_file(
            task_id="t",
            path=str(tmp_path / "doc.txt"),
            metadata={"file_id": "f", "content_sha256": "abc123", CONTENT_CLAIM_TOKEN_METADATA_KEY: "attempt-1"},
            partition="p",
        ),
        timeout=5,
    )

    assert result == {"stored_count": 1, "stage": "stored"}
    assert released == ["claim"]
    end.assert_awaited_once_with("t")


def _fence_store() -> SimpleNamespace:
    return SimpleNamespace(
        file_fence_repo=SimpleNamespace(
            renew_all=AsyncMock(return_value=1),
            release=AsyncMock(return_value=True),
        ),
    )


@pytest.mark.asyncio
async def test_pool_renews_the_file_fence_until_the_task_settles_then_releases_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import services.workers.indexer_pool as module

    worker = _FakeWorker()
    pool = _bare_pool([worker])
    store = _fence_store()
    renewed = asyncio.Event()
    store.file_fence_repo.renew_all.side_effect = lambda *_args, **_kwargs: renewed.set() or 1
    pool._claim_store = store
    monkeypatch.setattr(module, "FILE_FENCE_RENEW_INTERVAL_SECONDS", 0.001)

    await pool.submit(
        task_id="task-1",
        partition="tenant-a",
        metadata={"file_id": "file-1"},
        fence_holder_id="task-1",
    )
    await asyncio.wait_for(renewed.wait(), timeout=1)
    await _settle_pool_release_tasks(pool, worker.futures[0])

    renewed_fences = store.file_fence_repo.renew_all.await_args.args[0]
    assert renewed_fences == [("tenant-a", "file-1", "task-1")]
    store.file_fence_repo.release.assert_awaited_once_with(partition="tenant-a", file_id="file-1", holder_id="task-1")
    assert pool._held_fences == {}


@pytest.mark.asyncio
async def test_pool_without_a_fence_holder_neither_renews_nor_releases() -> None:
    worker = _FakeWorker()
    pool = _bare_pool([worker])
    store = _fence_store()
    pool._claim_store = store

    await pool.submit(task_id="task-1", partition="tenant-a", metadata={"file_id": "file-1"})
    await _settle_pool_release_tasks(pool, worker.futures[0])

    assert pool._fence_renewal is None
    store.file_fence_repo.release.assert_not_awaited()


@pytest.mark.asyncio
async def test_pool_releases_the_file_fence_of_a_submission_it_refuses() -> None:
    worker = _FakeWorker()
    pool = _bare_pool([worker])
    store = _fence_store()
    pool._claim_store = store
    pool._accepting_tasks = False

    with pytest.raises(RuntimeError, match="draining"):
        await pool.submit(
            task_id="task-1",
            partition="tenant-a",
            metadata={"file_id": "file-1"},
            fence_holder_id="task-1",
        )

    store.file_fence_repo.release.assert_awaited_once_with(partition="tenant-a", file_id="file-1", holder_id="task-1")
    assert pool._held_fences == {}


@pytest.mark.asyncio
async def test_preflight_failure_frees_the_file_before_reporting_it(tmp_path, monkeypatch) -> None:
    """A client told the task failed may upload the file again at once (#1430)."""
    import services.workers.indexer_pool as module

    path = tmp_path / "doc.txt"
    path.write_bytes(b"x")
    worker = _RecordingWorker()
    actor = _bare_worker_actor(save_uploaded_files=True, worker=worker)
    actor._ensure_catalog = AsyncMock(side_effect=RuntimeError("postgres down"))
    actor._await_worker_ref_registration = AsyncMock(return_value=None)
    events: list[str] = []
    original_release = worker.release_file_fence

    async def release(**kwargs):
        events.append("released")
        await original_release(**kwargs)

    worker.release_file_fence = release

    async def mark_failed(*_args, **_kwargs):
        events.append("reported")
        return True

    monkeypatch.setattr(module, "retry_idempotent_ray_actor_method", mark_failed)
    monkeypatch.setattr(module, "send_indexing_callback", AsyncMock())

    with pytest.raises(RuntimeError, match="postgres down"):
        await actor.process_file(
            task_id="t", path=str(path), metadata={"file_id": "f"}, partition="p", fence_holder_id="t"
        )

    assert events[:2] == ["released", "reported"]
    assert worker.released == [{"partition": "p", "file_id": "f", "holder_id": "t"}]


# --- The services a file needs, checked before it is parsed ---------------------


def _runtime_with(vector_store: Any, pipeline: Any) -> Any:
    from services.workers.indexer_pool import IndexingRuntime

    runtime = object.__new__(IndexingRuntime)
    runtime._vector_store = vector_store
    runtime._pipeline = pipeline
    return runtime


class _Embedding:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.embedded: list[list[str]] = []

    async def embed(self, texts: list[str]) -> list[list[float]]:
        if self.error is not None:
            raise self.error
        self.embedded.append(texts)
        return [[1.0] for _ in texts]


def _pipeline_with(default: _Embedding, named: dict[str, _Embedding] | None = None) -> Any:
    from services.workers.pipeline_builder import build_indexing_pipeline

    return build_indexing_pipeline(
        parser=object(),
        chunker=object(),
        embedder=default,
        vector_store=object(),
        embedder_factory=(lambda name: (named or {})[name]) if named is not None else None,
    )


@pytest.mark.asyncio
async def test_the_check_embeds_through_the_files_own_embedder() -> None:
    default, named = _Embedding(), _Embedding()
    runtime = _runtime_with(SimpleNamespace(check_health=AsyncMock()), _pipeline_with(default, {"admin-e": named}))

    await runtime.check_dependencies(embedder_name="admin-e")

    runtime._vector_store.check_health.assert_awaited_once()
    assert named.embedded == [["health check"]] and default.embedded == []


@pytest.mark.asyncio
async def test_a_vector_store_that_does_not_answer_is_a_dependency_failure() -> None:
    from core.utils.exceptions import VDBConnectionError
    from core.utils.failure_kind import classify_failure

    embedding = _Embedding()
    runtime = _runtime_with(
        SimpleNamespace(check_health=AsyncMock(side_effect=OSError("connection refused"))), _pipeline_with(embedding)
    )

    with pytest.raises(VDBConnectionError) as raised:
        await runtime.check_dependencies(embedder_name=None)

    assert classify_failure(raised.value).kind == "dependency"
    assert embedding.embedded == []


@pytest.mark.asyncio
async def test_an_openrag_vector_store_error_keeps_its_own_class() -> None:
    from core.utils.exceptions import VDBSchemaMigrationRequiredError

    error = VDBSchemaMigrationRequiredError("old schema", collection_name="c", stored_version=1, expected_version=2)
    runtime = _runtime_with(SimpleNamespace(check_health=AsyncMock(side_effect=error)), _pipeline_with(_Embedding()))

    with pytest.raises(VDBSchemaMigrationRequiredError):
        await runtime.check_dependencies(embedder_name=None)


@pytest.mark.asyncio
async def test_an_embedder_that_is_down_raises_its_own_error() -> None:
    from core.utils.exceptions import EmbeddingConnectionError
    from core.utils.failure_kind import classify_failure

    runtime = _runtime_with(
        SimpleNamespace(check_health=AsyncMock()), _pipeline_with(_Embedding(EmbeddingConnectionError("refused")))
    )

    with pytest.raises(EmbeddingConnectionError) as raised:
        await runtime.check_dependencies(embedder_name=None)

    assert classify_failure(raised.value).kind == "dependency"


@pytest.mark.asyncio
@pytest.mark.parametrize(("holder", "expected"), [("t", True), ("delete-1", False), (None, False)])
async def test_holds_file_fence_compares_the_current_holder(holder, expected) -> None:
    current = None if holder is None else SimpleNamespace(holder_id=holder)
    fences = SimpleNamespace(get=AsyncMock(return_value=current))
    from services.workers.indexer_pool import IndexingRuntime

    worker = IndexingRuntime.__new__(IndexingRuntime)
    worker._catalog_store = SimpleNamespace(file_fence_repo=fences)

    assert await worker.holds_file_fence(partition="p", file_id="f1", holder_id="t") is expected


@pytest.mark.asyncio
async def test_holds_file_fence_without_fences_is_always_true() -> None:
    from services.workers.indexer_pool import IndexingRuntime

    worker = IndexingRuntime.__new__(IndexingRuntime)

    assert await worker.holds_file_fence(partition="p", file_id="f1", holder_id=None) is True


@pytest.mark.asyncio
@pytest.mark.parametrize("holder", ["job", "delete"])
async def test_queue_workspace_failure_checks_the_catalog_fence_without_an_actor(holder):
    from services.workers.indexer_pool import IndexingRuntime

    runtime = IndexingRuntime.__new__(IndexingRuntime)
    runtime._logger = MagicMock()
    runtime._catalog_store = SimpleNamespace(
        workspace_repo=SimpleNamespace(add_files_to_workspace=AsyncMock(return_value=["f"])),
        document_repo=SimpleNamespace(mark_file_independently_indexed=AsyncMock(return_value=False)),
        file_fence_repo=SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(holder_id=holder))),
    )
    attach = runtime.attach_to_workspaces(
        task_id="job", partition="p", file_id="f", workspace_ids=["ws"], fence_holder_id="job"
    )
    if holder == "job":
        with pytest.raises(RuntimeError, match="Cannot protect indexed file"):
            await attach
    else:
        await attach
        runtime._logger.bind.return_value.info.assert_called_once()


@pytest.mark.asyncio
async def test_a_queue_attachment_refused_as_stale_writes_nothing_more():
    """An attempt that no longer holds its job is refused in the insert (#1614 review): it must not go on to mark the
    file independently indexed either, which is a write of its own."""
    from core.utils.exceptions import FileFenceLostError
    from services.workers.indexer_pool import IndexingRuntime

    runtime = IndexingRuntime.__new__(IndexingRuntime)
    runtime._logger = MagicMock()
    add = AsyncMock(side_effect=FileFenceLostError("f", "p"))
    mark = AsyncMock(return_value=True)
    runtime._catalog_store = SimpleNamespace(
        workspace_repo=SimpleNamespace(add_files_to_workspace=add),
        document_repo=SimpleNamespace(mark_file_independently_indexed=mark),
    )

    with pytest.raises(FileFenceLostError):
        await runtime.attach_to_workspaces(
            task_id="job",
            partition="p",
            file_id="f",
            workspace_ids=["ws"],
            fence_holder_id="job",
            queue_attempt=(3, "me"),
        )

    add.assert_awaited_once_with("p", "ws", ["f"], queue_attempt=("job", 3, "me"))
    mark.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_ray_attachment_sends_no_queue_token():
    from services.workers.indexer_pool import IndexingRuntime

    runtime = IndexingRuntime.__new__(IndexingRuntime)
    runtime._logger = MagicMock()
    add = AsyncMock(return_value=[])
    finalize = AsyncMock()
    runtime._catalog_store = SimpleNamespace(
        workspace_repo=SimpleNamespace(add_files_to_workspace=add),
        document_repo=SimpleNamespace(finalize_file_workspace_ownership=finalize),
    )

    await runtime.attach_to_workspaces(
        task_id="t", partition="p", file_id="f", workspace_ids=["ws"], fence_holder_id=None
    )

    add.assert_awaited_once_with("p", "ws", ["f"])


@pytest.mark.asyncio
@pytest.mark.parametrize("inserted", [True, False], ids=["finalize", "protect"])
async def test_a_queue_attachment_writes_the_files_ownership_under_its_token(inserted):
    """The ownership write after the inserts carries the attempt's token too (#1614 review)."""
    from services.workers.indexer_pool import IndexingRuntime

    runtime = IndexingRuntime.__new__(IndexingRuntime)
    runtime._logger = MagicMock()
    finalize, mark = AsyncMock(return_value=True), AsyncMock(return_value=True)
    runtime._catalog_store = SimpleNamespace(
        workspace_repo=SimpleNamespace(add_files_to_workspace=AsyncMock(return_value=[] if inserted else ["f"])),
        document_repo=SimpleNamespace(finalize_file_workspace_ownership=finalize, mark_file_independently_indexed=mark),
    )

    await runtime.attach_to_workspaces(
        task_id="job", partition="p", file_id="f", workspace_ids=["ws"], fence_holder_id="job", queue_attempt=(3, "me")
    )

    if inserted:
        finalize.assert_awaited_once_with("f", "p", ["ws"], queue_attempt=("job", 3, "me"))
    else:
        mark.assert_awaited_once_with("f", "p", queue_attempt=("job", 3, "me"))
