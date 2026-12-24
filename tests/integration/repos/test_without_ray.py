"""The no-Ray acceptance test (#1602): with ``INDEXING_BACKEND=queue`` a deployment runs with Ray refusing to start.

The settings come from the environment, as in a deployment. The API runs its
real lifespan and container and is called over HTTP; the queue worker runs the
indexing runtime of ``python -m di.indexing_worker``, with the real text parser
and chunker, on its own container; the MCP server runs its real startup. Postgres
is real, the embedder answers over HTTP, and the vector store is a fake (the CI
stack job runs the same flow with Milvus and the real processes).

``ray.init``, which any use of an actor calls first when Ray is not running,
raises and is recorded: a call whose error is caught somewhere still fails the test.
"""

from __future__ import annotations

import contextlib
import functools
import importlib
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import core.config
import httpx
import pytest
import pytest_asyncio
from cryptography.fernet import Fernet
from services.inference import runtime as inference_runtime
from services.workers.stages.store import INDEXING_TASK_ID_METADATA_KEY

from .test_queue_worker import _heartbeat_opener, _running, _until, _Vectors

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="session")]

ADMIN_TOKEN = "or-admin-token-of-the-no-ray-test"
SCRAPE_TOKEN = "scrape-token-of-the-no-ray-test"
ADMIN = {"Authorization": f"Bearer {ADMIN_TOKEN}"}
PARTITION = "without-ray"
#: The modules that read the settings, or a flag, when they are imported.
_ENTRY_POINTS = ("api.runtime_flags", "api.main", "api.mcp.server")


class _EmbedderHandler(BaseHTTPRequestHandler):
    """An OpenAI-compatible embedder."""

    def do_GET(self) -> None:
        self._answer({"object": "list", "data": [{"id": "embedder", "object": "model"}]})

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        texts = [body["input"]] if isinstance(body["input"], str) else body["input"]
        data = [{"object": "embedding", "index": i, "embedding": [0.1, 0.2, 0.3]} for i in range(len(texts))]
        self._answer(
            {"object": "list", "data": data, "model": "embedder", "usage": {"prompt_tokens": 1, "total_tokens": 1}}
        )

    def _answer(self, body: dict) -> None:
        content = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def log_message(self, *_args) -> None:
        pass


class _StoredVectors(_Vectors):
    """The worker suite's fake, with what readiness and the real pipeline also call."""

    async def check_health(self) -> None:
        return None

    async def ensure_vector_field(self, field: str, dimension: int) -> bool:
        return False

    async def close(self) -> None:
        return None


@pytest.fixture
def embedder_url():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _EmbedderHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.fixture
def ray_calls(monkeypatch) -> list[str]:
    """Every attempt to start Ray, or to ask it for an actor, its resources or its store; each one raises.

    ``ray.init`` also catches what starts Ray by itself (``.remote()``, ``ray.get``). The others fail
    without calling it, so a caller that swallows the error would go unseen.
    """
    import ray
    import ray._private.state as ray_private_state
    import ray.experimental.internal_kv as ray_kv
    import ray.util.state as ray_state

    calls: list[str] = []

    def refuse(name: str):
        def call(*args, **_kwargs):
            calls.append(f"{name}{args}")
            raise AssertionError(f"{name} was called with INDEXING_BACKEND=queue")

        return call

    # Already started, Ray would answer calls that go through none of those below.
    assert not ray.is_initialized()
    for module, names in (
        (ray, ("init", "get_actor", "cluster_resources", "available_resources", "nodes")),
        (ray_state, ("list_actors",)),
        (ray_private_state, ("actors",)),
        (ray_kv, ("_internal_kv_get", "_internal_kv_put", "_internal_kv_del", "_internal_kv_list")),
    ):
        for name in names:
            monkeypatch.setattr(module, name, refuse(f"{module.__name__}.{name}"))
    return calls


@pytest_asyncio.fixture(loop_scope="session")
async def deployment(monkeypatch, postgres_store, test_rdb_config, embedder_url, ray_calls, tmp_path):
    """The environment of a queue deployment, with the entry points imported under it."""
    for name in ("RAY_ADDRESS", "ENABLE_RAY_SERVE", "BASE_URL", "VLM_BASE_URL", "AUTH_MODE", "SUPER_ADMIN_MODE"):
        monkeypatch.delenv(name, raising=False)
    for name, value in {
        "INDEXING_BACKEND": "queue",
        "FILE_FENCES": "postgres",
        "INDEXING_SECRETS_KEY": Fernet.generate_key().decode(),
        "AUDIOLOADER": "OpenAIAudioLoader",
        "POSTGRES_HOST": test_rdb_config.host,
        "POSTGRES_PORT": str(test_rdb_config.port),
        "POSTGRES_USER": test_rdb_config.user,
        "POSTGRES_PASSWORD": test_rdb_config.password,
        "POSTGRES_DATABASE": test_rdb_config.database,
        "POSTGRES_RUN_MIGRATIONS": "false",
        "EMBEDDER_BASE_URL": embedder_url,
        "EMBEDDER_MODEL_NAME": "embedder",
        "RERANKER_ENABLED": "false",
        "DATA_DIR": str(tmp_path / "data"),
        "AUTH_TOKEN": ADMIN_TOKEN,
        "METRICS_TOKEN": SCRAPE_TOKEN,
        "WITH_CHAINLIT_UI": "false",
    }.items():
        monkeypatch.setenv(name, value)
    # The settings are read once per process: these entry points read this environment,
    # and the settings other tests hold stay theirs.
    monkeypatch.setattr("core.config.get_settings", functools.lru_cache(core.config.get_settings.__wrapped__))
    # Seeding skips a type that has rows: without this, another suite's presets and
    # endpoints would stand in for the ones a new deployment gets.
    await postgres_store.pool.execute("DELETE FROM pipeline_presets")
    await postgres_store.pool.execute("DELETE FROM model_endpoints")

    vectors = _StoredVectors()
    monkeypatch.setattr("di.container.create_vector_store", lambda _settings: vectors)
    monkeypatch.setattr(inference_runtime, "_concurrency_limiter", None)
    with _entry_points_imported_again():
        yield vectors
    await postgres_store.pool.execute("DELETE FROM pipeline_presets")
    await postgres_store.pool.execute("DELETE FROM model_endpoints")


@contextlib.contextmanager
def _entry_points_imported_again():
    """Let the test import the entry points under its environment; other tests get theirs back."""
    import api

    kept = {name: sys.modules.pop(name) for name in _ENTRY_POINTS if name in sys.modules}
    try:
        yield
    finally:
        for name in _ENTRY_POINTS:
            sys.modules.pop(name, None)
            package, _, attribute = name.rpartition(".")
            parent = sys.modules.get(package, api)
            if name in kept:
                setattr(parent, attribute, kept[name])
            elif hasattr(parent, attribute):
                delattr(parent, attribute)
        sys.modules.update(kept)


@contextlib.asynccontextmanager
async def _api():
    main = importlib.import_module("api.main")
    transport = httpx.ASGITransport(app=main.app)
    async with main.lifespan(main.app), httpx.AsyncClient(transport=transport, base_url="http://openrag") as client:
        yield client


@contextlib.asynccontextmanager
async def _queue_worker(vectors, rdb):
    """The worker process's settings, container, runtime and loop, without its signals and exit."""
    from core.config import load_config
    from di.container import ServiceContainer
    from di.indexing_runtime import create_indexing_runtime
    from di.indexing_worker import check_settings, worker_settings
    from services.workers.indexing_worker import QueueWorker

    settings = worker_settings(load_config(overrides={}))  # its own, not the API's: another process
    check_settings(settings)
    container = ServiceContainer(settings, vector_store=vectors)
    try:
        await container.initialize_indexing_worker()
        worker = QueueWorker(
            runtime=create_indexing_runtime(container),
            job_repo=container.job_repo,
            document_repo=container.document_repo,
            vector_store=container.vector_store,
            lanes=["cpu"],
            concurrency=1,
            open_heartbeat_repository=_heartbeat_opener(rdb),
            poll_min_seconds=0.02,
            poll_max_seconds=0.1,
        )
        async with _running(worker):
            yield
    finally:
        await container.shutdown()


async def test_the_api_answers_and_a_worker_indexes_an_upload_with_ray_refused(deployment, test_rdb_config, ray_calls):
    vectors = deployment
    async with _api() as api:
        ready = await api.get("/ready")
        assert (ready.status_code, ready.json()["status"]) == (200, "ready"), ready.text
        assert ready.json()["checks"]["queue"] == "ok"
        assert "ray" not in ready.json()["checks"]

        actors = await api.get("/actors/", headers=ADMIN)
        assert (actors.status_code, actors.json()) == (200, {"actors": [], "complete": True, "backend": "queue"})
        restart = await api.post("/actors/TaskStateManager/restart", headers=ADMIN)
        assert restart.status_code == 409, restart.text

        created = await api.post(f"/partition/{PARTITION}", headers=ADMIN)
        assert created.status_code == 201, created.text
        upload = await api.post(
            f"/indexer/partition/{PARTITION}/file/note",
            headers=ADMIN,
            files={"file": ("note.txt", b"A note indexed without Ray.", "text/plain")},
            data={"metadata": "{}"},
        )
        assert upload.status_code == 201, upload.text
        task_url = upload.json()["task_status_url"]
        assert (await api.get(task_url, headers=ADMIN)).json()["task_state"] == "QUEUED"
        assert 'openrag_jobs_queued{lane="cpu"} 1.0' in await _scrape(api)

        async with _queue_worker(vectors, test_rdb_config):
            await _until(lambda: _settled(api, task_url), timeout=30)

        task = (await api.get(task_url, headers=ADMIN)).json()
        assert task["task_state"] == "COMPLETED", task
        files = (await api.get(f"/partition/{PARTITION}", headers=ADMIN)).json()["files"]
        assert len(files) == 1, files
        [chunk] = vectors.stored
        assert "A note indexed without Ray." in chunk.text
        assert chunk.metadata[INDEXING_TASK_ID_METADATA_KEY] == task_url.rpartition("/")[2]
        exposition = await _scrape(api)
        assert 'openrag_jobs_queued{lane="cpu"} 0.0' in exposition
        assert "openrag_ingest_tasks{" in exposition

        deleted = await api.delete(f"/indexer/partition/{PARTITION}/file/note", headers=ADMIN)
        assert deleted.status_code == 204, deleted.text
    assert ray_calls == []


async def test_the_mcp_server_answers_with_ray_refused(deployment, ray_calls):
    server = importlib.import_module("api.mcp.server")
    await server._startup()
    try:
        listed = await server._service().list_partitions(allowed_partitions=["all"])
    finally:
        await server._shutdown()

    assert "partitions" in listed
    assert ray_calls == []


async def _scrape(api: httpx.AsyncClient) -> str:
    response = await api.get("/metrics", headers={"Authorization": f"Bearer {SCRAPE_TOKEN}"})
    assert response.status_code == 200, response.text
    return response.text


async def _settled(api: httpx.AsyncClient, task_url: str) -> bool:
    return (await api.get(task_url, headers=ADMIN)).json()["task_state"] in {"COMPLETED", "FAILED", "CANCELLED"}
