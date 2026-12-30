"""Tests for the MCP server entrypoint: auth context, middleware, tool wiring."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from api.mcp import auth_context as ac
from api.mcp import server
from core.utils.exceptions import ConfigError
from cryptography.fernet import Fernet
from starlette.requests import Request
from starlette.responses import Response

# ---------------------------------------------------------------------------
# auth_context
# ---------------------------------------------------------------------------


def test_auth_context_roundtrip():
    assert ac.get_user_id() is None
    assert ac.is_admin() is False
    assert ac.get_allowed_partitions() is None

    tokens = ac.set_auth_context(user_id=7, is_admin=True, allowed_partitions=["a"])
    assert ac.get_user_id() == 7
    assert ac.is_admin() is True
    assert ac.get_allowed_partitions() == ["a"]

    ac.reset_auth_context(tokens)
    assert ac.get_user_id() is None
    assert ac.is_admin() is False
    assert ac.get_allowed_partitions() is None


# ---------------------------------------------------------------------------
# Middleware fakes + helpers
# ---------------------------------------------------------------------------


class FakeAuthService:
    def __init__(self, *, user=None, by_token=None, partitions=None):
        self._user = user
        self._by_token = by_token
        self._partitions = partitions if partitions is not None else []

    async def get_user_for_request(self, user_id):
        return self._user

    async def get_user_by_token_for_request(self, token):
        return self._by_token

    async def list_user_partitions_for_request(self, user_id):
        return list(self._partitions)


def _install_container(monkeypatch, auth_service):
    monkeypatch.setattr(server, "_container", SimpleNamespace(auth_service=auth_service))


def _request(headers=None):
    raw = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    scope = {"type": "http", "method": "GET", "path": "/mcp", "headers": raw, "query_string": b""}
    return Request(scope)


async def _dispatch(monkeypatch, request):
    """Run the middleware and return (response, captured_context)."""
    captured: dict = {}

    async def call_next(_req):
        captured["user_id"] = ac.get_user_id()
        captured["is_admin"] = ac.is_admin()
        captured["allowed"] = ac.get_allowed_partitions()
        return Response("ok")

    mw = server.MCPAuthContextMiddleware(lambda scope, receive, send: None)
    response = await mw.dispatch(request, call_next)
    # context must be reset after dispatch regardless of outcome
    assert ac.get_user_id() is None
    assert ac.get_allowed_partitions() is None
    return response, captured


# ---------------------------------------------------------------------------
# Middleware behaviour
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_token_mode_missing_auth_token_fails_closed_without_allow_no_auth(monkeypatch):
    monkeypatch.setenv("AUTH_MODE", "token")
    monkeypatch.delenv("AUTH_TOKEN", raising=False)
    monkeypatch.delenv("ALLOW_NO_AUTH", raising=False)
    _install_container(monkeypatch, FakeAuthService(user={"id": 1, "is_admin": True}))

    response, captured = await _dispatch(monkeypatch, _request())

    assert response.status_code == 403
    assert captured == {}


@pytest.mark.asyncio
async def test_dev_mode_resolves_user_one_when_allow_no_auth_set(monkeypatch):
    monkeypatch.setenv("AUTH_MODE", "token")
    monkeypatch.delenv("AUTH_TOKEN", raising=False)
    monkeypatch.setenv("ALLOW_NO_AUTH", "true")
    monkeypatch.delenv("SUPER_ADMIN_MODE", raising=False)
    _install_container(
        monkeypatch,
        FakeAuthService(user={"id": 1, "is_admin": True}, partitions=[{"partition": "a"}, {"partition": "b"}]),
    )

    response, captured = await _dispatch(monkeypatch, _request())

    assert response.status_code == 200
    assert captured["user_id"] == 1
    # admin but SUPER_ADMIN_MODE off → explicit partition list, not wildcard
    assert captured["allowed"] == ["a", "b"]


@pytest.mark.asyncio
async def test_super_admin_gets_wildcard(monkeypatch):
    monkeypatch.setenv("AUTH_MODE", "token")
    monkeypatch.delenv("AUTH_TOKEN", raising=False)
    monkeypatch.setenv("ALLOW_NO_AUTH", "true")
    monkeypatch.setenv("SUPER_ADMIN_MODE", "true")
    _install_container(monkeypatch, FakeAuthService(user={"id": 1, "is_admin": True}, partitions=[{"partition": "a"}]))

    _, captured = await _dispatch(monkeypatch, _request())

    assert captured["is_admin"] is True
    assert captured["allowed"] == ["all"]


@pytest.mark.asyncio
async def test_token_mode_missing_token_403(monkeypatch):
    monkeypatch.setenv("AUTH_TOKEN", "secret")
    _install_container(monkeypatch, FakeAuthService())

    response, captured = await _dispatch(monkeypatch, _request())

    assert response.status_code == 403
    assert captured == {}  # call_next never ran


@pytest.mark.asyncio
async def test_token_mode_invalid_token_403(monkeypatch):
    monkeypatch.setenv("AUTH_TOKEN", "secret")
    _install_container(monkeypatch, FakeAuthService(by_token=None))

    response, _ = await _dispatch(monkeypatch, _request(headers={"authorization": "Bearer nope"}))

    assert response.status_code == 403


@pytest.mark.asyncio
async def test_oidc_mode_no_token_is_not_dev_bypassed(monkeypatch):
    # H1 regression: AUTH_MODE=oidc with AUTH_TOKEN unset must NOT fall into the
    # user-1 admin dev bypass — a missing bearer is rejected.
    monkeypatch.setenv("AUTH_MODE", "oidc")
    monkeypatch.delenv("AUTH_TOKEN", raising=False)
    _install_container(monkeypatch, FakeAuthService(user={"id": 1, "is_admin": True}))

    response, captured = await _dispatch(monkeypatch, _request())

    assert response.status_code == 403
    assert captured == {}  # never reached the tool as admin


@pytest.mark.asyncio
async def test_oidc_mode_valid_bearer_sets_context(monkeypatch):
    monkeypatch.setenv("AUTH_MODE", "oidc")
    monkeypatch.delenv("AUTH_TOKEN", raising=False)
    monkeypatch.delenv("SUPER_ADMIN_MODE", raising=False)
    _install_container(
        monkeypatch,
        FakeAuthService(by_token={"id": 8, "is_admin": False}, partitions=[{"partition": "p"}]),
    )

    response, captured = await _dispatch(monkeypatch, _request(headers={"authorization": "Bearer good"}))

    assert response.status_code == 200
    assert captured["user_id"] == 8
    assert captured["allowed"] == ["p"]


@pytest.mark.asyncio
async def test_token_mode_valid_token_sets_context(monkeypatch):
    monkeypatch.setenv("AUTH_TOKEN", "secret")
    monkeypatch.delenv("SUPER_ADMIN_MODE", raising=False)
    _install_container(
        monkeypatch,
        FakeAuthService(by_token={"id": 42, "is_admin": False}, partitions=[{"partition": "team"}]),
    )

    response, captured = await _dispatch(monkeypatch, _request(headers={"authorization": "Bearer good"}))

    assert response.status_code == 200
    assert captured["user_id"] == 42
    assert captured["is_admin"] is False
    assert captured["allowed"] == ["team"]


# ---------------------------------------------------------------------------
# Failed authentication, counted per address as on the API
# ---------------------------------------------------------------------------

_GENERATED_TOKEN = "or-" + "0" * 32


class _LookupService(FakeAuthService):
    """Knows the ``valid`` tokens; records each lookup, and holds it while ``release`` is clear."""

    def __init__(self, valid=(), *, held=False):
        super().__init__(partitions=[{"partition": "p"}])
        self._valid = set(valid)
        self.looked_up: list[str] = []
        self.release = asyncio.Event()
        if not held:
            self.release.set()

    async def get_user_by_token_for_request(self, token):
        self.looked_up.append(token)
        await self.release.wait()
        return {"id": 5, "is_admin": False} if token in self._valid else None


def _limited(monkeypatch, auth_service, limit="2/minute"):
    monkeypatch.setenv("AUTH_MODE", "token")
    monkeypatch.setenv("AUTH_TOKEN", "secret")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", limit)
    monkeypatch.delenv("SUPER_ADMIN_MODE", raising=False)
    _install_container(monkeypatch, auth_service)
    return server.MCPAuthContextMiddleware(lambda scope, receive, send: None)


def _bearer(token, host="203.0.113.7"):
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/mcp",
        "headers": [(b"authorization", f"Bearer {token}".encode())],
        "query_string": b"",
        "client": (host, 50000),
    }
    return Request(scope)


async def _ok(_request):
    return Response("ok")


@pytest.mark.asyncio
async def test_failed_tokens_past_the_limit_are_locked_out(monkeypatch):
    svc = _LookupService(valid={"hand-chosen"})
    mw = _limited(monkeypatch, svc)

    statuses = [(await mw.dispatch(_bearer(f"guess-{index}"), _ok)).status_code for index in range(3)]
    valid = await mw.dispatch(_bearer("hand-chosen"), _ok)
    elsewhere = await mw.dispatch(_bearer("hand-chosen", host="198.51.100.9"), _ok)

    assert statuses == [403, 403, 429]
    assert valid.status_code == 429
    assert int(valid.headers["Retry-After"]) > 1
    assert svc.looked_up == ["guess-0", "guess-1", "hand-chosen"]
    assert elsewhere.status_code == 200


@pytest.mark.asyncio
async def test_an_empty_bearer_is_a_missing_token(monkeypatch):
    svc = _LookupService()
    mw = _limited(monkeypatch, svc)

    response = await mw.dispatch(_bearer(""), _ok)

    assert response.status_code == 403
    assert response.body == b'{"detail":"Missing token"}'
    assert svc.looked_up == []


@pytest.mark.asyncio
async def test_in_oidc_mode_a_bearer_is_a_user_token_never_a_session(monkeypatch):
    svc = _LookupService()
    mw = _limited(monkeypatch, svc)
    monkeypatch.setenv("AUTH_MODE", "oidc")
    session_shaped = "A" * 43

    response = await mw.dispatch(_bearer(session_shaped), _ok)

    assert response.status_code == 403
    assert response.body == b'{"detail":"Invalid token"}'
    assert svc.looked_up == [session_shaped]


def test_the_mcp_server_trusts_forwarded_headers_from_the_configured_proxies(monkeypatch):
    import uvicorn

    calls: list[dict] = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: calls.append(kwargs))
    monkeypatch.setattr(server, "create_mcp_http_app", lambda: "app")
    monkeypatch.setenv("UVICORN_FORWARDED_ALLOW_IPS", "127.0.0.1,10.0.0.5")

    server.main()

    assert calls[0]["proxy_headers"] is True
    assert calls[0]["forwarded_allow_ips"] == "127.0.0.1,10.0.0.5"


@pytest.mark.parametrize("value", ["", None])
def test_the_mcp_server_trusts_loopback_when_the_proxies_are_blank_or_unset(monkeypatch, value):
    import uvicorn

    calls: list[dict] = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: calls.append(kwargs))
    monkeypatch.setattr(server, "create_mcp_http_app", lambda: "app")
    if value is None:
        monkeypatch.delenv("UVICORN_FORWARDED_ALLOW_IPS", raising=False)
    else:
        monkeypatch.setenv("UVICORN_FORWARDED_ALLOW_IPS", value)

    server.main()

    assert calls[0]["forwarded_allow_ips"] == "127.0.0.1"


@pytest.mark.asyncio
async def test_a_retried_token_counts_once(monkeypatch):
    svc = _LookupService()
    mw = _limited(monkeypatch, svc)

    statuses = [(await mw.dispatch(_bearer("stale"), _ok)).status_code for _ in range(5)]

    assert statuses == [403] * 5
    assert svc.looked_up == ["stale"]


@pytest.mark.asyncio
async def test_a_generated_token_is_still_checked_during_a_lockout(monkeypatch):
    svc = _LookupService(valid={_GENERATED_TOKEN})
    mw = _limited(monkeypatch, svc)
    for index in range(3):
        await mw.dispatch(_bearer(f"guess-{index}"), _ok)
    seen: dict = {}

    async def call_next(_request):
        seen["user_id"] = ac.get_user_id()
        seen["allowed"] = ac.get_allowed_partitions()
        return Response("ok")

    response = await mw.dispatch(_bearer(_GENERATED_TOKEN), call_next)

    assert response.status_code == 200
    assert seen == {"user_id": 5, "allowed": ["p"]}


@pytest.mark.asyncio
async def test_tokens_sent_at_once_dont_check_more_than_the_limit(monkeypatch):
    svc = _LookupService(held=True)
    mw = _limited(monkeypatch, svc)

    requests = [asyncio.ensure_future(mw.dispatch(_bearer(f"guess-{index}"), _ok)) for index in range(10)]
    await asyncio.sleep(0)
    assert len(svc.looked_up) == 2
    svc.release.set()
    statuses = sorted(response.status_code for response in await asyncio.gather(*requests))

    assert len(svc.looked_up) == 2
    assert statuses == [403, 403] + [429] * 8
    assert mw._auth_failure_limiter._checks == {}


@pytest.mark.asyncio
async def test_a_lookup_that_errors_isnt_counted(monkeypatch):
    class _Failing(_LookupService):
        async def get_user_by_token_for_request(self, token):
            self.looked_up.append(token)
            raise ConnectionError("database down")

    svc = _Failing()
    mw = _limited(monkeypatch, svc, limit="1/minute")

    statuses = [(await mw.dispatch(_bearer(f"token-{index}"), _ok)).status_code for index in range(3)]

    assert statuses == [500, 500, 500]
    assert svc.looked_up == ["token-0", "token-1", "token-2"]
    assert mw._auth_failure_limiter._checks == {}


@pytest.mark.asyncio
async def test_before_the_container_is_up_a_request_is_unavailable(monkeypatch):
    mw = _limited(monkeypatch, None)
    monkeypatch.setattr(server, "_container", None)

    response = await mw.dispatch(_bearer("anything"), _ok)

    assert response.status_code == 503


# ---------------------------------------------------------------------------
# Tool → service wiring
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_search_tool_forwards_auth_context(monkeypatch):
    calls: dict = {}

    async def search_documents(**kwargs):
        calls.update(kwargs)
        return {"ok": True}

    fake_mcp = SimpleNamespace(search_documents=search_documents)
    monkeypatch.setattr(server, "_container", SimpleNamespace(mcp_service=fake_mcp))

    tokens = ac.set_auth_context(user_id=3, is_admin=False, allowed_partitions=["a"])
    try:
        out = await server.search_documents(query="hi", top_k=4)
    finally:
        ac.reset_auth_context(tokens)

    assert out == {"ok": True}
    assert calls["query"] == "hi"
    assert calls["top_k"] == 4
    assert calls["allowed_partitions"] == ["a"]


@pytest.mark.asyncio
async def test_delete_tool_forwards_user_id(monkeypatch):
    calls: dict = {}

    async def delete_file(**kwargs):
        calls.update(kwargs)
        return {"ok": True}

    monkeypatch.setattr(server, "_container", SimpleNamespace(mcp_service=SimpleNamespace(delete_file=delete_file)))

    tokens = ac.set_auth_context(user_id=9, is_admin=False, allowed_partitions=["p"])
    try:
        await server.delete_file(partition="p", file_id="f")
    finally:
        ac.reset_auth_context(tokens)

    assert calls["user_id"] == 9
    assert calls["partition"] == "p"
    assert calls["allowed_partitions"] == ["p"]


def test_require_container_raises_when_unset(monkeypatch):
    monkeypatch.setattr(server, "_container", None)
    with pytest.raises(RuntimeError):
        server._require_container()


@pytest.mark.asyncio
async def test_startup_shuts_down_container_when_initialize_fails(monkeypatch):
    calls: list[str] = []

    class FailingContainer:
        async def initialize(self):
            calls.append("initialize")
            raise RuntimeError("init failed")

        async def shutdown(self):
            calls.append("shutdown")

    monkeypatch.setattr(server.ray, "is_initialized", lambda: True)
    monkeypatch.setattr(
        server,
        "ensure_worker_bootstrap",
        lambda settings: calls.append("bootstrap") if settings is server.config else None,
    )
    monkeypatch.setattr(server, "ServiceContainer", lambda _config: FailingContainer())
    monkeypatch.setattr(server, "_container", None)

    with pytest.raises(RuntimeError, match="init failed"):
        await server._startup()

    assert calls == ["bootstrap", "initialize", "shutdown"]
    assert server._container is None


def _audio_through_an_endpoint(settings, backend: str):
    """The queue backend refuses the local Whisper loader, which transcribes on Ray."""
    file_loaders = settings.loader.file_loaders
    if backend != "queue":
        return file_loaders
    local = {ext for ext, loader in file_loaders.model_dump().items() if loader == "LocalWhisperLoader"}
    return file_loaders.model_copy(update=dict.fromkeys(local, "OpenAIAudioLoader"))


def _mcp_startup(monkeypatch, backend: str) -> list[str]:
    """Run with *backend*; Ray and the worker bootstrap record a call, and fail if they are not expected."""
    calls: list[str] = []

    class Container:
        async def initialize(self):
            calls.append("container")

        async def shutdown(self):
            calls.append("shutdown")

    # Ray Serve off, whatever the environment sets.
    fences = "postgres" if backend == "queue" else server.config.loader.file_fences
    loader = server.config.loader.model_copy(
        update={
            "indexing_backend": backend,
            "file_fences": fences,
            "file_loaders": _audio_through_an_endpoint(server.config, backend),
        }
    )
    ray_settings = server.config.ray.model_copy(
        update={"serve": server.config.ray.serve.model_copy(update={"enable": False})}
    )
    monkeypatch.setattr(server, "config", server.config.model_copy(update={"loader": loader, "ray": ray_settings}))
    monkeypatch.setattr(server.ray, "is_initialized", lambda: False)
    monkeypatch.setattr(server.ray, "init", lambda *args, **kwargs: calls.append("ray.init"))
    monkeypatch.setattr(server, "ensure_worker_bootstrap", lambda settings: calls.append("worker bootstrap"))

    def build_container(_config):
        from services.inference import runtime

        # Whether the services the container builds find a concurrency limiter.
        calls.append("container built with a limiter" if runtime.concurrency_limiter() else "container built")
        return Container()

    monkeypatch.setattr(server, "ServiceContainer", build_container)
    monkeypatch.setattr(server, "_container", None)
    monkeypatch.delenv("RAY_ADDRESS", raising=False)
    monkeypatch.setenv("INDEXING_SECRETS_KEY", Fernet.generate_key().decode())
    return calls


@pytest.mark.asyncio
async def test_the_queue_backend_starts_the_mcp_server_without_ray(monkeypatch):
    calls = _mcp_startup(monkeypatch, "queue")

    await server._startup()

    assert calls == ["container built with a limiter", "container"]
    assert server._container is not None


@pytest.mark.asyncio
async def test_the_ray_backend_starts_ray_for_the_mcp_server(monkeypatch):
    calls = _mcp_startup(monkeypatch, "ray")
    monkeypatch.setenv("RAY_ADDRESS", "ray://head:10001")

    await server._startup()

    assert calls == ["ray.init", "worker bootstrap", "container built", "container"]


@pytest.mark.asyncio
@pytest.mark.parametrize("address", [None, "", "   ", "local", " local ", "LOCAL"])
async def test_mcp_refuses_an_embedded_cluster_before_starting_anything(monkeypatch, address):
    calls = _mcp_startup(monkeypatch, "ray")
    if address is not None:
        monkeypatch.setenv("RAY_ADDRESS", address)

    with pytest.raises(ConfigError, match="RAY_ADDRESS") as exc:
        await server._startup()

    assert exc.value.code == "MCP_RAY_ADDRESS_REQUIRED"
    assert calls == []
    assert server._container is None


@pytest.mark.asyncio
async def test_mcp_does_not_bootstrap_workers_when_auto_discovery_fails(monkeypatch):
    calls = _mcp_startup(monkeypatch, "ray")
    monkeypatch.setenv("RAY_ADDRESS", "auto")

    def no_cluster(*, address, ignore_reinit_error):
        assert address == "auto"
        calls.append("ray.init")
        raise ConnectionError("No running Ray instance")

    monkeypatch.setattr(server.ray, "init", no_cluster)
    with pytest.raises(ConnectionError, match="No running Ray instance"):
        await server._startup()

    assert calls == ["ray.init"]
    assert server._container is None


@pytest.mark.asyncio
async def test_mcp_rejects_ray_address_on_the_queue_backend(monkeypatch):
    calls = _mcp_startup(monkeypatch, "queue")
    monkeypatch.setenv("RAY_ADDRESS", "auto")

    with pytest.raises(ConfigError, match="RAY_ADDRESS") as exc:
        await server._startup()

    assert exc.value.code == "INDEXING_BACKEND_CONFLICT"
    assert calls == []
    assert server._container is None


@pytest.mark.asyncio
async def test_a_refused_configuration_stops_the_mcp_server_before_anything_starts(monkeypatch):
    calls = _mcp_startup(monkeypatch, "queue")
    monkeypatch.delenv("INDEXING_SECRETS_KEY")

    with pytest.raises(ConfigError, match="INDEXING_SECRETS_KEY"):
        await server._startup()

    assert calls == []


def _ray_init_calls(monkeypatch, *, initialized: bool, address: str | None) -> list[dict]:
    calls: list[dict] = []
    monkeypatch.setattr(server.ray, "is_initialized", lambda: initialized)
    monkeypatch.setattr(server.ray, "init", lambda **kwargs: calls.append(kwargs))
    monkeypatch.delenv("RAY_DASHBOARD_HOST", raising=False)
    if address is None:
        monkeypatch.delenv("RAY_ADDRESS", raising=False)
    else:
        monkeypatch.setenv("RAY_ADDRESS", address)
    return calls


@pytest.mark.parametrize("address", ["ray://head:10001", "auto"])
def test_the_mcp_server_joins_the_cluster_ray_address_names(monkeypatch, address):
    calls = _ray_init_calls(monkeypatch, initialized=False, address=f"  {address}  ")

    server._start_ray()

    assert calls == [{"address": address, "ignore_reinit_error": True}]


@pytest.mark.parametrize("address", [None, "ray://head:10001"], ids=["unset", "configured"])
def test_the_mcp_server_leaves_a_running_ray_alone(monkeypatch, address):
    calls = _ray_init_calls(monkeypatch, initialized=True, address=address)

    server._start_ray()

    assert calls == []
