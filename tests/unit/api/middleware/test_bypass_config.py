"""Tests for the AuthBypassConfig plumbing in api.middleware.auth.

Defaults preserve the legacy module-level frozensets; passing a custom
:class:`AuthBypassConfig` to :class:`AuthMiddleware` (or the helper
functions) overrides the bypass policy at construction time. This is
the contract that satisfies the Phase 10C "config-driven bypass paths"
requirement.
"""

from __future__ import annotations

import asyncio

import api.middleware.auth as auth_module
import pytest
from api.middleware.auth import (
    SESSION_COOKIE_NAME,
    AuthFailureRateLimiter,
    AuthMiddleware,
    is_bypass_path,
    is_ui_path,
)
from core.auth.chainlit import CHAINLIT_IDP_LOGOUT_COOKIE_NAME, CHAINLIT_TOKEN_COOKIE_NAME
from core.config.auth import (
    DEFAULT_API_PREFIXES,
    DEFAULT_BYPASS_PATHS,
    DEFAULT_UI_PATH_PREFIXES,
    AuthBypassConfig,
)
from fastapi import FastAPI, Request
from starlette.responses import Response

_GENERATED_TOKEN = "or-" + "0123456789abcdef" * 2

# ---------------------------------------------------------------------------
# Defaults match the legacy hardcoded sets
# ---------------------------------------------------------------------------


def test_default_bypass_paths_match_legacy_set() -> None:
    """The Phase 10C move must be behaviour-preserving. ``/docs``,
    ``/health_check``, ``/auth/callback`` etc. were hardcoded in the
    legacy module-level frozenset; AuthBypassConfig() reproduces that
    exact list."""
    expected = {
        "/docs",
        "/openapi.json",
        "/redoc",
        "/health_check",
        "/ready",
        "/version",
        "/auth/login",
        "/auth/callback",
        "/auth/backchannel-logout",
        "/auth/logout",
        "/auth/chainlit-logout-signal",
        "/metrics",
    }
    assert set(DEFAULT_BYPASS_PATHS) == expected
    assert set(AuthBypassConfig().bypass_paths) == expected


def test_metrics_is_bypassed_by_default() -> None:
    """Prometheus scrapes ``/metrics`` without a user token: the route enforces
    its own optional ``METRICS_TOKEN`` (see api.routers.admin.monitoring), so
    the middleware must not demand a bearer first."""
    assert is_bypass_path("/metrics")


def test_metrics_is_not_login_gated_under_oidc() -> None:
    """A scraper can't follow an IdP redirect; ``/metrics`` stays out of the
    oidc-gated subset."""
    assert "/metrics" not in AuthBypassConfig().oidc_gated_paths


def test_default_api_prefixes_match_legacy_set() -> None:
    expected = {
        "/v1/",
        "/indexer/",
        "/search/",
        "/users/",
        "/partition/",
        "/workspaces/",
        "/queue/",
        "/extract/",
        "/actors/",
        "/monitoring/",
        "/tools/",
    }
    assert set(DEFAULT_API_PREFIXES) == expected
    assert set(AuthBypassConfig().api_prefixes) == expected


def test_default_ui_path_prefixes_match_legacy_set() -> None:
    assert set(DEFAULT_UI_PATH_PREFIXES) == {"/static"}
    assert set(AuthBypassConfig().ui_path_prefixes) == {"/static"}


# ---------------------------------------------------------------------------
# Module-level helpers fall back to defaults when no config passed
# ---------------------------------------------------------------------------


def test_is_bypass_path_default_matches_legacy_behaviour() -> None:
    """Legacy 30+ tests in components/auth/test_middleware.py call
    ``is_bypass_path(path)`` without a config kwarg — the default
    must still mirror the original frozenset for those to pass."""
    assert is_bypass_path("/docs") is True
    assert is_bypass_path("/health_check") is True
    assert is_bypass_path("/chainlit") is True
    assert is_bypass_path("/chainlit/sub") is True
    assert is_bypass_path("/v1/chat/completions") is False
    # #359 regression: only the actual /chainlit subtree bypasses.
    assert is_bypass_path("/chainlitevil") is False


def test_is_ui_path_default_matches_legacy_behaviour() -> None:
    assert is_ui_path("/") is True
    assert is_ui_path("/static/file.pdf") is True
    assert is_ui_path("/v1/chat/completions") is False
    assert is_ui_path("/indexer/foo") is False


# ---------------------------------------------------------------------------
# Custom config overrides the policy
# ---------------------------------------------------------------------------


def test_custom_bypass_paths_take_effect() -> None:
    """An :class:`AuthBypassConfig` with a tighter list narrows the
    bypass set — useful when an operator wants ``/docs`` gated behind
    auth."""
    cfg = AuthBypassConfig(bypass_paths=("/version",))
    assert is_bypass_path("/version", bypass_config=cfg) is True
    # /docs is bypassed by default but not under the tightened config.
    assert is_bypass_path("/docs", bypass_config=cfg) is False
    # Chainlit subtree is hardcoded in addition to the configured list —
    # this is intentional (chainlit handles its own header-auth).
    assert is_bypass_path("/chainlit", bypass_config=cfg) is True


def test_custom_api_prefixes_change_ui_classification() -> None:
    """Adding a new prefix to ``api_prefixes`` reclassifies that
    subtree as API (no /auth/login redirect) — what an operator
    would do when mounting a new programmatic router."""
    cfg = AuthBypassConfig(api_prefixes=DEFAULT_API_PREFIXES + ("/admin-api/",))
    assert is_ui_path("/admin-api/things", bypass_config=cfg) is False
    # Without the override the helper has no opinion and falls back to
    # the default UI prefixes (which don't include /admin-api/).
    assert is_ui_path("/admin-api/things") is False


def test_custom_ui_path_prefixes_widen_redirect_set() -> None:
    """Adding ``/portal`` to ``ui_path_prefixes`` makes unauthenticated
    /portal/* requests in oidc mode redirect to /auth/login instead of
    returning JSON 401."""
    cfg = AuthBypassConfig(ui_path_prefixes=("/static", "/portal"))
    assert is_ui_path("/portal/dashboard", bypass_config=cfg) is True
    assert is_ui_path("/portal/dashboard") is False  # default — still API


# ---------------------------------------------------------------------------
# AuthMiddleware carries the config and threads it through dispatch
# ---------------------------------------------------------------------------


def test_auth_middleware_uses_default_bypass_config_when_unspecified() -> None:
    app = FastAPI()
    app.add_middleware(AuthMiddleware, get_auth_service=lambda _request: None)
    # The wrapper Starlette builds is one BaseHTTPMiddleware layer over
    # AuthMiddleware; reach into it to confirm the default policy is
    # the one carried by the middleware instance.
    user_mw = next(m for m in app.user_middleware if m.cls is AuthMiddleware)
    instance = user_mw.cls(app, **user_mw.kwargs)
    assert isinstance(instance._bypass_config, AuthBypassConfig)
    assert set(instance._bypass_config.bypass_paths) == set(DEFAULT_BYPASS_PATHS)


def test_auth_middleware_accepts_custom_bypass_config() -> None:
    app = FastAPI()
    custom = AuthBypassConfig(bypass_paths=("/only-this",))
    app.add_middleware(
        AuthMiddleware,
        get_auth_service=lambda _request: None,
        bypass_config=custom,
    )
    user_mw = next(m for m in app.user_middleware if m.cls is AuthMiddleware)
    instance = user_mw.cls(app, **user_mw.kwargs)
    assert instance._bypass_config is custom


def _request(headers=None, path="/indexer/files", app=None, client=None):
    raw = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    scope = {"type": "http", "method": "GET", "path": path, "headers": raw, "query_string": b""}
    if app is not None:
        scope["app"] = app
    if client is not None:
        scope["client"] = client
    return Request(scope)


async def _unused_call_next(_request):
    return Response("ok")


@pytest.mark.asyncio
async def test_auth_middleware_returns_503_when_auth_service_is_unavailable(monkeypatch) -> None:
    monkeypatch.setenv("AUTH_MODE", "token")
    monkeypatch.setenv("AUTH_TOKEN", "secret")

    def unavailable(_request):
        raise RuntimeError("container unavailable")

    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=unavailable)

    response = await middleware.dispatch(_request(headers={"authorization": "Bearer token"}), _unused_call_next)

    assert response.status_code == 503


@pytest.mark.asyncio
async def test_auth_middleware_does_not_swallow_programming_errors(monkeypatch) -> None:
    monkeypatch.setenv("AUTH_MODE", "token")
    monkeypatch.setenv("AUTH_TOKEN", "secret")

    def broken(_request):
        raise ValueError("unexpected bug")

    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=broken)

    with pytest.raises(ValueError, match="unexpected bug"):
        await middleware.dispatch(_request(headers={"authorization": "Bearer token"}), _unused_call_next)


# ---------------------------------------------------------------------------
# Minor: argument is keyword-only so we don't accidentally pass it positionally
# ---------------------------------------------------------------------------


def test_is_bypass_path_bypass_config_is_keyword_only() -> None:
    """Positional misuse should fail loudly rather than silently
    treating an arbitrary value as the config."""
    with pytest.raises(TypeError):
        is_bypass_path("/docs", AuthBypassConfig())  # type: ignore[misc]


# ---------------------------------------------------------------------------
# Dev bypass (AUTH_MODE=token, AUTH_TOKEN unset) requires ALLOW_NO_AUTH=true
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dev_bypass_resolves_admin_when_allow_no_auth_set(monkeypatch) -> None:
    """With ALLOW_NO_AUTH=true the no-token bypass resolves admin user 1."""
    from unittest.mock import AsyncMock

    monkeypatch.setenv("AUTH_MODE", "token")
    monkeypatch.delenv("AUTH_TOKEN", raising=False)
    monkeypatch.setenv("ALLOW_NO_AUTH", "true")

    svc = type("S", (), {})()
    svc.get_user_for_request = AsyncMock(return_value={"id": 1, "display_name": "Admin"})
    svc.list_user_partitions_for_request = AsyncMock(return_value=[])

    captured = {}

    async def call_next(req):
        captured["user"] = req.state.user
        return Response("ok")

    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    response = await middleware.dispatch(_request(), call_next)

    assert response.status_code == 200
    svc.get_user_for_request.assert_awaited_with(1)
    assert captured["user"] == {"id": 1, "display_name": "Admin"}


@pytest.mark.asyncio
async def test_dev_bypass_does_not_fail_open_without_flag(monkeypatch) -> None:
    """Without ALLOW_NO_AUTH a missing AUTH_TOKEN must NOT fail open to admin."""
    from unittest.mock import AsyncMock

    monkeypatch.setenv("AUTH_MODE", "token")
    monkeypatch.delenv("AUTH_TOKEN", raising=False)
    monkeypatch.delenv("ALLOW_NO_AUTH", raising=False)

    svc = type("S", (), {})()
    svc.get_user_for_request = AsyncMock()
    svc.list_user_partitions_for_request = AsyncMock()
    svc.get_oidc_session_by_token_for_request = AsyncMock(return_value=None)

    async def call_next(req):
        return Response("ok")

    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    response = await middleware.dispatch(_request(), call_next)

    # No token + no opt-in → not authenticated, never resolves to admin.
    assert response.status_code in (401, 403)
    svc.get_user_for_request.assert_not_awaited()


@pytest.mark.asyncio
async def test_oidc_chainlit_html_allows_valid_token_handoff_cookie(monkeypatch) -> None:
    from unittest.mock import AsyncMock

    monkeypatch.setenv("AUTH_MODE", "oidc")
    monkeypatch.setenv("AUTH_TOKEN", "secret")

    svc = type("S", (), {})()
    svc.get_oidc_session_by_token_for_request = AsyncMock(return_value=None)
    svc.get_user_by_token_for_request = AsyncMock(return_value={"id": 7, "display_name": "Token User"})

    async def call_next(req):
        return Response("chainlit")

    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    response = await middleware.dispatch(
        _request(
            path="/chainlit/",
            headers={
                "accept": "text/html",
                "cookie": f"{CHAINLIT_TOKEN_COOKIE_NAME}=or-user-token",
            },
        ),
        call_next,
    )

    assert response.status_code == 200
    svc.get_user_by_token_for_request.assert_awaited_once_with("or-user-token")


@pytest.mark.asyncio
async def test_oidc_chainlit_reload_after_chat_logout_goes_to_the_idp_logout(monkeypatch) -> None:
    from unittest.mock import AsyncMock

    monkeypatch.setenv("AUTH_MODE", "oidc")
    monkeypatch.setenv("AUTH_TOKEN", "secret")

    svc = type("S", (), {})()
    svc.is_chat_logout_pending = AsyncMock(return_value=True)

    async def call_next(req):
        return Response("chainlit")

    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    response = await middleware.dispatch(
        _request(
            path="/chainlit/",
            headers={
                "accept": "text/html",
                "cookie": f"{CHAINLIT_IDP_LOGOUT_COOKIE_NAME}=session-token",
            },
        ),
        call_next,
    )

    assert response.status_code == 302
    assert response.headers["location"] == "/auth/logout"
    svc.is_chat_logout_pending.assert_awaited_once_with("session-token")
    # Kept until /auth/logout succeeds, so a failed attempt is retried.
    assert "set-cookie" not in response.headers


def _handoff_service(*, pending=None, error=None, session=None):
    from unittest.mock import AsyncMock

    svc = type("S", (), {})()
    svc.is_chat_logout_pending = AsyncMock(return_value=pending, side_effect=error)
    svc.get_oidc_session_by_token_for_request = AsyncMock(return_value=session)
    svc.get_user_by_token_for_request = AsyncMock(return_value=None)
    return svc


async def _chainlit_page(svc, cookie: str, accept: str = "text/html"):
    async def call_next(req):
        return Response("chainlit")

    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    return await middleware.dispatch(
        _request(path="/chainlit/", headers={"accept": accept, "cookie": cookie}), call_next
    )


@pytest.mark.asyncio
async def test_a_planted_chat_logout_cookie_does_not_end_a_live_session(monkeypatch) -> None:
    """A sibling subdomain can set the hand-off cookie for the parent domain.
    Beside the session cookie it is never followed, nor even looked up."""
    monkeypatch.setenv("AUTH_MODE", "oidc")
    monkeypatch.setenv("AUTH_TOKEN", "secret")
    svc = _handoff_service(pending=True, session={"id": 1, "user_id": 7})

    response = await _chainlit_page(
        svc, f"{SESSION_COOKIE_NAME}=live-session; {CHAINLIT_IDP_LOGOUT_COOKIE_NAME}=planted"
    )

    assert response.status_code == 200
    svc.is_chat_logout_pending.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("pending", "error"),
    [(False, None), (None, RuntimeError("db down"))],
    ids=["unknown-value", "lookup-failure"],
)
async def test_a_chat_logout_cookie_naming_no_ended_session_is_not_followed(monkeypatch, pending, error) -> None:
    monkeypatch.setenv("AUTH_MODE", "oidc")
    monkeypatch.setenv("AUTH_TOKEN", "secret")
    svc = _handoff_service(pending=pending, error=error)

    response = await _chainlit_page(svc, f"{CHAINLIT_IDP_LOGOUT_COOKIE_NAME}=planted")

    # Sent to log in, as without the cookie.
    assert response.status_code == 302
    assert response.headers["location"].startswith("/auth/login")


@pytest.mark.asyncio
async def test_chainlit_api_calls_are_never_sent_to_the_idp_logout(monkeypatch) -> None:
    monkeypatch.setenv("AUTH_MODE", "oidc")
    monkeypatch.setenv("AUTH_TOKEN", "secret")
    svc = _handoff_service(pending=True)

    response = await _chainlit_page(svc, f"{CHAINLIT_IDP_LOGOUT_COOKIE_NAME}=session-token", accept="application/json")

    assert response.status_code == 200
    svc.is_chat_logout_pending.assert_not_awaited()


@pytest.mark.asyncio
async def test_oidc_redirected_chat_logout_reaches_the_logout_route(monkeypatch) -> None:
    from unittest.mock import AsyncMock

    monkeypatch.setenv("AUTH_MODE", "oidc")
    monkeypatch.setenv("AUTH_TOKEN", "secret")

    svc = type("S", (), {})()
    svc.get_oidc_session_by_token_for_request = AsyncMock(return_value=None)
    reached = []

    async def call_next(req):
        reached.append(req.url.path)
        return Response("logout")

    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    response = await middleware.dispatch(
        _request(
            path="/auth/logout",
            headers={"accept": "text/html", "cookie": f"{CHAINLIT_IDP_LOGOUT_COOKIE_NAME}=revoked-session"},
        ),
        call_next,
    )

    assert response.status_code == 200
    assert reached == ["/auth/logout"]


@pytest.mark.asyncio
async def test_a_missing_token_counts_once_per_window(monkeypatch) -> None:
    """A client sending no token isn't guessing: it can't lock its address out on its own."""
    monkeypatch.setenv("AUTH_MODE", "token")
    monkeypatch.setenv("AUTH_TOKEN", "secret")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "2/minute")

    async def call_next(req):
        return Response("ok")

    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: None)

    missing = [await middleware.dispatch(_request(), call_next) for _ in range(5)]

    assert [response.status_code for response in missing] == [403] * 5
    stats = await middleware._auth_failure_limiter._limiter.get_window_stats(
        middleware._auth_failure_limiter._limit, "auth-failure", "ip:unknown"
    )
    assert stats.remaining == 1


@pytest.mark.asyncio
async def test_failed_bearer_limit_blocks_before_token_lookup(monkeypatch) -> None:
    from unittest.mock import AsyncMock

    monkeypatch.setenv("AUTH_MODE", "token")
    monkeypatch.setenv("AUTH_TOKEN", "secret")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "1/minute")

    svc = type("S", (), {})()
    svc.get_user_by_token_for_request = AsyncMock(return_value=None)

    async def call_next(req):
        return Response("ok")

    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)

    first = await middleware.dispatch(_request(headers={"authorization": "Bearer bad"}), call_next)
    second = await middleware.dispatch(_request(headers={"authorization": "Bearer bad"}), call_next)

    assert first.status_code == 403
    assert second.status_code == 429
    svc.get_user_by_token_for_request.assert_awaited_once_with("bad")


@pytest.mark.asyncio
async def test_only_generated_tokens_are_checked_during_a_lockout(monkeypatch) -> None:
    from unittest.mock import AsyncMock

    monkeypatch.setenv("AUTH_MODE", "token")
    monkeypatch.setenv("AUTH_TOKEN", "configured-admin-token")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "1/minute")

    user = {"id": 7, "display_name": "Token User"}

    async def get_user(token):
        return user if token in {_GENERATED_TOKEN, "configured-admin-token"} else None

    svc = type("S", (), {})()
    svc.get_user_by_token_for_request = AsyncMock(side_effect=get_user)
    svc.list_user_partitions_for_request = AsyncMock(return_value=[])
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)

    generated_token = await middleware.dispatch(
        _request(headers={"authorization": f"Bearer {_GENERATED_TOKEN}"}), _unused_call_next
    )
    hand_chosen_token = await middleware.dispatch(
        _request(headers={"authorization": "Bearer configured-admin-token"}), _unused_call_next
    )
    failed_token = await middleware.dispatch(_request(headers={"authorization": "Bearer bad-token"}), _unused_call_next)
    hand_chosen_token_after_lockout = await middleware.dispatch(
        _request(headers={"authorization": "Bearer configured-admin-token"}), _unused_call_next
    )
    generated_token_after_lockout = await middleware.dispatch(
        _request(headers={"authorization": f"Bearer {_GENERATED_TOKEN}"}), _unused_call_next
    )

    assert generated_token.status_code == 200
    assert hand_chosen_token.status_code == 200
    assert failed_token.status_code == 403
    assert hand_chosen_token_after_lockout.status_code == 429
    assert generated_token_after_lockout.status_code == 200
    assert [call.args[0] for call in svc.get_user_by_token_for_request.await_args_list] == [
        _GENERATED_TOKEN,
        "configured-admin-token",
        "bad-token",
        _GENERATED_TOKEN,
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("read", ["session", "user"])
@pytest.mark.parametrize("seconds_left", [30, 120])
async def test_fresh_oidc_session_reads_are_concurrent(monkeypatch, read, seconds_left) -> None:
    import asyncio
    from datetime import timedelta
    from unittest.mock import AsyncMock

    from services.auth.refresh import session_needs_refresh
    from services.auth.session_tokens import session_now

    monkeypatch.setenv("AUTH_MODE", "oidc")
    session = {"id": 3, "user_id": 7, "access_token_expires_at": session_now() + timedelta(seconds=seconds_left)}
    user = {"id": 7}
    both_reading = asyncio.Event()
    reads = 0

    async def concurrent_read(_key):
        nonlocal reads
        reads += 1
        if reads == 2:
            both_reading.set()
        await asyncio.wait_for(both_reading.wait(), timeout=5)
        return session if read == "session" else user

    svc = type("S", (), {})()
    svc.get_oidc_session_by_token_for_request = (
        concurrent_read if read == "session" else AsyncMock(return_value=session)
    )
    svc.oidc_session_needs_refresh = session_needs_refresh
    svc.refresh_session_if_needed = AsyncMock()
    svc.get_user_for_request = concurrent_read if read == "user" else AsyncMock(return_value=user)
    svc.list_user_partitions_for_request = AsyncMock(return_value=[])
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)

    responses = await asyncio.wait_for(
        asyncio.gather(
            *(
                middleware.dispatch(
                    _request(headers={"cookie": f"{SESSION_COOKIE_NAME}=session-token"}), _unused_call_next
                )
                for _ in range(2)
            )
        ),
        timeout=10,
    )

    assert [response.status_code for response in responses] == [200, 200]
    svc.refresh_session_if_needed.assert_not_awaited()


@pytest.mark.asyncio
async def test_oidc_session_without_refresh_token_expires_during_user_lookup(monkeypatch) -> None:
    from datetime import datetime, timedelta
    from unittest.mock import AsyncMock

    from services.auth.refresh import refresh_session_if_needed, session_needs_refresh, session_was_refreshed_since
    from services.auth.session_tokens import session_now

    monkeypatch.setenv("AUTH_MODE", "oidc")
    now = session_now()
    session = {"id": 3, "user_id": 7, "access_token_expires_at": (now + timedelta(seconds=30)).isoformat()}

    async def get_user(_key):
        nonlocal now
        now += timedelta(seconds=30)
        return {"id": 7}

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    monkeypatch.setattr("services.auth.session_tokens.datetime", Clock)
    svc = type("S", (), {})()
    svc.get_oidc_session_by_token_for_request = AsyncMock(return_value=session)
    svc.oidc_session_needs_refresh = session_needs_refresh
    svc.oidc_session_was_refreshed_since = session_was_refreshed_since

    async def refresh(**kwargs):
        return await refresh_session_if_needed(**kwargs, auth_service=svc)

    svc.refresh_session_if_needed = refresh
    svc.revoke_oidc_session_by_id_for_request = AsyncMock()
    svc.get_user_for_request = get_user
    svc.list_user_partitions_for_request = AsyncMock(return_value=[])
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)

    request = _request(headers={"cookie": f"{SESSION_COOKIE_NAME}=session-token"})
    response = await middleware.dispatch(request, _unused_call_next)

    assert response.status_code == 401
    svc.revoke_oidc_session_by_id_for_request.assert_awaited_once_with(3)


@pytest.mark.asyncio
async def test_expired_session_cookies_count_once_and_still_reach_the_login_page(monkeypatch) -> None:
    from unittest.mock import AsyncMock

    monkeypatch.setenv("AUTH_MODE", "oidc")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "2/minute")

    session = {"id": 3, "user_id": 7}
    valid_session = "valid" + "0123456789" * 3 + "abcdefgh"
    svc = type("S", (), {})()
    svc.get_oidc_session_by_token_for_request = AsyncMock(
        side_effect=lambda token: session if token == valid_session else None
    )
    svc.oidc_session_needs_refresh = lambda _session: False
    svc.get_user_for_request = AsyncMock(return_value={"id": 7})
    svc.list_user_partitions_for_request = AsyncMock(return_value=[])
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)

    for index in range(3):  # The third is past the limit: still a login, the cookie was generated.
        token = "expired" + "0123456789" * 3 + f"abcde{index}"
        response = await middleware.dispatch(
            _request(path="/", headers={"cookie": f"{SESSION_COOKIE_NAME}={token}"}), _unused_call_next
        )
        assert response.status_code == 302

    valid = await middleware.dispatch(
        _request(path="/", headers={"cookie": f"{SESSION_COOKIE_NAME}={valid_session}"}), _unused_call_next
    )
    assert valid.status_code == 200
    limiter = middleware._auth_failure_limiter
    assert await limiter.is_limited(_request())
    # A reload with an expired cookie isn't looked up again within the window.
    checks = svc.get_oidc_session_by_token_for_request.await_count
    reload = await middleware.dispatch(
        _request(path="/", headers={"cookie": f"{SESSION_COOKIE_NAME}=expired" + "0123456789" * 3 + "abcde1"}),
        _unused_call_next,
    )
    assert reload.status_code == 302
    assert svc.get_oidc_session_by_token_for_request.await_count == checks


_SESSION_TOKEN = "session" + "0123456789" * 3 + "abcdef"  # The shape of secrets.token_urlsafe(32).


def _lockout_service(*, tokens=None, sessions=None):
    """An auth service whose valid tokens and sessions map to users."""
    from unittest.mock import AsyncMock

    tokens = tokens or {}
    sessions = sessions or {}
    svc = type("S", (), {})()
    svc.get_user_by_token_for_request = AsyncMock(side_effect=lambda token: tokens.get(token))
    svc.get_oidc_session_by_token_for_request = AsyncMock(
        side_effect=lambda token: {"id": 3, "user_id": sessions[token]["id"]} if token in sessions else None
    )
    svc.oidc_session_needs_refresh = lambda _session: False
    users = {user["id"]: user for user in sessions.values()}
    svc.get_user_for_request = AsyncMock(side_effect=lambda user_id: users.get(user_id))
    svc.list_user_partitions_for_request = AsyncMock(return_value=[])
    return svc


async def _lock_out(middleware, client=("192.0.2.10", 1)):
    """Spend the client's one failure (RATE_LIMIT_AUTH_FAILURE=1/minute)."""
    assert await middleware._auth_failure_limiter.record_failure(_request(client=client)) is None
    assert await middleware._auth_failure_limiter.is_limited(_request(client=client))


@pytest.mark.parametrize(
    ("credential", "kind", "unguessable"),
    [
        (_GENERATED_TOKEN, "token", True),
        ("or-" + "a" * 31, "token", False),
        ("or-" + "a" * 33, "token", False),
        ("or-" + "a" * 31 + "A", "token", False),
        (_GENERATED_TOKEN + "suffix", "token", False),
        ("prefix" + _GENERATED_TOKEN, "token", False),
        (_SESSION_TOKEN, "session", True),
        ("-_" + "Az09" * 10 + "x", "session", True),
        (_SESSION_TOKEN[:-1], "session", False),
        (_SESSION_TOKEN + "x", "session", False),
        (_SESSION_TOKEN[:-1] + ".", "session", False),
        ("configured-admin-token", "token", False),
        ("", "token", False),
    ],
)
def test_only_generated_credential_shapes_count_as_unguessable(credential, kind, unguessable) -> None:
    from api.middleware.auth import _is_unguessable

    # The shape decides, whatever kind the credential is offered as.
    del kind
    assert _is_unguessable(credential) is unguessable


@pytest.mark.asyncio
async def test_lockout_checks_a_generated_token_it_has_never_seen(monkeypatch) -> None:
    """The case #1079 reported: a valid token not used before from a locked-out address."""
    monkeypatch.setenv("AUTH_MODE", "token")
    monkeypatch.setenv("AUTH_TOKEN", "configured-admin-token")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "1/minute")
    svc = _lockout_service(tokens={_GENERATED_TOKEN: {"id": 7}, "configured-admin-token": {"id": 1}})
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    await _lock_out(middleware)

    generated = await middleware.dispatch(
        _request(headers={"authorization": f"Bearer {_GENERATED_TOKEN}"}, client=("192.0.2.10", 1)), _unused_call_next
    )
    hand_set = await middleware.dispatch(
        _request(headers={"authorization": "Bearer configured-admin-token"}, client=("192.0.2.10", 1)),
        _unused_call_next,
    )
    missing = await middleware.dispatch(_request(client=("192.0.2.10", 1)), _unused_call_next)

    assert generated.status_code == 200
    assert hand_set.status_code == 429
    assert missing.status_code == 429
    assert [call.args[0] for call in svc.get_user_by_token_for_request.await_args_list] == [_GENERATED_TOKEN]


@pytest.mark.asyncio
async def test_lockout_answers_an_invalid_generated_token_with_429_and_counts_it(monkeypatch) -> None:
    monkeypatch.setenv("AUTH_MODE", "token")
    monkeypatch.setenv("AUTH_TOKEN", "configured-admin-token")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "1/minute")
    svc = _lockout_service()
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    await _lock_out(middleware)
    limiter = middleware._auth_failure_limiter
    client = ("192.0.2.10", 1)

    response = await middleware.dispatch(
        _request(headers={"authorization": f"Bearer {_GENERATED_TOKEN}"}, client=client), _unused_call_next
    )

    assert response.status_code == 429
    assert response.headers.get("Retry-After")
    svc.get_user_by_token_for_request.assert_awaited_once_with(_GENERATED_TOKEN)
    stats = await limiter._limiter.get_window_stats(limiter._lockout_limit, "auth-lockout", "ip:192.0.2.10")
    assert stats.remaining == limiter._lockout_limit.amount - 1


@pytest.mark.asyncio
async def test_lockout_stops_checking_once_failures_past_the_limit_pile_up(monkeypatch) -> None:
    """Spraying generated-looking tokens past the limit ends with nothing looked up at all."""
    monkeypatch.setenv("AUTH_MODE", "token")
    monkeypatch.setenv("AUTH_TOKEN", "configured-admin-token")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "1/minute")
    valid = "or-" + "f" * 32
    svc = _lockout_service(tokens={valid: {"id": 7}})
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    await _lock_out(middleware)
    client = ("192.0.2.10", 1)
    sprayed = [f"or-{index:032x}" for index in range(5)]

    for token in sprayed:
        response = await middleware.dispatch(
            _request(headers={"authorization": f"Bearer {token}"}, client=client), _unused_call_next
        )
        assert response.status_code == 429
    after = await middleware.dispatch(
        _request(headers={"authorization": f"Bearer {valid}"}, client=client), _unused_call_next
    )
    elsewhere = await middleware.dispatch(
        _request(headers={"authorization": f"Bearer {valid}"}, client=("192.0.2.99", 1)), _unused_call_next
    )

    assert after.status_code == 429
    assert int(after.headers["Retry-After"]) >= 1
    assert elsewhere.status_code == 200
    assert [call.args[0] for call in svc.get_user_by_token_for_request.await_args_list] == [*sprayed, valid]


@pytest.mark.asyncio
async def test_lockout_is_scoped_to_its_address(monkeypatch) -> None:
    monkeypatch.setenv("AUTH_MODE", "token")
    monkeypatch.setenv("AUTH_TOKEN", "configured-admin-token")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "1/minute")
    svc = _lockout_service(tokens={"configured-admin-token": {"id": 1}})
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    await _lock_out(middleware, client=("192.0.2.10", 1))

    locked = await middleware.dispatch(
        _request(headers={"authorization": "Bearer configured-admin-token"}, client=("192.0.2.10", 1)),
        _unused_call_next,
    )
    other = await middleware.dispatch(
        _request(headers={"authorization": "Bearer configured-admin-token"}, client=("192.0.2.11", 1)),
        _unused_call_next,
    )

    assert locked.status_code == 429
    assert other.status_code == 200


@pytest.mark.asyncio
async def test_lockout_answers_429_when_a_hand_set_credential_comes_with_a_generated_one(monkeypatch) -> None:
    """Checking only the generated one could skip the credential that comes first."""
    monkeypatch.setenv("AUTH_MODE", "oidc")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "1/minute")
    svc = _lockout_service(tokens={_GENERATED_TOKEN: {"id": 9}}, sessions={"hand-set-cookie": {"id": 7}})
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    await _lock_out(middleware)

    response = await middleware.dispatch(
        _request(
            headers={"cookie": f"{SESSION_COOKIE_NAME}=hand-set-cookie", "authorization": f"Bearer {_GENERATED_TOKEN}"},
            client=("192.0.2.10", 1),
        ),
        _unused_call_next,
    )

    assert response.status_code == 429
    svc.get_oidc_session_by_token_for_request.assert_not_awaited()
    svc.get_user_by_token_for_request.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("cookie_valid", [True, False])
async def test_lockout_keeps_the_credentials_order(monkeypatch, cookie_valid) -> None:
    monkeypatch.setenv("AUTH_MODE", "oidc")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "1/minute")
    sessions = {_SESSION_TOKEN: {"id": 7}} if cookie_valid else {}
    svc = _lockout_service(tokens={_GENERATED_TOKEN: {"id": 9}}, sessions=sessions)
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    await _lock_out(middleware)
    seen = []

    async def call_next(request):
        seen.append(request.state.user["id"])
        return Response("ok")

    response = await middleware.dispatch(
        _request(
            headers={
                "cookie": f"{SESSION_COOKIE_NAME}={_SESSION_TOKEN}",
                "authorization": f"Bearer {_GENERATED_TOKEN}",
            },
            client=("192.0.2.10", 1),
        ),
        call_next,
    )

    assert response.status_code == 200
    assert seen == [7 if cookie_valid else 9]


@pytest.mark.asyncio
async def test_lockout_checks_a_session_cookie(monkeypatch) -> None:
    monkeypatch.setenv("AUTH_MODE", "oidc")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "1/minute")
    expired = "expired" + "0123456789" * 3 + "abcdef"
    expired_page = "expiredpage" + "0123456789" * 3 + "ab"
    svc = _lockout_service(sessions={_SESSION_TOKEN: {"id": 7}})
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    await _lock_out(middleware)
    client = ("192.0.2.10", 1)

    valid = await middleware.dispatch(
        _request(headers={"cookie": f"{SESSION_COOKIE_NAME}={_SESSION_TOKEN}"}, client=client), _unused_call_next
    )
    refused_api = await middleware.dispatch(
        _request(headers={"cookie": f"{SESSION_COOKIE_NAME}={expired}"}, client=client), _unused_call_next
    )
    refused_page = await middleware.dispatch(
        _request(path="/", headers={"cookie": f"{SESSION_COOKIE_NAME}={expired_page}"}, client=client),
        _unused_call_next,
    )

    assert valid.status_code == 200
    assert refused_api.status_code == 429
    # A page checked through the lockout counts its failure like an API route
    # does, and asks for a login: that is how the user gets a new session.
    assert refused_page.status_code == 302
    assert refused_page.headers["location"].startswith("/auth/login")
    limiter = middleware._auth_failure_limiter
    stats = await limiter._limiter.get_window_stats(limiter._lockout_limit, "auth-lockout", "ip:192.0.2.10")
    assert stats.remaining == limiter._lockout_limit.amount - 2


@pytest.mark.asyncio
async def test_pages_stop_being_checked_once_the_lockout_bucket_is_spent(monkeypatch) -> None:
    monkeypatch.setenv("AUTH_MODE", "oidc")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "1/minute")
    svc = _lockout_service()
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    await _lock_out(middleware)
    sprayed = [f"spray{index:038d}" for index in range(6)]

    responses = [
        await middleware.dispatch(
            _request(path="/", headers={"cookie": f"{SESSION_COOKIE_NAME}={cookie}"}, client=("192.0.2.10", 1)),
            _unused_call_next,
        )
        for cookie in sprayed
    ]

    assert [response.status_code for response in responses] == [302] * 5 + [429]
    assert [call.args[0] for call in svc.get_oidc_session_by_token_for_request.await_args_list] == sprayed[:5]


@pytest.mark.asyncio
async def test_lockout_checks_a_failed_credential_once(monkeypatch) -> None:
    """The #1079 repro: a script retrying one stale token doesn't lock the others out."""
    monkeypatch.setenv("AUTH_MODE", "token")
    monkeypatch.setenv("AUTH_TOKEN", "configured-admin-token")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "1/minute")
    stale = "or-" + "e" * 32
    valid = "or-" + "f" * 32
    svc = _lockout_service(tokens={valid: {"id": 7}})
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    await _lock_out(middleware)
    client = ("192.0.2.10", 1)

    retries = [
        await middleware.dispatch(
            _request(headers={"authorization": f"Bearer {stale}"}, client=client), _unused_call_next
        )
        for _ in range(20)
    ]
    after = await middleware.dispatch(
        _request(headers={"authorization": f"Bearer {valid}"}, client=client), _unused_call_next
    )

    assert [response.status_code for response in retries] == [429] * 20
    assert all(int(response.headers["Retry-After"]) >= 1 for response in retries)
    assert after.status_code == 200
    assert [call.args[0] for call in svc.get_user_by_token_for_request.await_args_list] == [stale, valid]
    limiter = middleware._auth_failure_limiter
    stats = await limiter._limiter.get_window_stats(limiter._lockout_limit, "auth-lockout", "ip:192.0.2.10")
    assert stats.remaining == limiter._lockout_limit.amount - 1


@pytest.mark.asyncio
async def test_a_failed_credential_is_checked_again_once_its_window_passes(monkeypatch) -> None:
    import time

    now = [1000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    monkeypatch.setattr(time, "monotonic", lambda: now[0])  # The failure memory's clock.
    monkeypatch.setenv("AUTH_MODE", "token")
    monkeypatch.setenv("AUTH_TOKEN", "configured-admin-token")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "1/minute")
    stale = "or-" + "e" * 32
    svc = _lockout_service()
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    client = ("192.0.2.10", 1)
    await _lock_out(middleware, client=client)

    async def retry():
        return await middleware.dispatch(
            _request(headers={"authorization": f"Bearer {stale}"}, client=client), _unused_call_next
        )

    now[0] = 1030.0
    first = await retry()
    # The answer waits for the failure window, which opened at 1000, not for
    # the lockout's own entry made at 1030.
    assert first.status_code == 429
    assert first.headers["Retry-After"] == "30"
    now[0] = 1061.0
    reopened = await retry()  # Failed at 1030, within the window: not checked, not counted.
    now[0] = 1089.0
    still_failed = await retry()
    assert not await middleware._auth_failure_limiter.is_limited(_request(client=client))
    now[0] = 1091.0
    checked_again = await retry()

    assert reopened.status_code == still_failed.status_code == checked_again.status_code == 403
    assert [call.args[0] for call in svc.get_user_by_token_for_request.await_args_list] == [stale] * 2


@pytest.mark.asyncio
async def test_a_page_with_nothing_to_check_asks_for_a_login_during_the_lockout(monkeypatch) -> None:
    monkeypatch.setenv("AUTH_MODE", "oidc")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "1/minute")
    svc = _lockout_service()
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    await _lock_out(middleware)
    client = ("192.0.2.10", 1)

    page = await middleware.dispatch(_request(path="/", client=client), _unused_call_next)
    api = await middleware.dispatch(_request(client=client), _unused_call_next)

    assert page.status_code == 302
    assert page.headers["location"].startswith("/auth/login")
    assert api.status_code == 429
    # Token mode has no login page to send a browser to.
    monkeypatch.setenv("AUTH_MODE", "token")
    monkeypatch.setenv("AUTH_TOKEN", "configured-admin-token")
    token_mode_page = await middleware.dispatch(_request(path="/", client=client), _unused_call_next)
    assert token_mode_page.status_code == 429


@pytest.mark.asyncio
async def test_a_page_with_a_failed_cookie_asks_for_a_login_without_a_second_check(monkeypatch) -> None:
    monkeypatch.setenv("AUTH_MODE", "oidc")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "1/minute")
    svc = _lockout_service()
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    await _lock_out(middleware)
    request = {
        "path": "/",
        "headers": {"cookie": f"{SESSION_COOKIE_NAME}={_SESSION_TOKEN}"},
        "client": ("192.0.2.10", 1),
    }

    first = await middleware.dispatch(_request(**request), _unused_call_next)
    second = await middleware.dispatch(_request(**request), _unused_call_next)
    api = await middleware.dispatch(_request(headers=request["headers"], client=request["client"]), _unused_call_next)

    assert first.status_code == second.status_code == 302
    assert api.status_code == 429
    svc.get_oidc_session_by_token_for_request.assert_awaited_once_with(_SESSION_TOKEN)


@pytest.mark.asyncio
@pytest.mark.parametrize("auth_mode", ["token", "oidc"])
async def test_lockout_checks_a_hand_set_token_with_a_generated_shape(monkeypatch, auth_mode) -> None:
    """The shape decides: a session-shaped AUTH_TOKEN is as hard to guess as a session."""
    monkeypatch.setenv("AUTH_MODE", auth_mode)
    monkeypatch.setenv("AUTH_TOKEN", "configured-admin-token")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "1/minute")
    svc = _lockout_service(tokens={_SESSION_TOKEN: {"id": 1}})
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    await _lock_out(middleware)

    response = await middleware.dispatch(
        _request(headers={"authorization": f"Bearer {_SESSION_TOKEN}"}, client=("192.0.2.10", 1)), _unused_call_next
    )

    assert response.status_code == 200
    svc.get_user_by_token_for_request.assert_awaited_once_with(_SESSION_TOKEN)


@pytest.mark.asyncio
@pytest.mark.parametrize("cookie_valid", [True, False])
async def test_lockout_checks_a_session_cookie_that_comes_before_a_hand_set_bearer(monkeypatch, cookie_valid) -> None:
    """The admin UI sends a token left in the browser along with the session cookie."""
    monkeypatch.setenv("AUTH_MODE", "oidc")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "1/minute")
    sessions = {_SESSION_TOKEN: {"id": 7}} if cookie_valid else {}
    svc = _lockout_service(tokens={"configured-admin-token": {"id": 1}}, sessions=sessions)
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    await _lock_out(middleware)
    request = {
        "headers": {
            "cookie": f"{SESSION_COOKIE_NAME}={_SESSION_TOKEN}",
            "authorization": "Bearer configured-admin-token",
        },
        "client": ("192.0.2.10", 1),
    }

    responses = [await middleware.dispatch(_request(**request), _unused_call_next) for _ in range(2)]

    assert [response.status_code for response in responses] == ([200, 200] if cookie_valid else [429, 429])
    svc.get_user_by_token_for_request.assert_not_awaited()
    expected_session_checks = 2 if cookie_valid else 1
    assert svc.get_oidc_session_by_token_for_request.await_count == expected_session_checks


@pytest.mark.asyncio
@pytest.mark.parametrize("auth_mode", ["token", "oidc"])
async def test_a_client_retrying_a_stale_token_doesnt_lock_its_address_out(monkeypatch, auth_mode) -> None:
    """#1079: one script retrying a stale or mistyped token, hand-set tokens behind the same address."""
    monkeypatch.setenv("AUTH_MODE", auth_mode)
    monkeypatch.setenv("AUTH_TOKEN", "configured-admin-token")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "2/minute")
    svc = _lockout_service(tokens={"configured-admin-token": {"id": 1}})
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    client = ("192.0.2.10", 1)

    retries = [
        await middleware.dispatch(
            _request(headers={"authorization": "Bearer configured-admin-tokne"}, client=client), _unused_call_next
        )
        for _ in range(10)
    ]
    hand_set = await middleware.dispatch(
        _request(headers={"authorization": "Bearer configured-admin-token"}, client=client), _unused_call_next
    )

    assert {response.status_code for response in retries} == {403 if auth_mode == "token" else 401}
    assert hand_set.status_code == 200
    looked_up = [call.args[0] for call in svc.get_user_by_token_for_request.await_args_list]
    assert looked_up == ["configured-admin-tokne", "configured-admin-token"]


@pytest.mark.asyncio
async def test_chat_s_shared_loopback_address_has_a_larger_lockout_budget(monkeypatch) -> None:
    """Chat calls the API from loopback for every user: new sign-ins go on longer during a spray."""
    monkeypatch.setenv("AUTH_MODE", "oidc")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "1/minute")
    newcomer = "fresh" + "0123456789" * 3 + "abcdefgh"
    svc = _lockout_service(sessions={_SESSION_TOKEN: {"id": 7}, newcomer: {"id": 8}})
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    sprayed = [f"spray{index:038d}" for index in range(8)]
    answers = {}

    for host in ("127.0.0.1", "::1", "192.0.2.10"):
        client = (host, 1)
        await _lock_out(middleware, client=client)
        for token in sprayed:
            await middleware.dispatch(
                _request(headers={"authorization": f"Bearer {token}"}, client=client), _unused_call_next
            )
        valid = await middleware.dispatch(
            _request(headers={"authorization": f"Bearer {_SESSION_TOKEN}"}, client=client), _unused_call_next
        )
        answers[host] = valid.status_code

    assert answers == {"127.0.0.1": 200, "::1": 200, "192.0.2.10": 429}
    # Still bounded: past fifty times the limit, loopback stops checking too.
    for index in range(len(sprayed), 50):
        await middleware.dispatch(
            _request(headers={"authorization": f"Bearer spray{index:038d}"}, client=("127.0.0.1", 1)),
            _unused_call_next,
        )
    spent = await middleware.dispatch(
        _request(headers={"authorization": f"Bearer {newcomer}"}, client=("127.0.0.1", 1)), _unused_call_next
    )
    assert spent.status_code == 429
    # The session that signed in from loopback before the budget ran out keeps working.
    active = await middleware.dispatch(
        _request(headers={"authorization": f"Bearer {_SESSION_TOKEN}"}, client=("127.0.0.1", 1)), _unused_call_next
    )
    assert active.status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/docs", "/"])
async def test_a_page_counts_a_guessable_bearer_that_fails(monkeypatch, path) -> None:
    """Otherwise the login redirect would answer guesses of a hand-set token without limit."""
    monkeypatch.setenv("AUTH_MODE", "oidc")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "2/minute")
    svc = _lockout_service(tokens={"configured-admin-token": {"id": 1}})
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    client = ("192.0.2.10", 1)

    guesses = [
        await middleware.dispatch(
            _request(path=path, headers={"authorization": f"Bearer guess-{index}"}, client=client), _unused_call_next
        )
        for index in range(3)
    ]
    right = await middleware.dispatch(
        _request(path=path, headers={"authorization": "Bearer configured-admin-token"}, client=client),
        _unused_call_next,
    )

    assert [response.status_code for response in guesses] == [302, 302, 429]
    assert right.status_code == 429
    assert "configured-admin-token" not in [call.args[0] for call in svc.get_user_by_token_for_request.await_args_list]


def _chainlit_lockout_request(cookies: dict[str, str]):
    cookie = "; ".join(f"{name}={value}" for name, value in cookies.items())
    return _request(path="/chainlit/", headers={"accept": "text/html", "cookie": cookie}, client=("192.0.2.10", 1))


async def _chainlit_page_reached(_request):
    return Response("chainlit")


@pytest.mark.asyncio
async def test_chainlit_page_doesnt_check_a_hand_set_handoff_token_during_the_lockout(monkeypatch) -> None:
    monkeypatch.setenv("AUTH_MODE", "oidc")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "1/minute")
    svc = _lockout_service(tokens={"configured-admin-token": {"id": 1}, _GENERATED_TOKEN: {"id": 7}})
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    await _lock_out(middleware)

    hand_set = await middleware.dispatch(
        _chainlit_lockout_request({CHAINLIT_TOKEN_COOKIE_NAME: "configured-admin-token"}), _chainlit_page_reached
    )
    generated = await middleware.dispatch(
        _chainlit_lockout_request({CHAINLIT_TOKEN_COOKIE_NAME: _GENERATED_TOKEN}), _chainlit_page_reached
    )
    nothing = await middleware.dispatch(_chainlit_lockout_request({}), _chainlit_page_reached)

    assert hand_set.status_code == 429
    assert generated.status_code == 200
    assert nothing.status_code == 302
    assert [call.args[0] for call in svc.get_user_by_token_for_request.await_args_list] == [_GENERATED_TOKEN]


@pytest.mark.asyncio
async def test_chainlit_page_counts_a_failed_session_cookie_during_the_lockout(monkeypatch) -> None:
    monkeypatch.setenv("AUTH_MODE", "oidc")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "1/minute")
    svc = _lockout_service()
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    await _lock_out(middleware)

    responses = [
        await middleware.dispatch(
            _chainlit_lockout_request({SESSION_COOKIE_NAME: _SESSION_TOKEN}), _chainlit_page_reached
        )
        for _ in range(3)
    ]

    assert [response.status_code for response in responses] == [302] * 3
    svc.get_oidc_session_by_token_for_request.assert_awaited_once_with(_SESSION_TOKEN)
    limiter = middleware._auth_failure_limiter
    stats = await limiter._limiter.get_window_stats(limiter._lockout_limit, "auth-lockout", "ip:192.0.2.10")
    assert stats.remaining == limiter._lockout_limit.amount - 1


@pytest.mark.asyncio
async def test_chainlit_page_counts_a_guessable_handoff_token_that_fails(monkeypatch) -> None:
    monkeypatch.setenv("AUTH_MODE", "oidc")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "2/minute")
    svc = _lockout_service(tokens={"configured-admin-token": {"id": 1}})
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)

    guesses = [
        await middleware.dispatch(
            _chainlit_lockout_request({CHAINLIT_TOKEN_COOKIE_NAME: f"guess-{index}"}), _chainlit_page_reached
        )
        for index in range(3)
    ]

    assert [response.status_code for response in guesses] == [302, 302, 429]


@pytest.mark.asyncio
async def test_chainlit_page_doesnt_count_a_failed_lookup(monkeypatch) -> None:
    from unittest.mock import AsyncMock

    monkeypatch.setenv("AUTH_MODE", "oidc")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "1/minute")
    svc = _lockout_service()
    svc.get_user_by_token_for_request = AsyncMock(side_effect=RuntimeError("pool closed"))
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)

    responses = [
        await middleware.dispatch(
            _chainlit_lockout_request({CHAINLIT_TOKEN_COOKIE_NAME: "configured-admin-token"}), _chainlit_page_reached
        )
        for _ in range(3)
    ]

    assert [response.status_code for response in responses] == [302] * 3
    assert not await middleware._auth_failure_limiter.is_limited(_request(client=("192.0.2.10", 1)))


@pytest.mark.asyncio
async def test_chainlit_page_counts_a_refused_guess_when_another_lookup_fails(monkeypatch) -> None:
    from unittest.mock import AsyncMock

    monkeypatch.setenv("AUTH_MODE", "oidc")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "2/minute")
    svc = _lockout_service(tokens={"configured-admin-token": {"id": 1}})
    svc.get_oidc_session_by_token_for_request = AsyncMock(side_effect=RuntimeError("pool timeout"))
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)

    guesses = [
        await middleware.dispatch(
            _chainlit_lockout_request(
                {SESSION_COOKIE_NAME: _SESSION_TOKEN, CHAINLIT_TOKEN_COOKIE_NAME: f"guess-{index}"}
            ),
            _chainlit_page_reached,
        )
        for index in range(3)
    ]

    assert [response.status_code for response in guesses] == [302, 302, 302]
    # The two refused guesses were counted: the third is never looked up.
    assert await middleware._auth_failure_limiter.is_limited(_request(client=("192.0.2.10", 1)))
    assert [call.args[0] for call in svc.get_user_by_token_for_request.await_args_list] == ["guess-0", "guess-1"]


@pytest.mark.asyncio
async def test_chainlit_page_retries_credentials_whose_lookup_failed(monkeypatch) -> None:
    from unittest.mock import AsyncMock

    monkeypatch.setenv("AUTH_MODE", "oidc")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "5/minute")
    svc = _lockout_service(sessions={_SESSION_TOKEN: {"id": 7}})
    svc.get_oidc_session_by_token_for_request = AsyncMock(side_effect=[RuntimeError("pool timeout"), {"id": 3}])
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    cookies = {SESSION_COOKIE_NAME: _SESSION_TOKEN, CHAINLIT_TOKEN_COOKIE_NAME: "configured-admin-tokne"}

    first = await middleware.dispatch(_chainlit_lockout_request(cookies), _chainlit_page_reached)
    second = await middleware.dispatch(_chainlit_lockout_request(cookies), _chainlit_page_reached)

    assert first.status_code == 302
    assert second.status_code == 200
    assert svc.get_oidc_session_by_token_for_request.await_count == 2


@pytest.mark.asyncio
async def test_a_page_counts_a_guessable_bearer_sent_with_a_generated_cookie(monkeypatch) -> None:
    monkeypatch.setenv("AUTH_MODE", "oidc")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "2/minute")
    svc = _lockout_service(tokens={"configured-admin-token": {"id": 1}})
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    client = ("192.0.2.10", 1)

    guesses = [
        await middleware.dispatch(
            _request(
                path="/",
                headers={
                    "cookie": f"{SESSION_COOKIE_NAME}=random" + f"{index:037d}",
                    "authorization": f"Bearer guess-{index}",
                },
                client=client,
            ),
            _unused_call_next,
        )
        for index in range(3)
    ]

    assert [response.status_code for response in guesses] == [302, 302, 302]
    # Both guesses counted: locked out, the third is never looked up.
    assert await middleware._auth_failure_limiter.is_limited(_request(client=client))
    assert [call.args[0] for call in svc.get_user_by_token_for_request.await_args_list] == ["guess-0", "guess-1"]


@pytest.mark.asyncio
async def test_credentials_are_checked_again_once_the_window_reopens_with_the_lockout_budget_spent(
    monkeypatch,
) -> None:
    import time

    now = [1000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    monkeypatch.setenv("AUTH_MODE", "token")
    monkeypatch.setenv("AUTH_TOKEN", "configured-admin-token")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "1/minute")
    svc = _lockout_service(tokens={"configured-admin-token": {"id": 1}})
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    client = ("192.0.2.10", 1)
    await _lock_out(middleware, client=client)

    now[0] = 1010.0
    for index in range(5):  # Spends the lockout's budget, which lasts until 1070.
        await middleware.dispatch(
            _request(headers={"authorization": f"Bearer or-{index:032x}"}, client=client), _unused_call_next
        )
    assert await middleware._auth_failure_limiter.checks_exhausted(_request(client=client))
    now[0] = 1061.0
    reopened = await middleware.dispatch(
        _request(headers={"authorization": "Bearer configured-admin-token"}, client=client), _unused_call_next
    )

    assert reopened.status_code == 200


@pytest.mark.asyncio
async def test_a_credential_a_spent_budget_left_unchecked_is_checked_once_the_window_reopens(monkeypatch) -> None:
    import time

    now = [1000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    monkeypatch.setenv("AUTH_MODE", "oidc")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "1/minute")
    bearer = "or-" + "b" * 32
    sessions = {_SESSION_TOKEN: {"id": 7}}
    svc = _lockout_service(sessions=sessions, tokens={bearer: {"id": 8}})
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    client = ("192.0.2.10", 1)
    cookie = {"cookie": f"{SESSION_COOKIE_NAME}={_SESSION_TOKEN}"}
    assert (await middleware.dispatch(_request(headers=cookie, client=client), _unused_call_next)).status_code == 200
    await _lock_out(middleware, client=client)
    now[0] = 1010.0
    for index in range(5):
        await middleware.dispatch(
            _request(headers={"authorization": f"Bearer or-{index:032x}"}, client=client), _unused_call_next
        )
    assert await middleware._auth_failure_limiter.checks_exhausted(_request(client=client))

    # The kept cookie is checked and fails; the Bearer after it never is.
    del sessions[_SESSION_TOKEN]
    both = {**cookie, "authorization": f"Bearer {bearer}"}
    refused = await middleware.dispatch(_request(headers=both, client=client), _unused_call_next)
    now[0] = 1061.0  # The base window has reopened; the failure noted at 1010 hasn't expired.
    reopened = await middleware.dispatch(_request(headers=both, client=client), _unused_call_next)

    assert [refused.status_code, reopened.status_code] == [429, 200]


@pytest.mark.asyncio
async def test_failures_sent_from_an_address_push_out_none_of_its_users(monkeypatch) -> None:
    a, b = "or-" + "a" * 32, "or-" + "b" * 32
    middleware = _pass_middleware(monkeypatch, 2, (a, b))
    await _succeed(middleware, a, "192.0.2.10")
    await _succeed(middleware, b, "192.0.2.10")

    for index in range(40):
        await middleware.dispatch(
            _request(headers={"authorization": f"Bearer or-{index + 1000:032x}"}, client=("192.0.2.10", 1)),
            _unused_call_next,
        )

    assert [_kept(middleware, "ip:192.0.2.10", (token, "token")) for token in (a, b)] == [True, True]
    assert middleware._recently_authenticated_count == 2


@pytest.mark.asyncio
async def test_a_chat_page_whose_kept_session_failed_asks_for_a_login_on_reload_too(monkeypatch) -> None:
    """The Chat token cookie behind it was never checked: the reload still finds the failure."""
    monkeypatch.setenv("AUTH_MODE", "oidc")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "1/minute")
    handoff = "or-" + "a" * 32
    sessions = {_SESSION_TOKEN: {"id": 7}}
    svc = _lockout_service(sessions=sessions, tokens={handoff: {"id": 7}})
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    cookies = {SESSION_COOKIE_NAME: _SESSION_TOKEN, CHAINLIT_TOKEN_COOKIE_NAME: handoff}
    first = await middleware.dispatch(_chainlit_lockout_request(cookies), _chainlit_page_reached)
    await _spend_lockout_budget(middleware)

    del sessions[_SESSION_TOKEN]
    answers = [
        (await middleware.dispatch(_chainlit_lockout_request(cookies), _chainlit_page_reached)).status_code
        for _ in range(2)
    ]

    assert [first.status_code, *answers] == [200, 302, 302]
    assert handoff not in [call.args[0] for call in svc.get_user_by_token_for_request.await_args_list]


@pytest.mark.asyncio
async def test_a_kept_bearer_that_failed_with_a_spent_budget_isnt_checked_again_as_the_window_reopens(
    monkeypatch,
) -> None:
    """Tried as a session and as a token: the token kind holds no identity, so the failure names both."""
    import time

    now = [1000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    monkeypatch.setenv("AUTH_MODE", "oidc")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "1/minute")
    sessions = {_SESSION_TOKEN: {"id": 7}}
    svc = _lockout_service(sessions=sessions)
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    client = ("192.0.2.10", 1)
    bearer = {"authorization": f"Bearer {_SESSION_TOKEN}"}
    assert (await middleware.dispatch(_request(headers=bearer, client=client), _unused_call_next)).status_code == 200
    await _lock_out(middleware, client=client)
    now[0] = 1010.0
    for index in range(5):
        await middleware.dispatch(
            _request(headers={"authorization": f"Bearer or-{index:032x}"}, client=client), _unused_call_next
        )
    assert await middleware._auth_failure_limiter.checks_exhausted(_request(client=client))

    del sessions[_SESSION_TOKEN]
    await middleware.dispatch(_request(headers=bearer, client=client), _unused_call_next)
    looked_up = svc.get_oidc_session_by_token_for_request.await_count
    now[0] = 1061.0  # The base window has reopened; the failure noted at 1010 hasn't expired.
    again = await middleware.dispatch(_request(headers=bearer, client=client), _unused_call_next)

    assert again.status_code == 401
    assert svc.get_oidc_session_by_token_for_request.await_count == looked_up


@pytest.mark.asyncio
async def test_failed_credentials_are_kept_for_a_window_and_the_oldest_give_way(monkeypatch) -> None:
    import time

    now = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "100/minute")
    monkeypatch.setattr(auth_module, "_FAILED_CREDENTIALS_MAX_ENTRIES", 2)
    limiter = AuthFailureRateLimiter()
    request = _request(client=("192.0.2.10", 1))
    for name in (b"a", b"b", b"c"):
        assert await limiter.record_failure(request, name) is None

    assert [limiter.credential_failed(request, name) for name in (b"a", b"b", b"c")] == [False, True, True]
    assert not limiter.credential_failed(_request(client=("192.0.2.11", 1)), b"c")
    now[0] = 1059.0
    assert limiter.credential_failed(request, b"c")
    now[0] = 1060.0
    assert not limiter.credential_failed(request, b"c")
    assert not limiter._failed_credentials


@pytest.mark.asyncio
async def test_concurrent_requests_with_the_same_failing_credentials_count_once(monkeypatch) -> None:
    import asyncio
    from unittest.mock import AsyncMock

    monkeypatch.setenv("AUTH_MODE", "token")
    monkeypatch.setenv("AUTH_TOKEN", "configured-admin-token")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "2/minute")
    both_in = asyncio.Event()
    entered = 0

    async def lookup(_token):
        nonlocal entered
        entered += 1
        if entered == 2:
            both_in.set()
        await both_in.wait()
        return None

    svc = _lockout_service()
    svc.get_user_by_token_for_request = AsyncMock(side_effect=lookup)
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    client = ("192.0.2.10", 1)
    headers = {"authorization": f"Bearer {_GENERATED_TOKEN}"}

    answers = await asyncio.gather(
        *(middleware.dispatch(_request(headers=headers, client=client), _unused_call_next) for _ in range(2))
    )

    assert [answer.status_code for answer in answers] == [403, 403]
    assert svc.get_user_by_token_for_request.await_count == 2
    assert not await middleware._auth_failure_limiter.is_limited(_request(client=client))


@pytest.mark.asyncio
async def test_a_request_that_failed_whole_isnt_checked_again_once_the_lockout_narrows_it(monkeypatch) -> None:
    monkeypatch.setenv("AUTH_MODE", "oidc")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "1/minute")
    svc = _lockout_service()
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    client = ("192.0.2.10", 1)
    headers = {"cookie": f"{SESSION_COOKIE_NAME}={_SESSION_TOKEN}", "authorization": "Bearer hand-chosen"}
    first = await middleware.dispatch(_request(headers=headers, client=client), _unused_call_next)
    looked_up = svc.get_oidc_session_by_token_for_request.await_count

    again = await middleware.dispatch(_request(headers=headers, client=client), _unused_call_next)

    assert [first.status_code, again.status_code] == [401, 429]
    assert svc.get_oidc_session_by_token_for_request.await_count == looked_up
    assert not await middleware._auth_failure_limiter.checks_exhausted(_request(client=client))


@pytest.mark.asyncio
async def test_the_credentials_a_lockout_left_out_are_checked_if_the_window_reopens_meanwhile(monkeypatch) -> None:
    import time
    from unittest.mock import AsyncMock

    now = [1000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    monkeypatch.setenv("AUTH_MODE", "oidc")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "1/minute")
    hand_chosen = "configured-admin-token"
    svc = _lockout_service(tokens={hand_chosen: {"id": 1}})

    async def stale_session(_token):
        now[0] += 61  # The window reopens while the lookup runs.
        return None

    svc.get_oidc_session_by_token_for_request = AsyncMock(side_effect=stale_session)
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    client = ("192.0.2.10", 1)
    await _lock_out(middleware, client=client)
    headers = {"cookie": f"{SESSION_COOKIE_NAME}={_SESSION_TOKEN}", "authorization": f"Bearer {hand_chosen}"}

    response = await middleware.dispatch(_request(headers=headers, client=client), _unused_call_next)

    assert response.status_code == 200
    assert not await middleware._auth_failure_limiter.is_limited(_request(client=client))


@pytest.mark.asyncio
async def test_a_request_resumed_as_the_window_reopens_fails_as_a_whole(monkeypatch) -> None:
    import time
    from unittest.mock import AsyncMock

    now = [1000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    monkeypatch.setenv("AUTH_MODE", "oidc")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "2/minute")
    svc = _lockout_service()

    async def stale_session(_token):
        if now[0] < 1060:
            now[0] += 61  # The window reopens while the lookup runs.
        return None

    svc.get_oidc_session_by_token_for_request = AsyncMock(side_effect=stale_session)
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    client = ("192.0.2.10", 1)
    limiter = middleware._auth_failure_limiter
    for _ in range(2):
        await limiter.record_failure(_request(client=client))
    assert await limiter.is_limited(_request(client=client))
    headers = {"cookie": f"{SESSION_COOKIE_NAME}={_SESSION_TOKEN}", "authorization": "Bearer hand-chosen"}
    first = await middleware.dispatch(_request(headers=headers, client=client), _unused_call_next)
    looked_up = svc.get_user_by_token_for_request.await_count

    again = await middleware.dispatch(_request(headers=headers, client=client), _unused_call_next)

    assert [first.status_code, again.status_code] == [401, 401]
    assert looked_up == 1
    assert svc.get_user_by_token_for_request.await_count == looked_up


@pytest.mark.asyncio
async def test_a_session_that_couldnt_be_revoked_isnt_kept_as_failed_nor_forgotten(monkeypatch) -> None:
    """Its refresh failed, but it may still be live: it isn't passed over later."""
    from unittest.mock import AsyncMock

    monkeypatch.setenv("AUTH_MODE", "oidc")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "1/minute")
    svc = _lockout_service(sessions={_SESSION_TOKEN: {"id": 7}}, tokens={_GENERATED_TOKEN: {"id": 8}})
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    client, identity = ("192.0.2.10", 1), "ip:192.0.2.10"
    cookie = {"cookie": f"{SESSION_COOKIE_NAME}={_SESSION_TOKEN}"}
    assert (await middleware.dispatch(_request(headers=cookie, client=client), _unused_call_next)).status_code == 200
    svc.oidc_session_needs_refresh = lambda _session: True
    svc.oidc_session_was_refreshed_since = lambda _previous, _current: False
    svc.refresh_session_if_needed = AsyncMock(return_value=None)
    svc.revoke_oidc_session_by_id_for_request = AsyncMock(side_effect=RuntimeError("database unavailable"))
    both = {**cookie, "authorization": f"Bearer {_GENERATED_TOKEN}"}

    response = await middleware.dispatch(_request(headers=both, client=client), _unused_call_next)

    assert response.status_code == 200  # The Bearer behind it still authenticates, as outside a lockout.
    assert _kept(middleware, identity, (_SESSION_TOKEN, "session"))
    assert middleware._recent_pass(identity, (_GENERATED_TOKEN, "token")).failed_before == ()


@pytest.mark.parametrize("spent", [False, True])
@pytest.mark.asyncio
async def test_a_session_that_couldnt_be_revoked_stops_a_lockout_s_run(monkeypatch, spent) -> None:
    """It may still be live: the kept Bearer behind it doesn't authenticate the request in its place."""
    from unittest.mock import AsyncMock

    monkeypatch.setenv("AUTH_MODE", "oidc")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "1/minute")
    svc = _lockout_service(sessions={_SESSION_TOKEN: {"id": 7}}, tokens={_GENERATED_TOKEN: {"id": 8}})
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    client = ("192.0.2.10", 1)
    cookie = {"cookie": f"{SESSION_COOKIE_NAME}={_SESSION_TOKEN}"}
    bearer = {"authorization": f"Bearer {_GENERATED_TOKEN}"}
    for headers in (cookie, bearer):
        assert (
            await middleware.dispatch(_request(headers=headers, client=client), _unused_call_next)
        ).status_code == 200
    if spent:
        await _spend_lockout_budget(middleware, client=client)
    else:
        await _lock_out(middleware, client=client)
    svc.oidc_session_needs_refresh = lambda _session: True
    svc.oidc_session_was_refreshed_since = lambda _previous, _current: False
    svc.refresh_session_if_needed = AsyncMock(return_value=None)
    svc.revoke_oidc_session_by_id_for_request = AsyncMock(side_effect=RuntimeError("database unavailable"))
    looked_up = svc.get_user_by_token_for_request.await_count

    response = await middleware.dispatch(_request(headers={**cookie, **bearer}, client=client), _unused_call_next)

    assert response.status_code == 429
    assert svc.get_user_by_token_for_request.await_count == looked_up
    assert _kept(middleware, "ip:192.0.2.10", (_SESSION_TOKEN, "session"))


@pytest.mark.asyncio
async def test_a_session_that_couldnt_be_revoked_stops_the_run_if_the_window_reopens_meanwhile(monkeypatch) -> None:
    import time
    from unittest.mock import AsyncMock

    now = [1000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    monkeypatch.setenv("AUTH_MODE", "oidc")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "1/minute")
    hand_chosen = "configured-admin-token"
    svc = _lockout_service(sessions={_SESSION_TOKEN: {"id": 7}}, tokens={hand_chosen: {"id": 1}})
    svc.oidc_session_needs_refresh = lambda _session: True
    svc.oidc_session_was_refreshed_since = lambda _previous, _current: False

    async def failed_refresh(**_kwargs):
        now[0] += 61  # The window reopens while the refresh runs.
        return None

    svc.refresh_session_if_needed = AsyncMock(side_effect=failed_refresh)
    svc.revoke_oidc_session_by_id_for_request = AsyncMock(side_effect=RuntimeError("database unavailable"))
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    client = ("192.0.2.10", 1)
    await _lock_out(middleware, client=client)
    headers = {"cookie": f"{SESSION_COOKIE_NAME}={_SESSION_TOKEN}", "authorization": f"Bearer {hand_chosen}"}

    response = await middleware.dispatch(_request(headers=headers, client=client), _unused_call_next)

    assert response.status_code == 429
    assert hand_chosen not in [call.args[0] for call in svc.get_user_by_token_for_request.await_args_list]


@pytest.mark.asyncio
async def test_a_session_that_couldnt_be_revoked_alone_counts_nothing(monkeypatch) -> None:
    from unittest.mock import AsyncMock

    monkeypatch.setenv("AUTH_MODE", "oidc")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "1/minute")
    svc = _lockout_service(sessions={_SESSION_TOKEN: {"id": 7}})
    svc.oidc_session_needs_refresh = lambda _session: True
    svc.oidc_session_was_refreshed_since = lambda _previous, _current: False
    svc.refresh_session_if_needed = AsyncMock(return_value=None)
    svc.revoke_oidc_session_by_id_for_request = AsyncMock(side_effect=RuntimeError("database unavailable"))
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    client = ("192.0.2.10", 1)
    cookie = {"cookie": f"{SESSION_COOKIE_NAME}={_SESSION_TOKEN}"}

    answers = [
        (await middleware.dispatch(_request(headers=cookie, client=client), _unused_call_next)).status_code
        for _ in range(2)
    ]

    assert answers == [401, 401]
    assert svc.refresh_session_if_needed.await_count == 2  # Tried again: it may have recovered.
    assert not await middleware._auth_failure_limiter.is_limited(_request(client=client))


@pytest.mark.asyncio
async def test_a_chat_page_whose_session_lookup_fails_counts_a_refused_handoff_once(monkeypatch) -> None:
    from unittest.mock import AsyncMock

    monkeypatch.setenv("AUTH_MODE", "oidc")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "2/minute")
    svc = _lockout_service()
    svc.get_oidc_session_by_token_for_request = AsyncMock(side_effect=RuntimeError("pool closed"))
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    cookies = {SESSION_COOKIE_NAME: _SESSION_TOKEN, CHAINLIT_TOKEN_COOKIE_NAME: "or-" + "c" * 32}

    answers = [
        (await middleware.dispatch(_chainlit_lockout_request(cookies), _chainlit_page_reached)).status_code
        for _ in range(3)
    ]

    assert answers == [302, 302, 302]
    assert svc.get_oidc_session_by_token_for_request.await_count == 3  # The session is tried again each time.
    assert not await middleware._auth_failure_limiter.is_limited(_request(client=("192.0.2.10", 1)))


@pytest.mark.asyncio
async def test_a_failed_page_cookie_asks_for_a_login_once_the_lockout_budget_is_spent(monkeypatch) -> None:
    monkeypatch.setenv("AUTH_MODE", "oidc")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "1/minute")
    svc = _lockout_service()
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    client = ("192.0.2.10", 1)
    await _lock_out(middleware, client=client)
    cookies = [f"spray{index:038d}" for index in range(5)]

    for cookie in cookies:
        await middleware.dispatch(
            _request(path="/", headers={"cookie": f"{SESSION_COOKIE_NAME}={cookie}"}, client=client), _unused_call_next
        )
    assert await middleware._auth_failure_limiter.checks_exhausted(_request(client=client))
    again = await middleware.dispatch(
        _request(path="/", headers={"cookie": f"{SESSION_COOKIE_NAME}={cookies[0]}"}, client=client),
        _unused_call_next,
    )

    assert again.status_code == 302


async def _spend_lockout_budget(middleware, client=("192.0.2.10", 1)):
    """Lock the client out, then fail five generated tokens: five times the limit of 1."""
    await _lock_out(middleware, client=client)
    for index in range(5):
        await middleware.dispatch(
            _request(headers={"authorization": f"Bearer or-{index:032x}"}, client=client), _unused_call_next
        )
    assert await middleware._auth_failure_limiter.checks_exhausted(_request(client=client))


@pytest.mark.asyncio
async def test_users_already_working_keep_going_once_the_lockout_budget_is_spent(monkeypatch) -> None:
    """A spray from a shared address can't cut off the users already working behind it."""
    monkeypatch.setenv("AUTH_MODE", "token")
    monkeypatch.setenv("AUTH_TOKEN", "configured-admin-token")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "1/minute")
    active = "or-" + "a" * 32
    newcomer = "or-" + "b" * 32
    svc = _lockout_service(tokens={active: {"id": 7}, newcomer: {"id": 8}, "configured-admin-token": {"id": 1}})
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    client = ("192.0.2.10", 1)
    for token in (active, "configured-admin-token"):
        signed_in = await middleware.dispatch(
            _request(headers={"authorization": f"Bearer {token}"}, client=client), _unused_call_next
        )
        assert signed_in.status_code == 200

    await _spend_lockout_budget(middleware, client=client)
    answers = {
        token: (
            await middleware.dispatch(
                _request(headers={"authorization": f"Bearer {token}"}, client=client), _unused_call_next
            )
        ).status_code
        for token in (active, newcomer, "configured-admin-token")
    }

    # Only generated credentials are kept: a hand-set token waits for the window.
    assert answers == {active: 200, newcomer: 429, "configured-admin-token": 429}
    other_address = await middleware.dispatch(
        _request(headers={"authorization": f"Bearer {active}"}, client=("192.0.2.11", 1)), _unused_call_next
    )
    assert other_address.status_code == 200


@pytest.mark.asyncio
async def test_a_revoked_token_loses_its_pass_through_a_spent_lockout_budget(monkeypatch) -> None:
    monkeypatch.setenv("AUTH_MODE", "token")
    monkeypatch.setenv("AUTH_TOKEN", "configured-admin-token")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "1/minute")
    active = "or-" + "a" * 32
    tokens = {active: {"id": 7}}
    svc = _lockout_service(tokens=tokens)
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    client = ("192.0.2.10", 1)
    await middleware.dispatch(_request(headers={"authorization": f"Bearer {active}"}, client=client), _unused_call_next)
    await _spend_lockout_budget(middleware, client=client)

    del tokens[active]
    revoked = await middleware.dispatch(
        _request(headers={"authorization": f"Bearer {active}"}, client=client), _unused_call_next
    )
    tokens[active] = {"id": 7}
    lookups = svc.get_user_by_token_for_request.await_count
    again = await middleware.dispatch(
        _request(headers={"authorization": f"Bearer {active}"}, client=client), _unused_call_next
    )

    assert revoked.status_code == 429
    assert again.status_code == 429
    assert svc.get_user_by_token_for_request.await_count == lookups
    assert not _kept(middleware, "ip:192.0.2.10", (active, "token"))
    assert "ip:192.0.2.10" not in middleware._recently_authenticated
    assert middleware._recently_authenticated_count == 0


@pytest.mark.asyncio
async def test_a_chat_page_load_keeps_its_session_through_a_spent_lockout_budget(monkeypatch) -> None:
    monkeypatch.setenv("AUTH_MODE", "oidc")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "1/minute")
    svc = _lockout_service(sessions={_SESSION_TOKEN: {"id": 7}})
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    first = await middleware.dispatch(
        _chainlit_lockout_request({SESSION_COOKIE_NAME: _SESSION_TOKEN}), _chainlit_page_reached
    )
    await _spend_lockout_budget(middleware)

    again = await middleware.dispatch(
        _chainlit_lockout_request({SESSION_COOKIE_NAME: _SESSION_TOKEN}), _chainlit_page_reached
    )

    assert [first.status_code, again.status_code] == [200, 200]


@pytest.mark.asyncio
async def test_a_chat_handoff_token_behind_a_stale_session_keeps_working_through_a_spent_budget(monkeypatch) -> None:
    monkeypatch.setenv("AUTH_MODE", "oidc")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "1/minute")
    handoff = "or-" + "a" * 32
    svc = _lockout_service(tokens={handoff: {"id": 7}})
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    cookies = {SESSION_COOKIE_NAME: "stale" + "0123456789" * 3 + "abcdefgh", CHAINLIT_TOKEN_COOKIE_NAME: handoff}
    first = await middleware.dispatch(_chainlit_lockout_request(cookies), _chainlit_page_reached)
    await _spend_lockout_budget(middleware)

    again = await middleware.dispatch(_chainlit_lockout_request(cookies), _chainlit_page_reached)

    assert [first.status_code, again.status_code] == [200, 200]


@pytest.mark.asyncio
async def test_the_lockout_pass_lasts_two_windows_from_the_last_success(monkeypatch) -> None:
    monkeypatch.setenv("AUTH_MODE", "token")
    monkeypatch.setenv("AUTH_TOKEN", "configured-admin-token")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "1/minute")
    active = "or-" + "a" * 32
    svc = _lockout_service(tokens={active: {"id": 7}})
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    client = ("192.0.2.10", 1)
    now = [5000.0]
    monkeypatch.setattr(auth_module.time, "monotonic", lambda: now[0])
    await middleware.dispatch(_request(headers={"authorization": f"Bearer {active}"}, client=client), _unused_call_next)
    await _spend_lockout_budget(middleware, client=client)

    now[0] = 5100.0  # A success refreshes the pass: it now lasts until 5220.
    refreshed = await middleware.dispatch(
        _request(headers={"authorization": f"Bearer {active}"}, client=client), _unused_call_next
    )
    now[0] = 5200.0
    still = await middleware.dispatch(
        _request(headers={"authorization": f"Bearer {active}"}, client=client), _unused_call_next
    )
    now[0] = 5321.0
    expired = await middleware.dispatch(
        _request(headers={"authorization": f"Bearer {active}"}, client=client), _unused_call_next
    )

    assert [refreshed.status_code, still.status_code, expired.status_code] == [200, 200, 429]


def _pass_middleware(monkeypatch, cap: int, tokens):
    monkeypatch.setenv("AUTH_MODE", "token")
    monkeypatch.setenv("AUTH_TOKEN", "configured-admin-token")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    assert auth_module._RECENT_AUTHENTICATED_CACHE_MAX_ENTRIES == 16384
    monkeypatch.setattr(auth_module, "_RECENT_AUTHENTICATED_CACHE_MAX_ENTRIES", cap)
    svc = _lockout_service(tokens={token: {"id": index} for index, token in enumerate(tokens)})
    return AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)


def _kept(middleware, identity: str, credential) -> bool:
    return middleware._recent_pass(identity, credential) is not None


async def _succeed(middleware, token: str, host: str) -> None:
    response = await middleware.dispatch(
        _request(headers={"authorization": f"Bearer {token}"}, client=(host, 1)), _unused_call_next
    )
    assert response.status_code == 200


@pytest.mark.asyncio
async def test_the_lockout_pass_keeps_an_address_s_most_recent_successes(monkeypatch) -> None:
    a, b, c = (f"or-{index:032x}" for index in (101, 102, 103))
    middleware = _pass_middleware(monkeypatch, 2, (a, b, c))

    for token in (a, b, a, c):  # The second success moves a past b.
        await _succeed(middleware, token, "192.0.2.10")

    kept = [_kept(middleware, "ip:192.0.2.10", (token, "token")) for token in (a, b, c)]
    assert kept == [True, False, True]


@pytest.mark.asyncio
async def test_the_lockout_pass_gives_way_at_the_address_quiet_longest(monkeypatch) -> None:
    """Successes elsewhere can't push out an address whose users are active."""
    a, b, c, d = (f"or-{index:032x}" for index in (101, 102, 103, 104))
    middleware = _pass_middleware(monkeypatch, 3, (a, b, c, d))

    await _succeed(middleware, a, "192.0.2.10")
    await _succeed(middleware, b, "192.0.2.11")
    await _succeed(middleware, a, "192.0.2.10")
    await _succeed(middleware, c, "192.0.2.12")
    await _succeed(middleware, d, "192.0.2.12")

    assert _kept(middleware, "ip:192.0.2.10", (a, "token"))
    assert not _kept(middleware, "ip:192.0.2.11", (b, "token"))
    assert middleware._recently_authenticated_count == 3
    assert list(middleware._recently_authenticated) == ["ip:192.0.2.10", "ip:192.0.2.12"]


@pytest.mark.asyncio
async def test_a_spent_lockout_budget_checks_only_the_leading_credentials_that_authenticated(monkeypatch) -> None:
    """A later credential can't authenticate past an earlier one that isn't checked."""
    monkeypatch.setenv("AUTH_MODE", "oidc")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "1/minute")
    fresh = "fresh" + "0123456789" * 3 + "abcdefgh"
    svc = _lockout_service(sessions={_SESSION_TOKEN: {"id": 7}, fresh: {"id": 8}})
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    client = ("192.0.2.10", 1)
    await middleware.dispatch(
        _request(headers={"authorization": f"Bearer {_SESSION_TOKEN}"}, client=client), _unused_call_next
    )
    await _spend_lockout_budget(middleware, client=client)

    behind_fresh_cookie = await middleware.dispatch(
        _request(
            headers={"cookie": f"{SESSION_COOKIE_NAME}={fresh}", "authorization": f"Bearer {_SESSION_TOKEN}"},
            client=client,
        ),
        _unused_call_next,
    )
    alone = await middleware.dispatch(
        _request(headers={"authorization": f"Bearer {_SESSION_TOKEN}"}, client=client), _unused_call_next
    )

    assert behind_fresh_cookie.status_code == 429
    assert alone.status_code == 200


@pytest.mark.asyncio
async def test_a_kept_cookie_that_fails_on_a_page_asks_for_a_login_on_reload_too(monkeypatch) -> None:
    monkeypatch.setenv("AUTH_MODE", "oidc")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "1/minute")
    sessions = {_SESSION_TOKEN: {"id": 7}}
    svc = _lockout_service(sessions=sessions)
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    client = ("192.0.2.10", 1)
    page = _request(path="/", headers={"cookie": f"{SESSION_COOKIE_NAME}={_SESSION_TOKEN}"}, client=client)
    assert (await middleware.dispatch(page, _unused_call_next)).status_code == 200
    await _spend_lockout_budget(middleware, client=client)

    del sessions[_SESSION_TOKEN]  # The session expires during the spray.
    answers = [
        (
            await middleware.dispatch(
                _request(path="/", headers={"cookie": f"{SESSION_COOKIE_NAME}={_SESSION_TOKEN}"}, client=client),
                _unused_call_next,
            )
        ).status_code
        for _ in range(2)
    ]

    assert answers == [302, 302]


@pytest.mark.asyncio
async def test_nothing_to_check_during_the_lockout_isnt_counted_and_a_page_still_asks_for_a_login(monkeypatch) -> None:
    monkeypatch.setenv("AUTH_MODE", "oidc")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "1/minute")
    svc = _lockout_service()
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    client = ("192.0.2.10", 1)
    limiter = middleware._auth_failure_limiter
    await _lock_out(middleware, client=client)

    missing = await middleware.dispatch(_request(client=client), _unused_call_next)
    stats = await limiter._limiter.get_window_stats(limiter._lockout_limit, "auth-lockout", "ip:192.0.2.10")
    assert missing.status_code == 429
    assert stats.remaining == limiter._lockout_limit.amount

    for index in range(5):
        await middleware.dispatch(
            _request(headers={"authorization": f"Bearer or-{index:032x}"}, client=client), _unused_call_next
        )
    assert await limiter.checks_exhausted(_request(client=client))
    page = await middleware.dispatch(_request(path="/", client=client), _unused_call_next)
    assert page.status_code == 302


@pytest.mark.asyncio
async def test_a_failed_credential_isnt_taken_for_the_same_value_sent_as_another_kind(monkeypatch) -> None:
    monkeypatch.setenv("AUTH_MODE", "oidc")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "2/minute")
    svc = _lockout_service(tokens={_GENERATED_TOKEN: {"id": 7}})
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)

    as_session = await middleware.dispatch(
        _chainlit_lockout_request({SESSION_COOKIE_NAME: _GENERATED_TOKEN}), _chainlit_page_reached
    )
    as_token = await middleware.dispatch(
        _chainlit_lockout_request({CHAINLIT_TOKEN_COOKIE_NAME: _GENERATED_TOKEN}), _chainlit_page_reached
    )

    assert as_session.status_code == 302
    assert as_token.status_code == 200


@pytest.mark.asyncio
async def test_an_oidc_bearer_user_token_keeps_its_pass_through_a_spent_lockout_budget(monkeypatch) -> None:
    """In OIDC mode a Bearer is tried as a session first: the same secret doesn't stop its own pass."""
    monkeypatch.setenv("AUTH_MODE", "oidc")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "1/minute")
    active = "or-" + "a" * 32
    svc = _lockout_service(tokens={active: {"id": 7}})
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    client = ("192.0.2.10", 1)
    first = await middleware.dispatch(
        _request(headers={"authorization": f"Bearer {active}"}, client=client), _unused_call_next
    )
    await _spend_lockout_budget(middleware, client=client)
    # Without the session attempt kept as failing before it: the same value is enough.
    entries = middleware._recently_authenticated["ip:192.0.2.10"]
    key = middleware._credential_key((active, "token"))
    entries[key] = entries[key]._replace(failed_before=())

    again = await middleware.dispatch(
        _request(headers={"authorization": f"Bearer {active}"}, client=client), _unused_call_next
    )

    assert [first.status_code, again.status_code] == [200, 200]


@pytest.mark.asyncio
async def test_a_cookie_that_failed_lately_doesnt_stop_a_kept_bearer_once_the_budget_is_spent(monkeypatch) -> None:
    monkeypatch.setenv("AUTH_MODE", "oidc")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "1/minute")
    stale = "stale" + "0123456789" * 3 + "abcdefgh"
    svc = _lockout_service(sessions={_SESSION_TOKEN: {"id": 7}})
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    client = ("192.0.2.10", 1)
    both = {"cookie": f"{SESSION_COOKIE_NAME}={stale}", "authorization": f"Bearer {_SESSION_TOKEN}"}
    # The stale cookie fails, then the Bearer authenticates: both are noted.
    assert (await middleware.dispatch(_request(headers=both, client=client), _unused_call_next)).status_code == 200
    await _spend_lockout_budget(middleware, client=client)

    again = await middleware.dispatch(_request(headers=both, client=client), _unused_call_next)

    assert again.status_code == 200
    held = middleware._recent_pass("ip:192.0.2.10", (_SESSION_TOKEN, "session"))
    assert held.failed_before == (middleware._credential_key((stale, "session")),)


@pytest.mark.asyncio
async def test_nothing_is_kept_for_a_lockout_while_rate_limiting_is_off(monkeypatch) -> None:
    monkeypatch.setenv("AUTH_MODE", "token")
    monkeypatch.setenv("AUTH_TOKEN", "configured-admin-token")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "false")
    active = "or-" + "a" * 32
    svc = _lockout_service(tokens={active: {"id": 7}})
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)

    for token in (active, "or-" + "b" * 32):
        await middleware.dispatch(
            _request(headers={"authorization": f"Bearer {token}"}, client=("192.0.2.10", 1)), _unused_call_next
        )

    assert middleware._recently_authenticated_count == 0
    assert not middleware._recently_authenticated


@pytest.mark.asyncio
async def test_expired_passes_are_cleared_from_the_count(monkeypatch) -> None:
    monkeypatch.setenv("AUTH_MODE", "token")
    monkeypatch.setenv("AUTH_TOKEN", "configured-admin-token")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "1/minute")
    a, b, c = (f"or-{index:032x}" for index in (101, 102, 103))
    svc = _lockout_service(tokens={a: {"id": 1}, b: {"id": 2}, c: {"id": 3}})
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    now = [5000.0]
    monkeypatch.setattr(auth_module.time, "monotonic", lambda: now[0])
    await _succeed(middleware, a, "192.0.2.10")
    await _succeed(middleware, c, "192.0.2.11")

    now[0] = 5121.0  # Both have expired: a success anywhere clears them, and their addresses.
    await _succeed(middleware, b, "192.0.2.10")
    assert middleware._recently_authenticated_count == 1
    assert list(middleware._recently_authenticated) == ["ip:192.0.2.10"]
    assert list(middleware._recently_authenticated["ip:192.0.2.10"]) == [(middleware._token_fingerprint(b), "token")]

    # Looking up an expired pass clears it, and its address with it.
    now[0] = 5242.0
    assert not _kept(middleware, "ip:192.0.2.10", (b, "token"))
    assert middleware._recently_authenticated_count == 0
    assert not middleware._recently_authenticated


@pytest.mark.asyncio
async def test_expired_passes_go_before_a_live_one_at_the_cap(monkeypatch) -> None:
    a, b, c, d = (f"or-{index:032x}" for index in (101, 102, 103, 104))
    middleware = _pass_middleware(monkeypatch, 3, (a, b, c, d))
    now = [5000.0]
    monkeypatch.setattr(auth_module.time, "monotonic", lambda: now[0])
    await _succeed(middleware, a, "192.0.2.10")
    now[0] = 5050.0
    await _succeed(middleware, b, "192.0.2.11")
    now[0] = 5100.0
    await _succeed(middleware, c, "192.0.2.10")  # Moves 192.0.2.10 past 192.0.2.11, a with it.

    now[0] = 5130.0  # a has expired, b hasn't.
    await _succeed(middleware, d, "192.0.2.12")

    kept = [_kept(middleware, host, (token, "token")) for host, token in (("ip:192.0.2.11", b), ("ip:192.0.2.10", c))]
    assert kept == [True, True]
    assert _kept(middleware, "ip:192.0.2.12", (d, "token"))
    assert middleware._recently_authenticated_count == 3


def test_a_pass_keeps_the_credentials_that_failed_before_it(monkeypatch) -> None:
    monkeypatch.setenv("AUTH_MODE", "token")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "1/minute")
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: None)
    identity = "ip:192.0.2.10"
    kept, a, b, c, d, e = (f"or-{index:032x}" for index in range(100, 106))

    def failed_before():
        return middleware._recent_pass(identity, (kept, "token")).failed_before

    def keys(*tokens):
        return tuple(middleware._credential_key((token, "token")) for token in tokens)

    middleware._note_success(identity, (kept, "token"), [(a, "token")])
    assert failed_before() == keys(a)
    middleware._note_success(identity, (kept, "token"), [])  # A later success keeps them.
    assert failed_before() == keys(a)
    middleware._note_success(identity, (kept, "token"), [(b, "token"), (c, "token"), (d, "token"), (e, "token")])
    assert failed_before() == keys(b, c, d, e)  # Up to four, the latest kept.
    middleware._note_success(identity, (kept, "token"), [(b, "token")])
    assert failed_before() == keys(c, d, e, b)  # Failing again moves it last.
    middleware._note_success(identity, (kept, "token"), [(a, "token")])
    assert failed_before() == keys(d, e, b, a)
    middleware._note_success(identity, (kept, "token"), [(kept, "session")])
    assert failed_before() == keys(d, e, b, a)  # The same secret as another kind holds no identity.

    middleware._note_failure(identity, (kept, "token"))
    assert identity not in middleware._recently_authenticated
    assert middleware._recently_authenticated_count == 0


def test_failures_add_nothing_to_the_lockout_memory_and_push_out_no_pass(monkeypatch) -> None:
    monkeypatch.setenv("AUTH_MODE", "token")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "1/minute")
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: None)
    monkeypatch.setattr(auth_module, "_RECENT_AUTHENTICATED_CACHE_MAX_ENTRIES", 2)
    loopback, other = "ip:127.0.0.1", "ip:192.0.2.10"
    chat_user, user = "or-" + "a" * 32, "or-" + "b" * 32
    middleware._note_success(loopback, (chat_user, "token"), [])
    middleware._note_success(other, (user, "token"), [])

    for index in range(20000):
        middleware._note_failure((loopback, other)[index % 2], (f"or-{index:032x}", "session"))

    assert _kept(middleware, loopback, (chat_user, "token"))
    assert _kept(middleware, other, (user, "token"))
    assert middleware._recently_authenticated_count == 2


@pytest.mark.asyncio
async def test_a_kept_bearer_behind_a_stale_cookie_outlasts_a_spray_from_other_addresses(monkeypatch) -> None:
    monkeypatch.setenv("AUTH_MODE", "oidc")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "1/minute")
    stale = "stale" + "0123456789" * 3 + "abcdefgh"
    svc = _lockout_service(sessions={_SESSION_TOKEN: {"id": 7}})
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    client = ("192.0.2.10", 1)
    both = {"cookie": f"{SESSION_COOKIE_NAME}={stale}", "authorization": f"Bearer {_SESSION_TOKEN}"}
    assert (await middleware.dispatch(_request(headers=both, client=client), _unused_call_next)).status_code == 200
    await _spend_lockout_budget(middleware, client=client)

    for index in range(1100):
        await middleware.dispatch(
            _request(
                headers={"authorization": f"Bearer or-{index:032x}"}, client=(f"198.51.{index // 256}.{index % 256}", 1)
            ),
            _unused_call_next,
        )
    again = await middleware.dispatch(_request(headers=both, client=client), _unused_call_next)

    assert again.status_code == 200


@pytest.mark.asyncio
async def test_a_lockout_passes_over_a_hand_set_cookie_that_failed_to_reach_a_kept_bearer(monkeypatch) -> None:
    """As a spent budget does: the cookie holds no identity to put first."""
    monkeypatch.setenv("AUTH_MODE", "oidc")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "1/minute")
    svc = _lockout_service(sessions={_SESSION_TOKEN: {"id": 7}})
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    client = ("192.0.2.10", 1)

    def headers(cookie):
        return {"cookie": f"{SESSION_COOKIE_NAME}={cookie}", "authorization": f"Bearer {_SESSION_TOKEN}"}

    first = await middleware.dispatch(_request(headers=headers("junk"), client=client), _unused_call_next)
    await _lock_out(middleware, client=client)

    known = await middleware.dispatch(_request(headers=headers("junk"), client=client), _unused_call_next)
    unknown = await middleware.dispatch(_request(headers=headers("other-junk"), client=client), _unused_call_next)

    assert [first.status_code, known.status_code, unknown.status_code] == [200, 200, 429]
    looked_up = [call.args[0] for call in svc.get_oidc_session_by_token_for_request.await_args_list]
    assert looked_up.count("junk") == 1  # Before the lockout only.


@pytest.mark.asyncio
async def test_a_failed_credential_sent_with_another_is_checked_and_counted_again(monkeypatch) -> None:
    """The failed set is remembered, not each credential in it."""
    monkeypatch.setenv("AUTH_MODE", "oidc")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "5/minute")
    stale = "stale" + "0123456789" * 3 + "abcdefgh"
    svc = _lockout_service()
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    client = ("192.0.2.10", 1)
    limiter = middleware._auth_failure_limiter
    cookie = {"cookie": f"{SESSION_COOKIE_NAME}={stale}"}
    with_bearer = {**cookie, "authorization": "Bearer hand-chosen-guess"}

    for headers in (cookie, cookie, with_bearer):
        assert (
            await middleware.dispatch(_request(headers=headers, client=client), _unused_call_next)
        ).status_code == 401

    looked_up = [call.args[0] for call in svc.get_oidc_session_by_token_for_request.await_args_list]
    assert looked_up.count(stale) == 2
    stats = await limiter._limiter.get_window_stats(limiter._limit, "auth-failure", "ip:192.0.2.10")
    assert stats.remaining == 3


@pytest.mark.parametrize("spent", [False, True])
@pytest.mark.asyncio
async def test_a_generated_cookie_that_failed_before_a_kept_bearer_is_passed_over_once_the_budget_is_spent(
    monkeypatch, spent
) -> None:
    """Until then, the lockout checks it again, as any generated credential."""
    monkeypatch.setenv("AUTH_MODE", "oidc")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "1/minute")
    stale = "stale" + "0123456789" * 3 + "abcdefgh"
    svc = _lockout_service(sessions={_SESSION_TOKEN: {"id": 7}})
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    client = ("192.0.2.10", 1)
    both = {"cookie": f"{SESSION_COOKIE_NAME}={stale}", "authorization": f"Bearer {_SESSION_TOKEN}"}
    assert (await middleware.dispatch(_request(headers=both, client=client), _unused_call_next)).status_code == 200
    if spent:
        await _spend_lockout_budget(middleware, client=client)
    else:
        await _lock_out(middleware, client=client)

    again = await middleware.dispatch(_request(headers=both, client=client), _unused_call_next)

    assert again.status_code == 200
    looked_up = [call.args[0] for call in svc.get_oidc_session_by_token_for_request.await_args_list]
    assert looked_up.count(stale) == (1 if spent else 2)


@pytest.mark.asyncio
async def test_a_skipped_stale_cookie_doesnt_block_a_kept_bearer_however_long_the_spray(monkeypatch) -> None:
    monkeypatch.setenv("AUTH_MODE", "oidc")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "1/minute")
    stale = "stale" + "0123456789" * 3 + "abcdefgh"
    svc = _lockout_service(sessions={_SESSION_TOKEN: {"id": 7}})
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    client = ("192.0.2.10", 1)
    both = {"cookie": f"{SESSION_COOKIE_NAME}={stale}", "authorization": f"Bearer {_SESSION_TOKEN}"}
    assert (await middleware.dispatch(_request(headers=both, client=client), _unused_call_next)).status_code == 200
    await _spend_lockout_budget(middleware, client=client)
    # The limiter's buckets stay full (the spray goes on); the caches' clock moves.
    now = [auth_module.time.monotonic()]
    monkeypatch.setattr(auth_module.time, "monotonic", lambda: now[0])

    answers = []
    for _ in range(4):
        now[0] += 50
        answers.append(
            (await middleware.dispatch(_request(headers=both, client=client), _unused_call_next)).status_code
        )

    assert answers == [200, 200, 200, 200]


@pytest.mark.asyncio
async def test_a_kept_bearer_session_that_fails_on_a_page_asks_for_a_login_on_reload_too(monkeypatch) -> None:
    """The Bearer is tried as two kinds: the failure is noted as the next request looks it up."""
    monkeypatch.setenv("AUTH_MODE", "oidc")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "1/minute")
    sessions = {_SESSION_TOKEN: {"id": 7}}
    svc = _lockout_service(sessions=sessions)
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    client = ("192.0.2.10", 1)
    page = {"authorization": f"Bearer {_SESSION_TOKEN}"}
    assert (
        await middleware.dispatch(_request(path="/", headers=page, client=client), _unused_call_next)
    ).status_code == 200
    await _spend_lockout_budget(middleware, client=client)

    del sessions[_SESSION_TOKEN]
    answers = [
        (await middleware.dispatch(_request(path="/", headers=page, client=client), _unused_call_next)).status_code
        for _ in range(2)
    ]

    assert answers == [302, 302]


@pytest.mark.parametrize("limit", ["7/30 seconds", "20/minute", "20/2 hours"])
def test_lockout_buckets_share_the_failure_window(monkeypatch, limit) -> None:
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", limit)
    limiter = AuthFailureRateLimiter()

    assert limiter._lockout_limit.get_expiry() == limiter._limit.get_expiry()
    assert limiter._lockout_limit.amount == 5 * limiter._limit.amount
    assert limiter._loopback_lockout_limit.get_expiry() == limiter._limit.get_expiry()
    assert limiter._loopback_lockout_limit.amount == 50 * limiter._limit.amount


@pytest.mark.asyncio
async def test_lockout_refreshes_a_session_once_for_concurrent_requests(monkeypatch) -> None:
    import asyncio
    from datetime import timedelta
    from unittest.mock import AsyncMock

    from services.auth.refresh import session_was_refreshed_since
    from services.auth.session_tokens import session_now

    monkeypatch.setenv("AUTH_MODE", "oidc")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "1/minute")
    started = asyncio.Event()
    release = asyncio.Event()
    stored = {
        "id": 3,
        "user_id": 7,
        "fresh": False,
        "last_refresh_at": session_now() - timedelta(minutes=1),
        "access_token_expires_at": session_now() + timedelta(seconds=30),
    }

    async def refresh(*, session, enc_key):
        started.set()
        await release.wait()
        stored["fresh"] = True
        stored["last_refresh_at"] = session_now()
        stored["access_token_expires_at"] = session_now() + timedelta(hours=1)
        return stored.copy()

    svc = _lockout_service()
    svc.get_oidc_session_by_token_for_request = AsyncMock(side_effect=lambda _token: stored.copy())
    svc.oidc_session_needs_refresh = lambda session: not session["fresh"]
    svc.oidc_session_was_refreshed_since = session_was_refreshed_since
    svc.refresh_session_if_needed = AsyncMock(side_effect=refresh)
    svc.revoke_oidc_session_by_id_for_request = AsyncMock()
    svc.get_user_for_request = AsyncMock(return_value={"id": 7})
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    await _lock_out(middleware)
    request = _request(headers={"cookie": f"{SESSION_COOKIE_NAME}={_SESSION_TOKEN}"}, client=("192.0.2.10", 1))

    tasks = [asyncio.create_task(middleware.dispatch(request, _unused_call_next)) for _ in range(2)]
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        release.set()
        responses = await asyncio.wait_for(asyncio.gather(*tasks), timeout=5)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    assert [response.status_code for response in responses] == [200, 200]
    svc.refresh_session_if_needed.assert_awaited_once()
    svc.revoke_oidc_session_by_id_for_request.assert_not_awaited()
    assert middleware._credential_locks == {}


def _held_lookup_service(valid=()):
    """A service whose token lookups wait for ``release`` to be set."""
    from unittest.mock import AsyncMock

    svc = _lockout_service()
    release = asyncio.Event()
    looked_up = []

    async def lookup(token):
        looked_up.append(token)
        await release.wait()
        return {"id": 1} if token in valid else None

    svc.get_user_by_token_for_request = AsyncMock(side_effect=lookup)
    return svc, release, looked_up


def _token_request(token, client=("192.0.2.10", 1)):
    return _request(headers={"authorization": f"Bearer {token}"}, client=client)


@pytest.mark.asyncio
async def test_requests_sent_at_once_dont_check_more_hand_chosen_tokens_than_the_limit(monkeypatch) -> None:
    monkeypatch.setenv("AUTH_MODE", "token")
    monkeypatch.setenv("AUTH_TOKEN", "x")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "2/minute")
    svc, release, looked_up = _held_lookup_service()
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    storage = middleware._auth_failure_limiter._limiter
    count = storage.hit

    async def yielding_hit(*args, **kwargs):
        await asyncio.sleep(0)  # As a networked storage does: the checks waiting run meanwhile.
        return await count(*args, **kwargs)

    monkeypatch.setattr(storage, "hit", yielding_hit)

    requests = [
        asyncio.ensure_future(middleware.dispatch(_token_request(f"guess-{index}"), _unused_call_next))
        for index in range(50)
    ]
    await asyncio.sleep(0)
    release.set()
    statuses = [response.status_code for response in await asyncio.gather(*requests)]

    assert len(looked_up) == 2
    assert sorted(statuses) == [403, 403] + [429] * 48
    assert middleware._auth_failure_limiter._checks == {}


@pytest.mark.asyncio
async def test_a_valid_hand_chosen_token_sent_many_times_at_once_waits_its_turn(monkeypatch) -> None:
    monkeypatch.setenv("AUTH_MODE", "token")
    monkeypatch.setenv("AUTH_TOKEN", "x")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "2/minute")
    svc, release, looked_up = _held_lookup_service(valid={"hand-chosen-admin"})
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)

    requests = [
        asyncio.ensure_future(middleware.dispatch(_token_request("hand-chosen-admin"), _unused_call_next))
        for _ in range(30)
    ]
    for _ in range(3):
        await asyncio.sleep(0)
    assert len(looked_up) == 2  # As many at once as failures are left.
    release.set()
    statuses = [response.status_code for response in await asyncio.gather(*requests)]

    assert statuses == [200] * 30
    assert len(looked_up) == 30
    assert middleware._auth_failure_limiter._checks == {}


@pytest.mark.asyncio
async def test_past_the_waiting_cap_a_hand_chosen_token_is_answered_as_locked_out(monkeypatch) -> None:
    from api.middleware.auth import _MAX_WAITING_CHECKS

    monkeypatch.setenv("AUTH_MODE", "token")
    monkeypatch.setenv("AUTH_TOKEN", "x")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "1/minute")
    svc, release, looked_up = _held_lookup_service(valid={"hand-chosen-admin"})
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)

    running = asyncio.ensure_future(middleware.dispatch(_token_request("hand-chosen-admin"), _unused_call_next))
    await asyncio.sleep(0)
    waiting = [
        asyncio.ensure_future(middleware.dispatch(_token_request("hand-chosen-admin"), _unused_call_next))
        for _ in range(_MAX_WAITING_CHECKS)
    ]
    await asyncio.sleep(0)
    beyond = await middleware.dispatch(_token_request("hand-chosen-admin"), _unused_call_next)

    assert beyond.status_code == 429
    assert beyond.headers["Retry-After"] == "1"  # Not locked out: a check settles in moments.
    assert len(looked_up) == 1
    release.set()
    statuses = [response.status_code for response in await asyncio.gather(running, *waiting)]
    assert statuses == [200] * (_MAX_WAITING_CHECKS + 1)
    assert middleware._auth_failure_limiter._checks == {}


@pytest.mark.asyncio
async def test_generated_tokens_dont_wait_behind_a_hand_chosen_check(monkeypatch) -> None:
    monkeypatch.setenv("AUTH_MODE", "token")
    monkeypatch.setenv("AUTH_TOKEN", "x")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "1/minute")
    svc, release, looked_up = _held_lookup_service(valid={_GENERATED_TOKEN})
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)

    hand_chosen = asyncio.ensure_future(middleware.dispatch(_token_request("guess"), _unused_call_next))
    await asyncio.sleep(0)
    generated = asyncio.ensure_future(middleware.dispatch(_token_request(_GENERATED_TOKEN), _unused_call_next))
    for _ in range(3):
        await asyncio.sleep(0)

    assert looked_up == ["guess", _GENERATED_TOKEN]
    release.set()
    assert [(await hand_chosen).status_code, (await generated).status_code] == [403, 200]


@pytest.mark.asyncio
async def test_a_cancelled_check_gives_its_failure_back(monkeypatch) -> None:
    monkeypatch.setenv("AUTH_MODE", "token")
    monkeypatch.setenv("AUTH_TOKEN", "x")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "1/minute")
    svc, release, looked_up = _held_lookup_service(valid={"hand-chosen-admin"})
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)

    running = asyncio.ensure_future(middleware.dispatch(_token_request("guess"), _unused_call_next))
    await asyncio.sleep(0)
    queued = asyncio.ensure_future(middleware.dispatch(_token_request("hand-chosen-admin"), _unused_call_next))
    await asyncio.sleep(0)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    for _ in range(3):
        await asyncio.sleep(0)

    assert looked_up == ["guess", "hand-chosen-admin"]
    release.set()
    assert (await queued).status_code == 200
    assert middleware._auth_failure_limiter._checks == {}


@pytest.mark.asyncio
async def test_chat_pages_sent_at_once_dont_check_more_hand_chosen_handoffs_than_the_limit(monkeypatch) -> None:
    monkeypatch.setenv("AUTH_MODE", "oidc")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "2/minute")
    svc, release, looked_up = _held_lookup_service()
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)

    def page(token):
        headers = {"cookie": f"{CHAINLIT_TOKEN_COOKIE_NAME}={token}", "accept": "text/html"}
        return _request(headers=headers, path="/chainlit/", client=("192.0.2.10", 1))

    requests = [
        asyncio.ensure_future(middleware.dispatch(page(f"guess-{index}"), _unused_call_next)) for index in range(20)
    ]
    await asyncio.sleep(0)
    release.set()
    await asyncio.gather(*requests)

    assert len(looked_up) == 2
    assert middleware._auth_failure_limiter._checks == {}


@pytest.mark.asyncio
async def test_a_request_resumed_as_the_window_reopens_waits_for_no_failure_another_holds(monkeypatch) -> None:
    """The credentials the lockout left out are checked only with a failure held for them."""
    import time
    from unittest.mock import AsyncMock

    now = [1000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    monkeypatch.setenv("AUTH_MODE", "oidc")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "1/minute")
    svc, release_tokens, looked_up = _held_lookup_service()
    release_session = asyncio.Event()

    stale = "stale" + "0123456789" * 3 + "abcdefgh"

    async def session_lookup(token):
        if token == stale:
            await release_session.wait()
        return None

    svc.get_oidc_session_by_token_for_request = AsyncMock(side_effect=session_lookup)
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    client = ("192.0.2.10", 1)
    await _lock_out(middleware, client=client)
    resumed = asyncio.ensure_future(
        middleware.dispatch(
            _request(
                headers={"cookie": f"{SESSION_COOKIE_NAME}={stale}", "authorization": "Bearer hand-chosen-left-out"},
                client=client,
            ),
            _unused_call_next,
        )
    )
    await asyncio.sleep(0)
    now[0] += 61  # The window reopens while the cookie is checked...
    holder = asyncio.ensure_future(middleware.dispatch(_token_request("hand-chosen-holder"), _unused_call_next))
    for _ in range(3):
        await asyncio.sleep(0)
    assert looked_up == ["hand-chosen-holder"]  # ...and another request holds its one failure.

    release_session.set()
    for _ in range(3):
        await asyncio.sleep(0)
    release_tokens.set()
    answer, _ = await asyncio.gather(resumed, holder)

    assert "hand-chosen-left-out" not in looked_up
    # Never checked, so not refused: a 401 would make the Admin UI drop it.
    assert answer.status_code == 429
    assert middleware._auth_failure_limiter._checks == {}


@pytest.mark.asyncio
async def test_a_lockout_that_checked_every_credential_is_refused_if_the_window_reopens_meanwhile(monkeypatch) -> None:
    """Nothing was left out: the refusal stands, as a 401, not a 429 asking for a retry."""
    import time
    from unittest.mock import AsyncMock

    now = [1000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    monkeypatch.setenv("AUTH_MODE", "oidc")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "1/minute")
    svc = _lockout_service()

    async def stale_session(_token):
        now[0] += 61  # The window reopens while the lookup runs.
        return None

    svc.get_oidc_session_by_token_for_request = AsyncMock(side_effect=stale_session)
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    client = ("192.0.2.10", 1)
    await _lock_out(middleware, client=client)
    headers = {"cookie": f"{SESSION_COOKIE_NAME}={_SESSION_TOKEN}"}

    response = await middleware.dispatch(_request(headers=headers, client=client), _unused_call_next)

    assert response.status_code == 401


@pytest.mark.asyncio
async def test_a_waiting_check_resumes_as_a_failure_expires_while_another_check_runs(monkeypatch) -> None:
    monkeypatch.setenv("AUTH_MODE", "token")
    monkeypatch.setenv("AUTH_TOKEN", "x")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "2/second")
    svc, release, looked_up = _held_lookup_service(valid={"hand-chosen-admin"})
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    limiter = middleware._auth_failure_limiter
    await limiter.record_failure(_token_request("earlier"))  # One failure left in the window.

    running = asyncio.ensure_future(middleware.dispatch(_token_request("hand-chosen-admin"), _unused_call_next))
    queued = asyncio.ensure_future(middleware.dispatch(_token_request("hand-chosen-admin"), _unused_call_next))
    for _ in range(3):
        await asyncio.sleep(0)
    assert len(looked_up) == 1  # The second waits for the one failure left.

    async def second_lookup_started() -> None:
        while len(looked_up) < 2:
            await asyncio.sleep(0.05)

    # The earlier failure expires within the second: the queued check runs
    # while the first one still holds its failure.
    await asyncio.wait_for(second_lookup_started(), timeout=3)
    assert not running.done()
    release.set()
    assert [(await running).status_code, (await queued).status_code] == [200, 200]
    assert limiter._checks == {}


@pytest.mark.asyncio
async def test_a_check_waiting_with_no_failure_in_the_window_sleeps_until_one_settles(monkeypatch) -> None:
    """No failure can expire to free one: the waiter is woken by a check settling, not by a timer.

    The storage keeps a failure past its window until it next sweeps, and reports
    its reset time, already past, as the window's: waiting for it would spin.
    """
    monkeypatch.setenv("AUTH_MODE", "token")
    monkeypatch.setenv("AUTH_TOKEN", "x")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "1/second")
    svc, release, _looked_up = _held_lookup_service(valid={"hand-chosen-admin"})
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    limiter = middleware._auth_failure_limiter
    await limiter.record_failure(_token_request("earlier"))
    await asyncio.sleep(1.1)  # Out of the window, still stored.
    stats = limiter._limiter.get_window_stats
    reads = [0]

    async def counted_stats(*args, **kwargs):
        reads[0] += 1
        return await stats(*args, **kwargs)

    monkeypatch.setattr(limiter._limiter, "get_window_stats", counted_stats)

    running = asyncio.ensure_future(middleware.dispatch(_token_request("hand-chosen-admin"), _unused_call_next))
    queued = asyncio.ensure_future(middleware.dispatch(_token_request("hand-chosen-admin"), _unused_call_next))
    await asyncio.sleep(0.2)
    assert reads[0] == 2  # One read each: the waiter doesn't poll.
    release.set()
    assert [(await running).status_code, (await queued).status_code] == [200, 200]
    assert limiter._checks == {}


def _one_failure_limiter(monkeypatch):
    from api.middleware.auth import AuthFailureRateLimiter

    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "1/minute")
    return AuthFailureRateLimiter(), _request(client=("192.0.2.10", 1))


@pytest.mark.asyncio
async def test_a_request_arriving_as_a_check_settles_doesnt_take_the_failure_from_one_waiting(monkeypatch) -> None:
    from api.middleware.auth import _CheckSlot

    limiter, request = _one_failure_limiter(monkeypatch)
    running, waiting, newcomer = _CheckSlot(), _CheckSlot(), _CheckSlot()
    assert await limiter.hold_check(request, running, wait=True)
    queued = asyncio.ensure_future(limiter.hold_check(request, waiting, wait=True))
    await asyncio.sleep(0)
    checks = limiter._checks[limiter.identity(request)]
    # The running check settles and wakes the one waiting; before that one
    # resumes, a new request asks for the failure just freed.
    running.held = False
    checks.running -= 1
    async with checks.settled:
        checks.settled.notify_all()

    assert not await limiter.hold_check(request, newcomer, wait=False)
    assert await queued
    await limiter.release_check(request, waiting)
    assert limiter._checks == {}


@pytest.mark.asyncio
async def test_a_cancelled_waiter_leaves_the_line(monkeypatch) -> None:
    from api.middleware.auth import _CheckSlot

    limiter, request = _one_failure_limiter(monkeypatch)
    running, cancelled, later = _CheckSlot(), _CheckSlot(), _CheckSlot()
    assert await limiter.hold_check(request, running, wait=True)
    first_waiter = asyncio.ensure_future(limiter.hold_check(request, cancelled, wait=True))
    await asyncio.sleep(0)
    second_waiter = asyncio.ensure_future(limiter.hold_check(request, later, wait=True))
    await asyncio.sleep(0)
    first_waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first_waiter

    await limiter.release_check(request, running)
    # The one behind it is first now, and gets the failure freed.
    assert await asyncio.wait_for(second_waiter, timeout=1)
    assert not cancelled.held
    await limiter.release_check(request, later)
    assert limiter._checks == {}


@pytest.mark.asyncio
async def test_a_request_cancelled_while_taking_the_lock_leaves_the_line(monkeypatch) -> None:
    from api.middleware.auth import _CheckSlot

    limiter, request = _one_failure_limiter(monkeypatch)
    running, cancelled, later = _CheckSlot(), _CheckSlot(), _CheckSlot()
    assert await limiter.hold_check(request, running, wait=True)
    checks = limiter._checks[limiter.identity(request)]
    await checks.settled.acquire()  # Taken elsewhere: the next request waits for it.
    blocked = asyncio.ensure_future(limiter.hold_check(request, cancelled, wait=True))
    await asyncio.sleep(0)
    assert len(checks.waiting) == 1
    blocked.cancel()
    await asyncio.sleep(0)
    checks.settled.release()
    with pytest.raises(asyncio.CancelledError):
        await blocked

    assert not checks.waiting
    behind = asyncio.ensure_future(limiter.hold_check(request, later, wait=True))
    await asyncio.sleep(0)
    await limiter.release_check(request, running)
    assert await asyncio.wait_for(behind, timeout=1)
    await limiter.release_check(request, later)
    assert limiter._checks == {}


@pytest.mark.asyncio
async def test_the_waiting_cap_turns_away_the_one_arriving_not_one_already_in_line(monkeypatch) -> None:
    from api.middleware.auth import _CheckSlot

    monkeypatch.setattr(auth_module, "_MAX_WAITING_CHECKS", 1)
    limiter, request = _one_failure_limiter(monkeypatch)
    running, in_line, arriving = _CheckSlot(), _CheckSlot(), _CheckSlot()
    assert await limiter.hold_check(request, running, wait=True)
    waiter = asyncio.ensure_future(limiter.hold_check(request, in_line, wait=True))
    await asyncio.sleep(0)
    checks = limiter._checks[limiter.identity(request)]
    # The one in line is woken while the lock is taken elsewhere, and a new
    # request joins the line before it can look again.
    await checks.settled.acquire()
    checks.settled.notify_all()
    await asyncio.sleep(0)
    newcomer = asyncio.ensure_future(limiter.hold_check(request, arriving, wait=True))
    await asyncio.sleep(0)
    assert len(checks.waiting) == 2
    checks.settled.release()

    assert not await asyncio.wait_for(newcomer, timeout=1)  # Over the cap on arrival: answered as locked out.
    assert not waiter.done()  # Still in line, nothing freed yet.
    await limiter.release_check(request, running)
    assert await asyncio.wait_for(waiter, timeout=1)
    await limiter.release_check(request, in_line)
    assert limiter._checks == {}


@pytest.mark.asyncio
async def test_generated_credentials_a_spent_budget_left_out_hold_nothing_as_the_window_reopens(monkeypatch) -> None:
    """Checked once the window is open, as in a lockout: not answered 429 because other checks hold its failures."""
    import time
    from unittest.mock import AsyncMock

    from api.middleware.auth import _ChecksInFlight

    now = [1000.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    monkeypatch.setenv("AUTH_MODE", "oidc")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "1/minute")
    svc = _lockout_service(tokens={_GENERATED_TOKEN: {"id": 1}})
    revoked = [False]

    async def session_lookup(token):
        if token != _SESSION_TOKEN:
            return None
        if not revoked[0]:
            return {"id": 3, "user_id": 2}
        now[0] += 31  # The base window reopens while the lookup runs; the spent budget doesn't.
        return None

    svc.get_oidc_session_by_token_for_request = AsyncMock(side_effect=session_lookup)
    svc.get_user_for_request = AsyncMock(return_value={"id": 2})
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    client = ("192.0.2.10", 1)
    cookie = {"cookie": f"{SESSION_COOKIE_NAME}={_SESSION_TOKEN}"}
    assert (await middleware.dispatch(_request(headers=cookie, client=client), _unused_call_next)).status_code == 200
    await _spend_lockout_budget(middleware, client=client)  # Both windows hold failures from 1000 on.
    now[0] = 1050.0  # Still locked out, the budget spent; the lookup moves on to 1081.
    revoked[0] = True
    limiter = middleware._auth_failure_limiter
    held = limiter._checks.setdefault(limiter.identity(_request(client=client)), _ChecksInFlight())
    held.running = 1  # A hand-chosen check holds the failure the window reopens with.

    response = await middleware.dispatch(
        _request(headers={**cookie, "authorization": f"Bearer {_GENERATED_TOKEN}"}, client=client),
        _unused_call_next,
    )

    assert response.status_code == 200
    assert held.running == 1


@pytest.mark.asyncio
async def test_credentials_that_failed_together_dont_wait_behind_checks_running(monkeypatch) -> None:
    """They are answered without a check, so they hold no failure."""
    monkeypatch.setenv("AUTH_MODE", "token")
    monkeypatch.setenv("AUTH_TOKEN", "x")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "true")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "3/minute")
    svc, release, looked_up = _held_lookup_service()
    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: svc)
    stale = asyncio.ensure_future(middleware.dispatch(_token_request("stale"), _unused_call_next))
    await asyncio.sleep(0)
    release.set()
    assert (await stale).status_code == 403
    release.clear()
    running = [
        asyncio.ensure_future(middleware.dispatch(_token_request(f"guess-{index}"), _unused_call_next))
        for index in range(2)
    ]
    await asyncio.sleep(0)

    again = await asyncio.wait_for(middleware.dispatch(_token_request("stale"), _unused_call_next), timeout=1)

    assert again.status_code == 403
    assert looked_up == ["stale", "guess-0", "guess-1"]
    release.set()
    await asyncio.gather(*running)
    assert middleware._auth_failure_limiter._checks == {}


@pytest.mark.asyncio
async def test_disabled_auth_failure_limiter_ignores_malformed_limit(monkeypatch) -> None:
    monkeypatch.setenv("AUTH_MODE", "token")
    monkeypatch.setenv("AUTH_TOKEN", "secret")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "false")
    monkeypatch.setenv("RATE_LIMIT_AUTH_FAILURE", "not-a-limit")

    async def call_next(req):
        return Response("ok")

    middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=lambda _r: None)
    response = await middleware.dispatch(_request(), call_next)

    assert response.status_code == 403


def test_auth_failure_log_value_is_single_line_and_bounded() -> None:
    value = AuthFailureRateLimiter._safe_log_value("ip:1.2.3.4\nextra\rdata\x00" + ("x" * 300), max_len=40)

    assert "\n" not in value
    assert "\r" not in value
    assert "\x00" not in value
    assert len(value) == 40


def test_request_object_is_unused_by_helpers() -> None:
    """Sanity: ``is_ui_path`` / ``is_bypass_path`` are pure functions
    over the string path, so a FastAPI ``Request`` is never required
    (or accepted) — guards against accidentally drifting them into
    needing a live request."""
    # Construct a path manually rather than from a Request — the
    # helpers must accept it.
    assert is_ui_path("/") is True
    # And the function signature has no Request parameter.
    import inspect

    sig = inspect.signature(is_ui_path)
    assert Request not in {p.annotation for p in sig.parameters.values()}


# ---------------------------------------------------------------------------
# /metrics reaches the route without a user token, in both auth modes
# ---------------------------------------------------------------------------


def _anonymous_request(path: str) -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": path,
            "headers": [],
            "query_string": b"",
            "client": ("10.0.0.9", 4321),
        }
    )


async def _route_reached(_request) -> Response:
    return Response("scraped", status_code=200)


def _anonymous_auth_service():
    from unittest.mock import AsyncMock

    svc = AsyncMock()
    svc.get_oidc_session_by_token_for_request = AsyncMock(return_value=None)
    svc.get_user_by_token_for_request = AsyncMock(return_value=None)
    return svc


@pytest.mark.asyncio
@pytest.mark.parametrize("auth_mode", ["token", "oidc"])
async def test_anonymous_scrape_reaches_metrics_route(monkeypatch, auth_mode) -> None:
    """A Prometheus scraper sends no user credential. The middleware must hand
    ``/metrics`` straight to the route (which applies METRICS_TOKEN itself)
    instead of answering 403 "Missing token" (token mode) or redirecting to
    the IdP (oidc mode)."""
    monkeypatch.setenv("AUTH_MODE", auth_mode)
    monkeypatch.setenv("AUTH_TOKEN", "an-admin-token")
    monkeypatch.setenv("OIDC_TOKEN_ENCRYPTION_KEY", "x")
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "false")
    mw = AuthMiddleware(
        lambda scope, receive, send: None,
        get_auth_service=lambda _r: _anonymous_auth_service(),
    )

    resp = await mw.dispatch(_anonymous_request("/metrics"), _route_reached)

    assert resp.status_code == 200
    assert resp.body == b"scraped"


# ---------------------------------------------------------------------------
# Path decisions use the routed path
# ---------------------------------------------------------------------------

# A Host header under which ``request.url.path`` reads differently from the
# path the router dispatches.
_MISMATCHED_HOST = "testserver/health_check?x="


def _auth_app(monkeypatch, *, auth_mode: str) -> FastAPI:
    from unittest.mock import AsyncMock

    monkeypatch.setenv("AUTH_MODE", auth_mode)
    monkeypatch.setenv("AUTH_TOKEN", "secret")

    svc = type("S", (), {})()
    svc.get_oidc_session_by_token_for_request = AsyncMock(return_value=None)
    svc.get_user_by_token_for_request = AsyncMock(return_value=None)

    app = FastAPI()

    @app.get("/indexer/files")
    async def protected() -> dict[str, str]:
        return {"served": "yes"}

    @app.get("/static/{file_id}")
    async def static_file(file_id: str) -> dict[str, str]:
        return {"served": file_id}

    app.add_middleware(AuthMiddleware, get_auth_service=lambda _request: svc)
    return app


def test_bypass_check_uses_the_routed_path(monkeypatch) -> None:
    from fastapi.testclient import TestClient

    client = TestClient(_auth_app(monkeypatch, auth_mode="token"))

    response = client.get("/indexer/files", headers={"host": _MISMATCHED_HOST})

    assert response.status_code == 403
    assert response.json() == {"detail": "Missing token"}


def test_oidc_login_redirect_uses_the_routed_path_and_query(monkeypatch) -> None:
    from fastapi.testclient import TestClient

    client = TestClient(_auth_app(monkeypatch, auth_mode="oidc"))

    response = client.get(
        "/static/abc?page=2",
        headers={"host": _MISMATCHED_HOST, "accept": "text/html"},
        follow_redirects=False,
    )

    assert response.status_code == 302
    assert response.headers["location"] == "/auth/login?next=%2Fstatic%2Fabc%3Fpage%3D2"


# ---------------------------------------------------------------------------
# A degraded boot must answer 503, not 500 (#937)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_auth_middleware_returns_503_when_the_container_is_none(monkeypatch) -> None:
    """The real resolver on a degraded boot.

    `main.py` resolves the auth service through `di.providers.get_container`,
    which raises `HTTPException(503)` when the boot guard has set
    `app.state.container = None`. Middleware runs outside the router, so
    FastAPI's handlers never convert that — uncaught it escapes as a 500
    `[UNEXPECTED_ERROR]` on every authenticated request, which is the opposite
    of the "serving degraded (503)" the boot guard logged.

    Exercises the real `get_container`, not a stand-in that raises RuntimeError:
    the bug was precisely that the production resolver raises something else.
    """
    monkeypatch.setenv("AUTH_MODE", "token")
    monkeypatch.setenv("AUTH_TOKEN", "secret")

    from types import SimpleNamespace

    from di.providers import get_container

    # `get_container` reads `request.app.state.container`, so the request needs a
    # real app in its scope — a degraded one, exactly as the boot guard leaves it.
    degraded_app = SimpleNamespace(state=SimpleNamespace(container=None))
    request = _request(headers={"authorization": "Bearer token"}, app=degraded_app)

    middleware = AuthMiddleware(
        lambda scope, receive, send: None,
        get_auth_service=lambda req: get_container(req).auth_service,
    )

    response = await middleware.dispatch(request, _unused_call_next)

    # 503, and specifically not the 500 `[UNEXPECTED_ERROR]` the bug produced.
    assert response.status_code == 503
    # The resolver's own detail is relayed rather than flattened to a generic
    # string, so the log and the response agree on why the request failed.
    assert b"container is not available" in response.body


def test_main_resolves_the_auth_service_through_get_container() -> None:
    """The wiring is the fix. Reading `app.state.container.auth_service`
    directly raises AttributeError on a degraded boot, which no guard catches."""
    import pathlib

    # Read as text rather than importing: importing `api.main` pulls in the
    # chainlit entrypoint, which fails outside a running app.
    source = (pathlib.Path(__file__).resolve().parents[4] / "openrag" / "api" / "main.py").read_text(encoding="utf-8")

    assert "get_auth_service=lambda request: get_container(request).auth_service" in source
    assert "request.app.state.container.auth_service" not in source, (
        "the auth service is resolved off a possibly-None container again; "
        "AttributeError there is not caught and surfaces as a 500"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/v1/models", "/health_check", "/ready"])
async def test_dev_bypass_returns_503_when_the_container_is_none(monkeypatch, path) -> None:
    """The ``ALLOW_NO_AUTH`` branch resolves the auth service before the bypass
    list, so on a degraded boot an unguarded call there turned *every* path —
    health and readiness included — into a 500, not only authenticated ones.
    """
    monkeypatch.setenv("AUTH_MODE", "token")
    monkeypatch.delenv("AUTH_TOKEN", raising=False)
    monkeypatch.setenv("ALLOW_NO_AUTH", "true")

    from types import SimpleNamespace

    from di.providers import get_container

    degraded_app = SimpleNamespace(state=SimpleNamespace(container=None))
    middleware = AuthMiddleware(
        lambda scope, receive, send: None,
        get_auth_service=lambda req: get_container(req).auth_service,
    )

    response = await middleware.dispatch(_request(path=path, app=degraded_app), _unused_call_next)

    assert response.status_code == 503
    assert b"container is not available" in response.body


@pytest.mark.asyncio
async def test_unavailable_resolver_status_headers_and_log_are_relayed(monkeypatch) -> None:
    """The resolver's response is relayed, not rebuilt: its headers survive (a
    ``Retry-After`` on a 503 is the natural case), and the log names the status
    the client actually received rather than a fixed one.

    Uses a non-503 status on purpose — with 503 a hardcoded status in the log or
    the response would pass unnoticed.
    """
    from fastapi import HTTPException
    from loguru import logger

    monkeypatch.setenv("AUTH_MODE", "token")
    monkeypatch.setenv("AUTH_TOKEN", "secret")

    def unavailable(_request):
        raise HTTPException(status_code=502, detail="upstream gone", headers={"Retry-After": "7"})

    captured: list[dict] = []
    handler_id = logger.add(
        lambda m: captured.append(dict(m.record["extra"], msg=m.record["message"])), level="WARNING"
    )
    try:
        middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=unavailable)
        response = await middleware.dispatch(_request(headers={"authorization": "Bearer token"}), _unused_call_next)
    finally:
        logger.remove(handler_id)

    assert response.status_code == 502
    assert response.headers["retry-after"] == "7"
    assert b"upstream gone" in response.body
    logged = [r for r in captured if r["msg"] == "Auth service unavailable"]
    assert [r["status"] for r in logged] == [502]


@pytest.mark.asyncio
async def test_unavailable_resolver_log_escapes_the_request_path(monkeypatch) -> None:
    """The routed path is percent-decoded, so ``%0A`` reaches here as a real
    newline. Logged raw, it would forge a second line in the text log format."""
    from loguru import logger

    monkeypatch.setenv("AUTH_MODE", "token")
    monkeypatch.setenv("AUTH_TOKEN", "secret")

    def unavailable(_request):
        raise RuntimeError("container unavailable")

    captured: list[dict] = []
    handler_id = logger.add(
        lambda m: captured.append(dict(m.record["extra"], msg=m.record["message"])), level="WARNING"
    )
    try:
        middleware = AuthMiddleware(lambda scope, receive, send: None, get_auth_service=unavailable)
        await middleware.dispatch(
            _request(headers={"authorization": "Bearer token"}, path="/v1/x\nFORGED line"), _unused_call_next
        )
    finally:
        logger.remove(handler_id)

    [logged] = [r for r in captured if r["msg"] == "Auth service unavailable"]
    assert "\n" not in logged["path"]
    assert logged["path"] == "/v1/x\\nFORGED line"
