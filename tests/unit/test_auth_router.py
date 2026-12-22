"""Transport tests for the thin OIDC auth router (Phase 8A.1).

Every OIDC business decision (PKCE/state generation, code exchange, user
lookup/provisioning, session creation, logout-URL construction, JWT
verification) now lives in :class:`services.orchestrators.auth_service.
AuthService` and is covered end-to-end by
``services/orchestrators/test_auth_service.py``.

This module only asserts what the router still owns: the ``AUTH_MODE``
gate, delegation to the injected service, cookie set/clear, and the
``OIDCFlowError`` → HTTP-response mapping. The service is stubbed via
``dependency_overrides`` so no container / Ray / IdP is needed.

The router transitively imports ``services.workers.bootstrap`` (Ray actors
at import time) through its dependency graph, so we stub that module in
``sys.modules`` before importing the router.
"""

from __future__ import annotations

import hashlib
import sys
import traceback
import types
from datetime import datetime
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

# ---------------------------------------------------------------------------
# Stub heavy dependencies BEFORE importing the router
# ---------------------------------------------------------------------------


_STUBBED_MODULES = ("core.utils.logging", "services.workers.bootstrap")


def _install_dependencies_stub() -> dict[str, types.ModuleType | None]:
    previous_modules = {name: sys.modules.get(name) for name in _STUBBED_MODULES}

    stub = types.ModuleType("services.workers.bootstrap")
    stub.actor_creation_map = {}
    stub.get_task_state_manager = lambda: None
    stub.get_serializer = lambda: None
    sys.modules["services.workers.bootstrap"] = stub

    def _logger():
        from loguru import logger

        return logger

    logger_stub = types.ModuleType("core.utils.logging")
    logger_stub.escape_markup = lambda s: s.replace("\\", "\\\\").replace("<", "\\<").replace(">", "\\>")
    logger_stub.mask_email = lambda email: (
        f"{email.partition('@')[0][0]}***@{email.partition('@')[2]}"
        if isinstance(email, str) and "@" in email and email.partition("@")[0]
        else "***"
    )
    logger_stub.hash_oidc_sub = lambda sub: hashlib.sha256(sub.encode("utf-8")).hexdigest()
    logger_stub.safe_exception_stack = lambda exc: [
        f"{Path(frame.filename).name}:{frame.name}:{frame.lineno}" for frame in traceback.extract_tb(exc.__traceback__)
    ]
    logger_stub.get_logger = _logger
    sys.modules["core.utils.logging"] = logger_stub
    return previous_modules


def _restore_dependencies_stub(previous_modules: dict[str, types.ModuleType | None]) -> None:
    for name, previous_module in previous_modules.items():
        if previous_module is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = previous_module


_PREVIOUS_MODULES = _install_dependencies_stub()

from api.routers.auth.oidc import router as auth_router  # noqa: E402
from core.auth.chainlit import (  # noqa: E402
    CHAINLIT_AUTH_COOKIE_NAME,
    CHAINLIT_IDP_LOGOUT_COOKIE_NAME,
    CHAINLIT_LOGOUT_COOKIE_NAME,
    CHAINLIT_LOGOUT_SIGNAL_HEADER,
    CHAINLIT_TOKEN_COOKIE_MAX_AGE_SECONDS,
    CHAINLIT_TOKEN_COOKIE_NAME,
    CHAINLIT_TOKEN_COOKIE_PATH,
)
from di.providers import get_auth_service  # noqa: E402
from services.orchestrators.auth_service import (  # noqa: E402
    SESSION_COOKIE_NAME,
    CallbackResult,
    LoginRedirect,
    OIDCFlowError,
)

_restore_dependencies_stub(_PREVIOUS_MODULES)

STATE_COOKIE_NAME = "openrag_oidc_state"


# ---------------------------------------------------------------------------
# Stub AuthService
# ---------------------------------------------------------------------------


class StubAuthService:
    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.login_result = LoginRedirect(
            authorization_url="https://idp.example.com/auth?response_type=code",
            state_cookie_name=STATE_COOKIE_NAME,
            state_cookie_value="state-val",
            state_cookie_max_age=600,
        )
        self.callback_result = CallbackResult(
            session_cookie_name=SESSION_COOKIE_NAME,
            session_cookie_value="sess-plain",
            session_cookie_max_age=300,
            next_url="/next",
        )
        self.logout_target: str | None = "https://idp.example.com/logout"
        self.raise_on: dict[str, OIDCFlowError] = {}

    async def start_oidc_login(self, next_url):
        self.calls.append(("start_oidc_login", next_url))
        if "login" in self.raise_on:
            raise self.raise_on["login"]
        return self.login_result

    async def handle_oidc_callback(self, *, code, state, state_cookie_raw):
        self.calls.append(("handle_oidc_callback", code, state, state_cookie_raw))
        if "callback" in self.raise_on:
            raise self.raise_on["callback"]
        return self.callback_result

    async def handle_backchannel_logout(self, logout_token):
        self.calls.append(("handle_backchannel_logout", logout_token))
        if "bcl" in self.raise_on:
            raise self.raise_on["bcl"]
        return 1

    async def logout(self, session_cookie_value):
        self.calls.append(("logout", session_cookie_value))
        return self.logout_target


def _set_cookies(response) -> list[str]:
    return [v for k, v in response.headers.multi_items() if k.lower() == "set-cookie"]


@pytest.fixture
def stub() -> StubAuthService:
    return StubAuthService()


@pytest.fixture
def client(stub: StubAuthService) -> TestClient:
    app = FastAPI()
    app.include_router(auth_router)
    app.dependency_overrides[get_auth_service] = lambda: stub
    return TestClient(app)


@pytest.fixture
def authenticated_client() -> TestClient:
    app = FastAPI()

    @app.middleware("http")
    async def bind_user(request, call_next):
        request.state.user = {"id": 7, "display_name": "Token User"}
        return await call_next(request)

    app.include_router(auth_router)
    return TestClient(app)


@pytest.fixture
def oidc_env(monkeypatch):
    monkeypatch.setenv("AUTH_MODE", "oidc")


@pytest.fixture
def token_env(monkeypatch):
    monkeypatch.setenv("AUTH_MODE", "token")


# ---------------------------------------------------------------------------
# AUTH_MODE gate — token mode must 400 *before* the service is resolved.
# Regression: previously these returned 503 because Depends(get_auth_service)
# resolved (and failed on a missing container) before the gate ran.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "path", "kwargs"),
    [
        ("get", "/auth/login", {}),
        ("get", "/auth/callback?code=x&state=y", {}),
        ("post", "/auth/backchannel-logout", {"data": {"logout_token": "x"}}),
        ("get", "/auth/logout", {}),
    ],
)
def test_routes_rejected_in_token_mode(token_env, method, path, kwargs):
    """No service override and no container — must still be a clean 400."""
    app = FastAPI()
    app.include_router(auth_router)
    c = TestClient(app)
    r = getattr(c, method)(path, follow_redirects=False, **kwargs)
    assert r.status_code == 400
    assert "AUTH_MODE" in r.json()["detail"]


# ---------------------------------------------------------------------------
# GET /auth/login
# ---------------------------------------------------------------------------


def test_login_redirects_and_sets_state_cookie(oidc_env, client, stub):
    r = client.get("/auth/login?next=/dashboard", follow_redirects=False)
    assert r.status_code == 302
    assert r.headers["location"] == stub.login_result.authorization_url
    assert stub.calls == [("start_oidc_login", "/dashboard")]
    assert any(STATE_COOKIE_NAME in c for c in _set_cookies(r))


def test_login_flow_error_maps_to_http(oidc_env, client, stub):
    stub.raise_on["login"] = OIDCFlowError("boom", status_code=502)
    r = client.get("/auth/login", follow_redirects=False)
    assert r.status_code == 502
    assert r.json()["detail"] == "boom"


# ---------------------------------------------------------------------------
# GET /auth/callback
# ---------------------------------------------------------------------------


def test_callback_success_sets_session_clears_state(oidc_env, client, stub):
    r = client.get(
        "/auth/callback?code=ac&state=st",
        cookies={STATE_COOKIE_NAME: "raw-state"},
        follow_redirects=False,
    )
    assert r.status_code == 302
    assert r.headers["location"] == "/next"
    assert stub.calls == [("handle_oidc_callback", "ac", "st", "raw-state")]
    cookies = _set_cookies(r)
    assert any(SESSION_COOKIE_NAME in c for c in cookies)
    # State cookie is cleared (deletion emits a Set-Cookie with Max-Age=0).
    assert any(STATE_COOKIE_NAME in c and ("Max-Age=0" in c or "expires=" in c.lower()) for c in cookies)


def test_callback_flow_error_returns_json_and_clears_state(oidc_env, client, stub):
    stub.raise_on["callback"] = OIDCFlowError("bad state", status_code=400)
    r = client.get("/auth/callback?code=c&state=s", follow_redirects=False)
    assert r.status_code == 400
    assert r.json()["detail"] == "bad state"
    assert any(STATE_COOKIE_NAME in c for c in _set_cookies(r))


def test_callback_refused_by_group_sync_sets_no_session_cookie(oidc_env, client, stub):
    stub.raise_on["callback"] = OIDCFlowError("OIDC group sync failed", status_code=503)
    r = client.get("/auth/callback?code=c&state=s", follow_redirects=False)
    assert r.status_code == 503
    assert r.json()["detail"] == "OIDC group sync failed"
    assert not any(SESSION_COOKIE_NAME in c for c in _set_cookies(r))


# ---------------------------------------------------------------------------
# POST /auth/backchannel-logout
# ---------------------------------------------------------------------------


def test_backchannel_logout_success(oidc_env, client, stub):
    r = client.post("/auth/backchannel-logout", data={"logout_token": "lt"})
    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-store"
    assert stub.calls == [("handle_backchannel_logout", "lt")]


def test_backchannel_logout_error_emits_invalid_request(oidc_env, client, stub):
    stub.raise_on["bcl"] = OIDCFlowError("nope", error_description="token expired")
    r = client.post("/auth/backchannel-logout", data={"logout_token": "lt"})
    assert r.status_code == 400
    body = r.json()
    assert body["error"] == "invalid_request"
    assert body["error_description"] == "token expired"
    assert r.headers["cache-control"] == "no-store"


# ---------------------------------------------------------------------------
# GET /auth/logout
# ---------------------------------------------------------------------------


def test_logout_redirects_to_idp_and_clears_session(oidc_env, client, stub):
    r = client.get(
        "/auth/logout",
        cookies={SESSION_COOKIE_NAME: "sess"},
        follow_redirects=False,
    )
    assert r.status_code == 302
    assert r.headers["location"] == stub.logout_target
    assert stub.calls == [("logout", "sess")]
    assert _cleared(r, SESSION_COOKIE_NAME)


def _cleared(response, name) -> bool:
    """Whether the response deletes the root-scoped cookie ``name``."""
    for cookie in _set_cookies(response):
        pair, *attributes = (part.strip() for part in cookie.split(";"))
        if pair.split("=", 1)[0] != name:
            continue
        parsed = {key.lower(): value for key, _, value in (attribute.partition("=") for attribute in attributes)}
        if parsed.get("max-age") == "0" and parsed.get("path") == "/":
            return True
    return False


def test_logout_after_chat_logout_reads_the_handoff_cookie_and_clears_it(oidc_env, client, stub):
    r = client.get(
        "/auth/logout",
        cookies={CHAINLIT_IDP_LOGOUT_COOKIE_NAME: "sess"},
        follow_redirects=False,
    )
    assert r.status_code == 302
    assert stub.calls == [("logout", "sess")]
    assert _cleared(r, CHAINLIT_IDP_LOGOUT_COOKIE_NAME)
    assert _cleared(r, SESSION_COOKIE_NAME)


def test_callback_clears_a_pending_chat_logout(oidc_env, client, stub):
    r = client.get(
        "/auth/callback?code=ac&state=st",
        cookies={STATE_COOKIE_NAME: "raw-state", CHAINLIT_IDP_LOGOUT_COOKIE_NAME: "old-session"},
        follow_redirects=False,
    )
    assert r.status_code == 302
    assert _cleared(r, CHAINLIT_IDP_LOGOUT_COOKIE_NAME)


def test_logout_without_idp_target_confirms_in_place(oidc_env, client, stub):
    stub.logout_target = None
    r = client.get("/auth/logout", follow_redirects=False)
    assert r.status_code == 200
    assert r.json()["detail"] == "Logged out"
    assert any(SESSION_COOKIE_NAME in c for c in _set_cookies(r))


@pytest.mark.parametrize("site", ["cross-site", "same-site"])
def test_logout_blocks_non_navigation_csrf_from_another_site(oidc_env, client, stub, site):
    # A forged <img>/fetch request is not a top-level navigation. same-site
    # too: a sibling subdomain gets the Lax session cookie sent with it.
    r = client.get(
        "/auth/logout",
        headers={"sec-fetch-site": site, "sec-fetch-mode": "no-cors"},
        cookies={SESSION_COOKIE_NAME: "sess"},
        follow_redirects=False,
    )
    assert r.status_code == 403
    assert stub.calls == []  # session never revoked


@pytest.mark.parametrize("site", ["cross-site", "same-site"])
def test_logout_allows_top_level_navigation_from_another_site(oidc_env, client, stub, site):
    # The IdP RP-initiated logout redirect is a genuine top-level navigation.
    r = client.get(
        "/auth/logout",
        headers={"sec-fetch-site": site, "sec-fetch-mode": "navigate"},
        cookies={SESSION_COOKIE_NAME: "sess"},
        follow_redirects=False,
    )
    assert r.status_code == 302
    assert stub.calls == [("logout", "sess")]


def test_chainlit_logout_signal_reports_and_clears_marker_cookie(client):
    client.cookies.set(CHAINLIT_LOGOUT_COOKIE_NAME, "1", path="/")

    r = client.get("/auth/chainlit-logout-signal", headers={CHAINLIT_LOGOUT_SIGNAL_HEADER: "1"})

    assert r.status_code == 200
    assert r.json() == {"logged_out": True}
    cookie = next(c for c in _set_cookies(r) if CHAINLIT_LOGOUT_COOKIE_NAME in c)
    assert "Max-Age=0" in cookie or "expires=" in cookie.lower()


def test_chainlit_logout_signal_is_false_without_marker_cookie(client):
    r = client.get("/auth/chainlit-logout-signal", headers={CHAINLIT_LOGOUT_SIGNAL_HEADER: "1"})

    assert r.status_code == 200
    assert r.json() == {"logged_out": False}


def test_chainlit_logout_signal_plain_get_does_not_clear_marker_cookie(client):
    client.cookies.set(CHAINLIT_LOGOUT_COOKIE_NAME, "1", path="/")

    r = client.get("/auth/chainlit-logout-signal")

    assert r.status_code == 200
    assert r.json() == {"logged_out": False}
    assert not any(CHAINLIT_LOGOUT_COOKIE_NAME in c and "Max-Age=0" in c for c in _set_cookies(r))


# ---------------------------------------------------------------------------
# POST /auth/chainlit-session
# ---------------------------------------------------------------------------


def test_chainlit_session_sets_short_lived_cookie_for_bearer(authenticated_client):
    authenticated_client.cookies.set(CHAINLIT_AUTH_COOKIE_NAME, "stale-chainlit-jwt", path="/")

    r = authenticated_client.post("/auth/chainlit-session", headers={"Authorization": "Bearer or-user-token"})

    assert r.status_code == 204
    cookies = _set_cookies(r)
    cookie = next(c for c in cookies if CHAINLIT_TOKEN_COOKIE_NAME in c)
    assert "or-user-token" in cookie
    assert "HttpOnly" in cookie
    assert f"Max-Age={CHAINLIT_TOKEN_COOKIE_MAX_AGE_SECONDS}" in cookie
    assert f"Path={CHAINLIT_TOKEN_COOKIE_PATH}" in cookie
    assert "SameSite=lax" in cookie
    stale_chainlit_cookie = next(c for c in cookies if CHAINLIT_AUTH_COOKIE_NAME in c and "Max-Age=0" in c)
    assert "Path=/" in stale_chainlit_cookie


def test_chainlit_session_allows_secure_cross_origin_handoff_cookie(authenticated_client):
    r = authenticated_client.post(
        "/auth/chainlit-session",
        headers={
            "Authorization": "Bearer or-user-token",
            "Host": "api.example.test",
            "Origin": "https://admin.example.test",
            "X-Forwarded-Proto": "https",
        },
    )

    assert r.status_code == 204
    cookie = next(c for c in _set_cookies(r) if CHAINLIT_TOKEN_COOKIE_NAME in c)
    assert "SameSite=none" in cookie
    assert "Secure" in cookie


def test_chainlit_session_clears_chunked_stale_chainlit_auth_cookie(authenticated_client):
    authenticated_client.cookies.set(f"{CHAINLIT_AUTH_COOKIE_NAME}_0", "stale-jwt-part-1", path="/")
    authenticated_client.cookies.set(f"{CHAINLIT_AUTH_COOKIE_NAME}_1", "stale-jwt-part-2", path="/")

    r = authenticated_client.post("/auth/chainlit-session", headers={"Authorization": "Bearer or-user-token"})

    assert r.status_code == 204
    cookies = _set_cookies(r)
    assert any(f"{CHAINLIT_AUTH_COOKIE_NAME}_0=" in c and "Max-Age=0" in c for c in cookies)
    assert any(f"{CHAINLIT_AUTH_COOKIE_NAME}_1=" in c and "Max-Age=0" in c for c in cookies)


def test_chainlit_session_is_noop_for_cookie_authenticated_user(authenticated_client):
    authenticated_client.cookies.set(CHAINLIT_AUTH_COOKIE_NAME, "stale-chainlit-jwt", path="/")

    r = authenticated_client.post("/auth/chainlit-session")

    assert r.status_code == 204
    assert not any(CHAINLIT_TOKEN_COOKIE_NAME in c for c in _set_cookies(r))
    assert any(CHAINLIT_AUTH_COOKIE_NAME in c and "Max-Age=0" in c for c in _set_cookies(r))


def test_chainlit_session_does_not_handoff_bearer_when_oidc_session_authenticated():
    app = FastAPI()

    @app.middleware("http")
    async def bind_oidc_user(request, call_next):
        request.state.user = {"id": 7, "display_name": "OIDC User"}
        request.state.oidc_session = {"id": 42, "user_id": 7}
        return await call_next(request)

    app.include_router(auth_router)
    c = TestClient(app)

    r = c.post("/auth/chainlit-session", headers={"Authorization": "Bearer stale-or-different-token"})

    assert r.status_code == 204
    assert not any(CHAINLIT_TOKEN_COOKIE_NAME in cookie for cookie in _set_cookies(r))


def test_clear_chainlit_session_deletes_handoff_cookie(authenticated_client):
    authenticated_client.cookies.set(CHAINLIT_AUTH_COOKIE_NAME, "stale-chainlit-jwt", path="/")

    r = authenticated_client.delete("/auth/chainlit-session")

    assert r.status_code == 204
    cookies = _set_cookies(r)
    cookie = next(c for c in cookies if CHAINLIT_TOKEN_COOKIE_NAME in c)
    assert f"Path={CHAINLIT_TOKEN_COOKIE_PATH}" in cookie
    assert "Max-Age=0" in cookie or "expires=" in cookie.lower()
    assert any(CHAINLIT_AUTH_COOKIE_NAME in c and "Max-Age=0" in c for c in cookies)


def test_me_returns_the_session_expiry_with_its_utc_offset():
    """Without the offset, a browser reads the stored UTC time as its own local time."""
    app = FastAPI()

    @app.middleware("http")
    async def bind_session(request, call_next):
        request.state.user = {"id": 7, "email": "alice@example.com"}
        request.state.oidc_session = {"id": 3, "session_expires_at": datetime(2026, 1, 1, 12, 0)}
        return await call_next(request)

    app.include_router(auth_router)

    response = TestClient(app).get("/auth/me")

    assert response.json()["session_expires_at"] == "2026-01-01T12:00:00+00:00"
