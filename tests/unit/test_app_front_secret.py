"""Regression test for #380 — app_front.py must raise on startup when
CHAINLIT_AUTH_SECRET is unset, instead of falling back to a hardcoded
default secret.
"""

import importlib
import sys
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from markdown_it import MarkdownIt
from starlette.responses import Response

_FIX_SOURCE = Path(__file__).resolve().parents[2] / "openrag" / "app_front.py"
_OPENRAG_RUNTIME_PATH = _FIX_SOURCE.parent


def _load_app_front(monkeypatch, *, auth_mode: str, module_name: str):
    monkeypatch.setenv("AUTH_TOKEN", "test-token")
    monkeypatch.setenv("AUTH_MODE", auth_mode)
    monkeypatch.setenv("CHAINLIT_AUTH_SECRET", "x" * 32)
    # Importing app_front replaces the secret with the derived signing key; this
    # puts both variables back after the test.
    monkeypatch.delenv("OPENRAG_CHAINLIT_TOKEN_SECRET", raising=False)
    monkeypatch.setattr("dotenv.load_dotenv", lambda *a, **kw: None)
    monkeypatch.syspath_prepend(str(_OPENRAG_RUNTIME_PATH))

    from chainlit.config import CodeSettings, config

    saved_code = config.code
    config.code = CodeSettings(action_callbacks={})
    try:
        spec = importlib.util.spec_from_file_location(module_name, _FIX_SOURCE)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module._registered_chainlit_code = config.code
    finally:
        config.code = saved_code
    return module


def _stub_chainlit_elements(module):
    module.cl = SimpleNamespace(
        Pdf=lambda **kwargs: SimpleNamespace(**kwargs),
        Text=lambda **kwargs: SimpleNamespace(**kwargs),
        Image=lambda **kwargs: SimpleNamespace(**kwargs),
        Video=lambda **kwargs: SimpleNamespace(**kwargs),
        Audio=lambda **kwargs: SimpleNamespace(**kwargs),
    )


@pytest.mark.asyncio
async def test_chainlit_forwards_the_complete_message_to_the_shared_streaming_chat_policy(monkeypatch):
    module = _load_app_front(monkeypatch, auth_mode="token", module_name="app_front_shared_chat_policy_test")
    captured_request = {}
    formatted_sources = None

    class UserSession:
        def __init__(self):
            self.values = {"messages": [], "chat_profile": "openrag-scifact"}

        def get(self, key, default=None):
            return self.values.get(key, default)

        def set(self, key, value):
            self.values[key] = value

    class Step:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

    class Message:
        def __init__(self, content="", **_kwargs):
            self.content = content
            self.elements = []

        async def send(self):
            return None

        async def update(self):
            return None

        async def stream_token(self, token):
            self.content += token

    class Stream:
        sent = False

        def __aiter__(self):
            return self

        async def __anext__(self):
            if self.sent:
                raise StopAsyncIteration
            self.sent = True
            return SimpleNamespace(
                extra={"sources": [{"filename": "irrelevant.txt"}], "cited_sources": []},
                choices=[],
            )

    class Completions:
        async def create(self, **kwargs):
            captured_request.update(deepcopy(kwargs))
            return Stream()

    class FakeAsyncOpenAI:
        def __init__(self, **_kwargs):
            self.chat = SimpleNamespace(completions=Completions())

    async def capture_sources(sources, **_kwargs):
        nonlocal formatted_sources
        formatted_sources = sources
        return [], []

    module.cl = SimpleNamespace(user_session=UserSession(), Step=Step, Message=Message)
    runtime_session = SimpleNamespace(id="shared-chat-policy-test")
    monkeypatch.setitem(module.user_sessions, runtime_session.id, module.cl.user_session.values)
    monkeypatch.setattr(module, "get_context", lambda: SimpleNamespace(session=runtime_session))
    setattr(runtime_session, module._WORKSPACE_RUNTIME_READY_ATTRIBUTE, module._workspace_runtime_state())
    monkeypatch.setattr(module, "AsyncOpenAI", FakeAsyncOpenAI)
    monkeypatch.setattr(module, "_format_sources", capture_sources)

    claim = "Albendazole is used to treat lymphatic filariasis."
    await module.on_message(SimpleNamespace(content=claim, command=None))

    assert captured_request["model"] == "openrag-scifact"
    assert captured_request["stream"] is True
    assert captured_request["messages"][-1] == {"role": "user", "content": claim}
    assert "require_retrieval" not in captured_request["metadata"]
    assert formatted_sources == []


def test_no_hardcoded_default_secret_assignment_in_source():
    """The fall-through to a literal default secret must be gone.

    The bug was an assignment that substituted a hardcoded value when the
    env var was unset. We assert that assignment is not present in source.
    """
    with open(_FIX_SOURCE) as f:
        content = f.read()
    assert 'os.environ["CHAINLIT_AUTH_SECRET"] = "default_secret_for_openrag_ui"' not in content, (
        "The hardcoded chainlit-auth secret assignment must not be reintroduced"
    )


def test_openrag_bearer_token_is_not_stored_in_chainlit_user_metadata():
    with open(_FIX_SOURCE) as f:
        content = f.read()

    assert '"api_key": api_key' not in content
    assert '"api_key": password' not in content


def test_token_mode_keeps_chainlit_password_login(monkeypatch):
    """Token mode keeps manual login while allowing Admin UI handoff."""
    from chainlit.config import config

    original_code = config.code

    def existing_callback(_headers):
        return None

    monkeypatch.setattr(original_code, "header_auth_callback", existing_callback)

    module = _load_app_front(monkeypatch, auth_mode="token", module_name="app_front_token_mode_test")

    assert config.code is original_code
    assert config.code.header_auth_callback is existing_callback
    assert callable(module._registered_chainlit_code.header_auth_callback)
    assert callable(module._registered_chainlit_code.password_auth_callback)


@pytest.mark.asyncio
async def test_token_mode_header_auth_accepts_chainlit_handoff_cookie(monkeypatch):
    module = _load_app_front(monkeypatch, auth_mode="token", module_name="app_front_token_handoff_test")

    async def fake_load_user_info(_client, api_key):
        assert api_key == "or-user-token"
        return {
            "id": 12,
            "display_name": "Token User",
            "email": "token@example.test",
            "is_admin": True,
        }

    async def fake_load_model_ids(_client, api_key):
        assert api_key == "or-user-token"
        return ["openrag-default", "openrag-all"]

    monkeypatch.setattr(module, "_load_user_info", fake_load_user_info)
    monkeypatch.setattr(module, "_load_openrag_model_ids_for_metadata", fake_load_model_ids)

    user = await module._registered_chainlit_code.header_auth_callback(
        {"cookie": f"{module.CHAINLIT_TOKEN_COOKIE_NAME}=or-user-token"}
    )

    assert user.identifier == "openrag-user:12"
    assert user.display_name == "Token User"
    assert user.metadata["provider"] == "credentials"
    assert user.metadata["role"] == "admin"
    assert user.metadata[module.OPENRAG_CHAT_PROFILES_METADATA_KEY] == ["openrag-default", "openrag-all"]
    auth_handle = user.metadata[module.OPENRAG_AUTH_HANDLE_METADATA_KEY]
    assert module._OPENRAG_TOKEN_STORE[auth_handle][0] == "or-user-token"


def test_api_key_falls_back_to_chainlit_cookie_when_auth_handle_is_missing(monkeypatch):
    module = _load_app_front(monkeypatch, auth_mode="oidc", module_name="app_front_cookie_fallback_test")
    monkeypatch.setattr(module, "_openrag_api_key_from_context_cookie", lambda **_kwargs: "or-cookie-token")

    class UserSession:
        def __init__(self):
            self.values = {}

        def get(self, key):
            return self.values.get(key)

        def set(self, key, value):
            self.values[key] = value

    user_session = UserSession()
    module.cl = SimpleNamespace(user_session=user_session)

    api_key = module._openrag_api_key_from_user_or_context(SimpleNamespace(metadata={}))

    assert api_key == "or-cookie-token"
    assert user_session.values[module.OPENRAG_API_KEY_SESSION_KEY] == "or-cookie-token"


def test_api_key_requires_reauth_when_user_token_cannot_be_recovered(monkeypatch):
    module = _load_app_front(monkeypatch, auth_mode="token", module_name="app_front_missing_token_test")
    monkeypatch.setattr(module, "_openrag_api_key_from_context_cookie", lambda **_kwargs: None)

    with pytest.raises(module.MissingOpenRAGCredentialError, match="sign in again"):
        module._openrag_api_key_from_user_or_context(
            SimpleNamespace(metadata={module.OPENRAG_AUTH_HANDLE_METADATA_KEY: "missing-handle"})
        )


def test_credentials_user_prefers_handoff_cookie_when_session_cookie_is_stale(monkeypatch):
    module = _load_app_front(monkeypatch, auth_mode="oidc", module_name="app_front_handoff_cookie_priority_test")
    user_session = SimpleNamespace(values={}, get=lambda key: None)
    user_session.set = lambda key, value: user_session.values.update({key: value})
    module.cl = SimpleNamespace(user_session=user_session)
    monkeypatch.setattr(
        module,
        "get_context",
        lambda: SimpleNamespace(
            session=SimpleNamespace(
                environ={
                    "HTTP_COOKIE": (
                        f"openrag_session=stale-session-token; {module.CHAINLIT_TOKEN_COOKIE_NAME}=fresh-handoff-token"
                    )
                }
            )
        ),
    )

    api_key = module._openrag_api_key_from_user_or_context(SimpleNamespace(metadata={"provider": "credentials"}))

    assert api_key == "fresh-handoff-token"


def test_credentials_user_does_not_recover_from_oidc_session_cookie(monkeypatch):
    module = _load_app_front(
        monkeypatch, auth_mode="oidc", module_name="app_front_credentials_no_session_fallback_test"
    )
    user_session = SimpleNamespace(values={}, get=lambda key: None)
    user_session.set = lambda key, value: user_session.values.update({key: value})
    module.cl = SimpleNamespace(user_session=user_session)
    monkeypatch.setattr(
        module,
        "get_context",
        lambda: SimpleNamespace(session=SimpleNamespace(environ={"HTTP_COOKIE": "openrag_session=oidc-session-token"})),
    )

    with pytest.raises(module.MissingOpenRAGCredentialError, match="sign in again"):
        module._openrag_api_key_from_user_or_context(SimpleNamespace(metadata={"provider": "credentials"}))

    assert module.OPENRAG_API_KEY_SESSION_KEY not in user_session.values


@pytest.mark.asyncio
async def test_chainlit_logout_clears_handoff_and_openrag_session_cookies(monkeypatch):
    module = _load_app_front(monkeypatch, auth_mode="token", module_name="app_front_logout_cookie_cleanup_test")
    request = SimpleNamespace(
        cookies={
            module.CHAINLIT_AUTH_COOKIE_NAME: "stale-chainlit-jwt",
            f"{module.CHAINLIT_AUTH_COOKIE_NAME}_0": "stale-chainlit-jwt-chunk",
            module.CHAINLIT_TOKEN_COOKIE_NAME: "or-user-token",
            module.OPENRAG_SESSION_COOKIE_NAME: "oidc-session-token",
        }
    )
    response = Response()

    returned = await module.on_logout(request, response)

    cookies = [value.decode() for key, value in response.raw_headers if key.lower() == b"set-cookie"]
    assert returned == {"success": True}
    assert any(f"{module.CHAINLIT_AUTH_COOKIE_NAME}=" in cookie and "Max-Age=0" in cookie for cookie in cookies)
    assert any(f"{module.CHAINLIT_AUTH_COOKIE_NAME}_0=" in cookie and "Max-Age=0" in cookie for cookie in cookies)
    assert any(f"{module.CHAINLIT_TOKEN_COOKIE_NAME}=" in cookie and "Max-Age=0" in cookie for cookie in cookies)
    assert any(f"{module.OPENRAG_SESSION_COOKIE_NAME}=" in cookie and "Max-Age=0" in cookie for cookie in cookies)
    assert any(f"{module.CHAINLIT_LOGOUT_COOKIE_NAME}=1" in cookie for cookie in cookies)
    assert any(f"Max-Age={module.CHAINLIT_LOGOUT_COOKIE_MAX_AGE_SECONDS}" in cookie for cookie in cookies)


@pytest.mark.asyncio
async def test_chainlit_logout_signal_cookie_is_cross_site_compatible_on_https(monkeypatch):
    module = _load_app_front(monkeypatch, auth_mode="token", module_name="app_front_logout_cookie_https_test")
    request = SimpleNamespace(cookies={}, headers={"x-forwarded-proto": "https"})
    response = Response()

    returned = await module.on_logout(request, response)

    cookies = [value.decode() for key, value in response.raw_headers if key.lower() == b"set-cookie"]
    assert returned == {"success": True}
    logout_cookie = next(cookie for cookie in cookies if f"{module.CHAINLIT_LOGOUT_COOKIE_NAME}=1" in cookie)
    assert "SameSite=none" in logout_cookie
    assert "Secure" in logout_cookie


def _set_cookies(response):
    return [value.decode() for key, value in response.raw_headers if key.lower() == b"set-cookie"]


def _cleared_cookies(response):
    return [cookie.split("=", 1)[0] for cookie in _set_cookies(response) if "Max-Age=0" in cookie]


class _FakeAuthService:
    def __init__(self, error: Exception | None = None):
        self.ended: list[str] = []
        self._error = error

    async def end_oidc_session(self, session_cookie_value):
        self.ended.append(session_cookie_value)
        if self._error is not None:
            raise self._error
        return True


@pytest.mark.asyncio
async def test_chainlit_oidc_logout_ends_the_session_and_asks_for_the_idp_logout(monkeypatch):
    module = _load_app_front(monkeypatch, auth_mode="oidc", module_name="app_front_logout_ends_session_test")
    auth_service = _FakeAuthService()
    monkeypatch.setattr(module, "get_auth_service", lambda: auth_service)
    request = SimpleNamespace(cookies={module.OPENRAG_SESSION_COOKIE_NAME: "oidc-session-token"}, headers={})
    response = Response()

    returned = await module.on_logout(request, response)

    assert returned == {"success": True}
    assert auth_service.ended == ["oidc-session-token"]
    # The session cookie is gone; its value moves to the cookie /auth/logout reads.
    assert module.OPENRAG_SESSION_COOKIE_NAME in _cleared_cookies(response)
    idp_logout = next(
        c
        for c in _set_cookies(response)
        if c.startswith(f"{module.CHAINLIT_IDP_LOGOUT_COOKIE_NAME}=oidc-session-token")
    )
    assert "HttpOnly" in idp_logout
    assert f"Max-Age={module.CHAINLIT_IDP_LOGOUT_MAX_AGE_SECONDS}" in idp_logout
    assert any(c.startswith(f"{module.CHAINLIT_LOGOUT_COOKIE_NAME}=1") for c in _set_cookies(response))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("auth_mode", "cookies"),
    [("oidc", {}), ("token", {"openrag_session": "stale-cookie"})],
)
async def test_chainlit_logout_without_an_oidc_session_ends_nothing(monkeypatch, auth_mode, cookies):
    module = _load_app_front(monkeypatch, auth_mode=auth_mode, module_name=f"app_front_logout_no_session_{auth_mode}")
    monkeypatch.setattr(module, "get_auth_service", lambda: pytest.fail("no session to end"))
    response = Response()

    returned = await module.on_logout(SimpleNamespace(cookies=cookies, headers={}), response)

    assert returned == {"success": True}
    assert not any(c.startswith(module.CHAINLIT_IDP_LOGOUT_COOKIE_NAME) for c in _set_cookies(response))


@pytest.mark.asyncio
@pytest.mark.parametrize(("scheme", "secure"), [("https", True), ("http", False)])
async def test_the_chat_logout_cookie_is_lax_on_the_whole_site_and_secure_over_https(monkeypatch, scheme, secure):
    module = _load_app_front(monkeypatch, auth_mode="oidc", module_name=f"app_front_logout_cookie_{scheme}")
    monkeypatch.setenv("PREFERRED_URL_SCHEME", scheme)
    monkeypatch.setattr(module, "get_auth_service", lambda: _FakeAuthService())
    request = SimpleNamespace(cookies={module.OPENRAG_SESSION_COOKIE_NAME: "oidc-session-token"}, headers={})
    response = Response()

    await module.on_logout(request, response)

    handoff = next(c for c in _set_cookies(response) if c.startswith(f"{module.CHAINLIT_IDP_LOGOUT_COOKIE_NAME}="))
    attributes = [a.strip().lower() for a in handoff.split(";")]
    assert "path=/" in attributes
    assert "samesite=lax" in attributes
    assert "httponly" in attributes
    assert ("secure" in attributes) is secure


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sec_fetch_site", "ends_sessions"),
    [(None, True), ("same-origin", True), ("same-site", False), ("cross-site", False), ("none", False)],
)
async def test_chainlit_logout_ends_sessions_only_for_its_own_origin(monkeypatch, sec_fetch_site, ends_sessions):
    """A page on a sibling subdomain is same-site: the Lax session cookie still
    comes with its POST. It must not end the server session nor start the IdP
    logout; the browser cookies are cleared either way."""
    module = _load_app_front(monkeypatch, auth_mode="oidc", module_name=f"app_front_logout_origin_{sec_fetch_site}")
    auth_service = _FakeAuthService()
    monkeypatch.setattr(module, "get_auth_service", lambda: auth_service)
    headers = {} if sec_fetch_site is None else {"sec-fetch-site": sec_fetch_site}
    request = SimpleNamespace(cookies={module.OPENRAG_SESSION_COOKIE_NAME: "oidc-session-token"}, headers=headers)
    response = Response()

    returned = await module.on_logout(request, response)

    assert returned == {"success": True}
    assert module.OPENRAG_SESSION_COOKIE_NAME in _cleared_cookies(response)
    assert (auth_service.ended == ["oidc-session-token"]) is ends_sessions
    handed_off = any(c.startswith(f"{module.CHAINLIT_IDP_LOGOUT_COOKIE_NAME}=") for c in _set_cookies(response))
    assert handed_off is ends_sessions


@pytest.mark.asyncio
async def test_chainlit_logout_completes_when_the_session_cannot_be_ended(monkeypatch):
    module = _load_app_front(monkeypatch, auth_mode="oidc", module_name="app_front_logout_failure_test")
    monkeypatch.setattr(module, "get_auth_service", lambda: _FakeAuthService(error=RuntimeError("db down")))
    request = SimpleNamespace(cookies={module.OPENRAG_SESSION_COOKIE_NAME: "oidc-session-token"}, headers={})
    response = Response()

    returned = await module.on_logout(request, response)

    # The browser keeps no session cookie; the IdP logout on the next page load
    # revokes the session again.
    assert returned == {"success": True}
    assert module.OPENRAG_SESSION_COOKIE_NAME in _cleared_cookies(response)
    assert any(c.startswith(f"{module.CHAINLIT_IDP_LOGOUT_COOKIE_NAME}=") for c in _set_cookies(response))


@pytest.mark.asyncio
async def test_chat_start_handles_expired_handoff_without_exception_log(monkeypatch):
    module = _load_app_front(monkeypatch, auth_mode="oidc", module_name="app_front_chat_start_expired_handoff_test")
    sent_messages = []
    log_calls = []

    class UserSession:
        def __init__(self):
            self.values = {}

        def get(self, key):
            return self.values.get(key)

        def set(self, key, value):
            self.values[key] = value

    class Message:
        def __init__(self, content):
            self.content = content

        async def send(self):
            sent_messages.append(self.content)

    logger = SimpleNamespace(
        debug=lambda *args, **kwargs: None,
        warning=lambda *args, **kwargs: log_calls.append(("warning", args, kwargs)),
        exception=lambda *args, **kwargs: log_calls.append(("exception", args, kwargs)),
    )
    module.logger = logger
    module.cl = SimpleNamespace(user_session=UserSession(), Message=Message)
    runtime_session = SimpleNamespace(id="chat-start-expired-handoff-test")
    monkeypatch.setitem(module.user_sessions, runtime_session.id, module.cl.user_session.values)
    monkeypatch.setattr(module, "get_context", lambda: SimpleNamespace(session=runtime_session))
    monkeypatch.setattr(
        module,
        "_current_openrag_api_key",
        lambda: (_ for _ in ()).throw(module.MissingOpenRAGCredentialError("expired handoff")),
    )

    await module.on_chat_start()

    assert sent_messages == ["expired handoff"]
    assert [call[0] for call in log_calls] == ["warning"]


def test_chainlit_user_metadata_keeps_chat_profiles_but_not_bearer(monkeypatch):
    module = _load_app_front(monkeypatch, auth_mode="token", module_name="app_front_profile_metadata_test")

    user = module._chainlit_user_from_info(
        {"id": 12, "display_name": "Token User", "is_admin": False},
        provider="credentials",
        api_key="or-user-token",
        model_ids=["openrag-default", "openrag-all"],
    )

    assert user.metadata[module.OPENRAG_CHAT_PROFILES_METADATA_KEY] == ["openrag-default", "openrag-all"]
    assert user.metadata["provider"] == "credentials"
    assert "api_key" not in user.metadata
    assert "or-user-token" not in str(user.metadata)


def test_users_sharing_a_display_name_get_distinct_chainlit_identities(monkeypatch):
    """Chainlit keys persisted users and thread ownership on the identifier.

    Two accounts with the same display name (or email fallback) must never map
    to the same Chainlit user, or each would read the other's threads.
    """
    module = _load_app_front(monkeypatch, auth_mode="token", module_name="app_front_identity_collision_test")

    alice = module._chainlit_user_from_info(
        {"id": 7, "display_name": "Alice Martin", "is_admin": True}, provider="credentials", api_key="or-alice"
    )
    mallory = module._chainlit_user_from_info(
        {"id": 9, "display_name": "Alice Martin", "is_admin": False}, provider="credentials", api_key="or-mallory"
    )

    assert alice.identifier == "openrag-user:7"
    assert mallory.identifier == "openrag-user:9"
    assert alice.display_name == mallory.display_name == "Alice Martin"


def test_stored_api_key_is_only_released_to_the_account_it_was_issued_to(monkeypatch):
    """The auth handle sits in user metadata, which Chainlit persists and can
    return in another session; the key behind it must stay with its owner."""
    module = _load_app_front(monkeypatch, auth_mode="token", module_name="app_front_handle_owner_test")
    alice = module._chainlit_user_from_info(
        {"id": 7, "display_name": "Alice"}, provider="credentials", api_key="or-alice"
    )
    handle = alice.metadata[module.OPENRAG_AUTH_HANDLE_METADATA_KEY]

    other = SimpleNamespace(identifier="openrag-user:9", metadata={module.OPENRAG_AUTH_HANDLE_METADATA_KEY: handle})
    legacy = SimpleNamespace(identifier="Alice", metadata={module.OPENRAG_AUTH_HANDLE_METADATA_KEY: handle})

    assert module._openrag_api_key_from_user(alice) == "or-alice"
    assert module._openrag_api_key_from_user(other) is None
    assert module._openrag_api_key_from_user(legacy) is None


def test_chainlit_user_requires_the_openrag_account_id(monkeypatch):
    module = _load_app_front(monkeypatch, auth_mode="token", module_name="app_front_identity_requires_id_test")

    assert module._chainlit_user_from_info({"display_name": "No Id"}, provider="credentials", api_key="or-x") is None


@pytest.mark.asyncio
async def test_cookie_login_without_an_account_id_is_refused(monkeypatch):
    module = _load_app_front(monkeypatch, auth_mode="oidc", module_name="app_front_cookie_requires_id_test")

    async def fake_load_user_info(_client, _api_key):
        return {"display_name": "No Id"}

    async def fake_load_model_ids(_client, _api_key):
        return []

    monkeypatch.setattr(module, "_load_user_info", fake_load_user_info)
    monkeypatch.setattr(module, "_load_openrag_model_ids_for_metadata", fake_load_model_ids)

    assert await module._chainlit_user_from_browser_cookies({"cookie": "openrag_session=session-token"}) is None


@pytest.mark.asyncio
async def test_chat_profiles_use_cached_model_ids_when_handoff_token_is_unavailable(monkeypatch):
    module = _load_app_front(monkeypatch, auth_mode="oidc", module_name="app_front_cached_profiles_test")
    sent_messages = []

    class Message:
        def __init__(self, content):
            self.content = content

        async def send(self):
            sent_messages.append(self.content)

    monkeypatch.setattr(module, "t", lambda key: "{name} ({partition})" if key.startswith("profile_") else key)
    module.cl = SimpleNamespace(Message=Message, ChatProfile=module.cl.ChatProfile)
    monkeypatch.setattr(
        module,
        "_openrag_api_key_from_user_or_context",
        lambda _user: (_ for _ in ()).throw(module.MissingOpenRAGCredentialError("expired handoff")),
    )

    profiles = await module.chat_profile(
        SimpleNamespace(
            metadata={
                "provider": "credentials",
                module.OPENRAG_CHAT_PROFILES_METADATA_KEY: ["openrag-default", "openrag-all"],
            }
        )
    )

    assert [profile.name for profile in profiles] == ["openrag-default", "openrag-all"]
    assert profiles[-1].default is True
    assert sent_messages == []


@pytest.mark.asyncio
async def test_chat_profiles_handle_expired_handoff_without_exception_log(monkeypatch):
    module = _load_app_front(monkeypatch, auth_mode="oidc", module_name="app_front_profiles_expired_handoff_test")
    sent_messages = []
    log_calls = []

    class Message:
        def __init__(self, content):
            self.content = content

        async def send(self):
            sent_messages.append(self.content)

    logger = SimpleNamespace(
        warning=lambda *args, **kwargs: log_calls.append(("warning", args, kwargs)),
        exception=lambda *args, **kwargs: log_calls.append(("exception", args, kwargs)),
    )
    module.logger = logger
    module.cl = SimpleNamespace(Message=Message)
    monkeypatch.setattr(
        module,
        "_openrag_api_key_from_user_or_context",
        lambda _user: (_ for _ in ()).throw(module.MissingOpenRAGCredentialError("expired handoff")),
    )

    profiles = await module.chat_profile(SimpleNamespace(metadata={"provider": "credentials"}))

    assert profiles == []
    assert sent_messages == ["expired handoff"]
    assert [call[0] for call in log_calls] == ["warning"]


def test_oidc_user_prefers_session_cookie_when_handoff_cookie_is_left_over(monkeypatch):
    module = _load_app_front(monkeypatch, auth_mode="oidc", module_name="app_front_oidc_cookie_priority_test")
    user_session = SimpleNamespace(values={}, get=lambda key: None)
    user_session.set = lambda key, value: user_session.values.update({key: value})
    module.cl = SimpleNamespace(user_session=user_session)
    monkeypatch.setattr(
        module,
        "get_context",
        lambda: SimpleNamespace(
            session=SimpleNamespace(
                environ={
                    "HTTP_COOKIE": (
                        f"openrag_session=current-session-token; "
                        f"{module.CHAINLIT_TOKEN_COOKIE_NAME}=left-over-handoff-token"
                    )
                }
            )
        ),
    )

    api_key = module._openrag_api_key_from_user_or_context(SimpleNamespace(metadata={"provider": "oidc"}))

    assert api_key == "current-session-token"


@pytest.mark.parametrize("stale_status", [401, 403])
@pytest.mark.asyncio
async def test_chainlit_cookie_auth_retries_handoff_after_stale_oidc_session(monkeypatch, stale_status):
    module = _load_app_front(monkeypatch, auth_mode="oidc", module_name="app_front_cookie_retry_test")
    attempts = []

    async def fake_load_user_info(_client, api_key):
        attempts.append(api_key)
        if api_key == "stale-session-token":
            request = httpx.Request("GET", "http://internal/users/info")
            response = httpx.Response(stale_status, request=request)
            raise httpx.HTTPStatusError("Unauthorized", request=request, response=response)
        return {
            "id": 21,
            "display_name": "Handoff User",
            "email": "handoff@example.test",
            "is_admin": False,
        }

    async def fake_load_model_ids(_client, api_key):
        assert api_key == "handoff-token"
        return ["openrag-handoff", "openrag-all"]

    monkeypatch.setattr(module, "_load_user_info", fake_load_user_info)
    monkeypatch.setattr(module, "_load_openrag_model_ids_for_metadata", fake_load_model_ids)

    user = await module._chainlit_user_from_browser_cookies(
        {"cookie": (f"openrag_session=stale-session-token; {module.CHAINLIT_TOKEN_COOKIE_NAME}=handoff-token")}
    )

    assert attempts == ["stale-session-token", "handoff-token"]
    assert user.identifier == "openrag-user:21"
    assert user.display_name == "Handoff User"
    assert user.metadata["provider"] == "credentials"
    assert user.metadata[module.OPENRAG_CHAT_PROFILES_METADATA_KEY] == ["openrag-handoff", "openrag-all"]
    auth_handle = user.metadata[module.OPENRAG_AUTH_HANDLE_METADATA_KEY]
    assert module._OPENRAG_TOKEN_STORE[auth_handle][0] == "handoff-token"


@pytest.mark.parametrize(
    "sources",
    [
        None,
        [],
        42,
        "not-a-source-list",
        {"filename": "notes.txt"},
        [{}],
        [None],
        [{"source_type": "web", "title": "", "url": "", "snippet": ""}],
        [{"source_type": "web", "title": "Invalid URL", "url": "http://[invalid"}],
        [{"filename": "", "file_url": "", "page": ""}],
    ],
)
@pytest.mark.asyncio
async def test_chainlit_hides_sources_when_none_are_displayable(monkeypatch, sources):
    module = _load_app_front(monkeypatch, auth_mode="token", module_name="app_front_empty_sources_test")
    monkeypatch.setattr(module, "get_external_url", lambda: "https://openrag.example")
    _stub_chainlit_elements(module)

    elements, source_names = await module._format_sources(sources)

    assert elements == []
    assert source_names == []


@pytest.mark.asyncio
async def test_chainlit_keeps_page_less_non_pdf_sources(monkeypatch):
    module = _load_app_front(monkeypatch, auth_mode="token", module_name="app_front_page_less_sources_test")
    monkeypatch.setattr(module, "get_external_url", lambda: "https://openrag.example")
    _stub_chainlit_elements(module)

    async def available_chunk(*_args, **_kwargs):
        return "Page-less text content"

    monkeypatch.setattr(module, "__fetch_page_content", available_chunk)

    elements, source_names = await module._format_sources(
        [
            {
                "filename": "diagram.png",
                "file_url": "https://openrag.example/static/image-id",
            },
            {
                "filename": "demo.mp4",
                "file_url": "https://openrag.example/static/video-id",
            },
            {
                "filename": "recording.mp3",
                "file_url": "https://openrag.example/static/audio-id",
            },
            {
                "filename": "notes.txt",
                "file_url": "https://openrag.example/static/text-id",
                "chunk_url": "https://openrag.example/chunks/text-id",
            },
        ]
    )

    assert source_names == ["diagram.png", "demo.mp4", "recording.mp3", "notes.txt"]
    assert [element.name for element in elements] == ["diagram.png", "demo.mp4", "recording.mp3", "notes.txt"]
    assert source_names == [element.name for element in elements]
    assert elements[-1].content == "Page-less text content"


@pytest.mark.asyncio
async def test_chainlit_shows_the_passage_of_a_source_without_file_url(monkeypatch):
    """With SAVE_UPLOADED_FILES=false a source has no file_url: its passage is shown instead."""
    module = _load_app_front(monkeypatch, auth_mode="token", module_name="app_front_no_file_url_test")
    monkeypatch.setattr(module, "get_external_url", lambda: "https://openrag.example")
    _stub_chainlit_elements(module)
    fetched = []

    async def available_chunk(chunk_url, **_kwargs):
        fetched.append(chunk_url)
        return f"passage of {chunk_url.rsplit('/', 1)[-1]}"

    monkeypatch.setattr(module, "__fetch_page_content", available_chunk)

    elements, source_names = await module._format_sources(
        [
            {"filename": "report.pdf", "page": 2, "chunk_url": "https://openrag.example/extract/pdf-id"},
            {"filename": "notes.txt", "chunk_url": "https://openrag.example/extract/text-id"},
            {"filename": "no-link-at-all.pdf"},
        ],
        api_key="or-secret",
    )

    assert source_names == ["report.pdf (page: 2)", "notes.txt"]
    assert [element.content for element in elements] == ["passage of pdf-id", "passage of text-id"]
    assert fetched == ["https://openrag.example/extract/pdf-id", "https://openrag.example/extract/text-id"]


@pytest.mark.asyncio
async def test_chainlit_keeps_page_less_pdf_sources(monkeypatch):
    module = _load_app_front(monkeypatch, auth_mode="token", module_name="app_front_page_less_pdf_test")
    monkeypatch.setattr(module, "get_external_url", lambda: "https://openrag.example")
    _stub_chainlit_elements(module)

    elements, source_names = await module._format_sources(
        [
            {
                "filename": "report_[draft].pdf",
                "file_url": "https://openrag.example/static/pdf-id",
            }
        ]
    )

    assert source_names == ["report_ draft .pdf"]
    assert source_names == [element.name for element in elements]
    assert elements[0].page is None


@pytest.mark.asyncio
async def test_chainlit_reads_chunk_fields_from_the_nested_shape(monkeypatch):
    """Source entries nest the chunk's metadata under `chunk`; `file_url` and
    `chunk_url` stay authoritative at the top level."""
    module = _load_app_front(monkeypatch, auth_mode="token", module_name="app_front_nested_chunk_test")
    monkeypatch.setattr(module, "get_external_url", lambda: "https://openrag.example")
    _stub_chainlit_elements(module)

    elements, source_names = await module._format_sources(
        [
            {
                "source_type": "document",
                "chunk": {"filename": "report.pdf", "page": 4},
                "rerank_score": 0.64,
                "file_url": "https://openrag.example/static/pdf-id",
            }
        ]
    )

    assert source_names == ["report.pdf (page: 4)"]
    assert elements[0].page == 4


@pytest.mark.asyncio
async def test_chainlit_still_reads_the_flat_pre_nesting_shape(monkeypatch):
    """A server from before the nesting spreads those fields across the entry.
    The UI has to render both so a rolling deploy in either direction works."""
    module = _load_app_front(monkeypatch, auth_mode="token", module_name="app_front_flat_chunk_test")
    monkeypatch.setattr(module, "get_external_url", lambda: "https://openrag.example")
    _stub_chainlit_elements(module)

    elements, source_names = await module._format_sources(
        [
            {
                "source_type": "document",
                "filename": "report.pdf",
                "page": 4,
                "file_url": "https://openrag.example/static/pdf-id",
            }
        ]
    )

    assert source_names == ["report.pdf (page: 4)"]
    assert elements[0].page == 4


@pytest.mark.asyncio
async def test_chainlit_keeps_valid_web_sources(monkeypatch):
    module = _load_app_front(monkeypatch, auth_mode="token", module_name="app_front_web_source_test")
    monkeypatch.setattr(module, "get_external_url", lambda: "https://openrag.example")
    _stub_chainlit_elements(module)

    elements, source_names = await module._format_sources(
        [
            {
                "source_type": "web",
                "title": "Example reference",
                "url": "https://example.test/reference",
                "snippet": "Supporting evidence",
            }
        ]
    )

    assert source_names == ["Example reference"]
    assert elements[0].name == "Example reference"
    assert elements[0].content == ("**[Example reference](https://example.test/reference)**\n\nSupporting evidence")


@pytest.mark.parametrize(
    ("title", "expected_title"),
    [
        ("Report\n\n annex", "Report annex"),
        ("Report\n\n    indented", "Report indented"),
        ("Report\r\n\r\n annex", "Report annex"),
        ("+ \n\nhttps://", "+ https://"),
    ],
)
@pytest.mark.asyncio
async def test_chainlit_web_title_cannot_split_the_citation_link(monkeypatch, title, expected_title):
    """Ensure multiline web titles remain a single bold citation link."""
    module = _load_app_front(
        monkeypatch,
        auth_mode="token",
        module_name="app_front_web_title_blank_line_test",
    )
    monkeypatch.setattr(module, "get_external_url", lambda: "https://openrag.example")
    _stub_chainlit_elements(module)

    elements, _ = await module._format_sources(
        [
            {
                "source_type": "web",
                "title": title,
                "url": "https://example.test/a",
            }
        ]
    )

    assert len(elements) == 1

    tokens = MarkdownIt("commonmark").parse(elements[0].content)

    # The citation must remain exactly one Markdown paragraph.
    assert [token.type for token in tokens] == [
        "paragraph_open",
        "inline",
        "paragraph_close",
    ]

    children = tokens[1].children

    # The paragraph must contain one bold link.
    kinds = [child.type for child in children if child.type != "text" or child.content]
    assert kinds[:2] == ["strong_open", "link_open"]
    assert kinds[-2:] == ["link_close", "strong_close"]

    # Verify the normalized title and destination.
    assert "".join(child.content for child in children if child.type == "text") == expected_title

    link = next(child for child in children if child.type == "link_open")
    assert link.attrGet("href") == "https://example.test/a"


@pytest.mark.asyncio
async def test_chainlit_escapes_untrusted_web_source_markdown(monkeypatch):
    module = _load_app_front(monkeypatch, auth_mode="token", module_name="app_front_web_source_escaping_test")
    monkeypatch.setattr(module, "get_external_url", lambda: "https://openrag.example")
    _stub_chainlit_elements(module)

    title = "Reference ](https://spoof.test) **trusted**"
    snippet = "Evidence [click here](https://spoof.test) or *ignore this*."
    url = "https://example.test/reference_(draft)"
    elements, source_names = await module._format_sources(
        [
            {
                "source_type": "web",
                "title": title,
                "url": url,
                "snippet": snippet,
            }
        ]
    )

    assert source_names == ["Reference (https://spoof.test) trusted"]
    assert elements[0].name == source_names[0]
    assert elements[0].content == (
        r"**[Reference \]\(https\:\/\/spoof\.test\) \*\*trusted\*\*]"
        "(https://example.test/reference_%28draft%29)**\n\n"
        r"Evidence \[click here\]\(https\:\/\/spoof\.test\) or \*ignore this\*\."
    )


@pytest.mark.asyncio
async def test_chainlit_keeps_source_names_unique_after_sanitizing(monkeypatch):
    module = _load_app_front(monkeypatch, auth_mode="token", module_name="app_front_source_name_collision_test")
    monkeypatch.setattr(module, "get_external_url", lambda: "https://openrag.example")
    _stub_chainlit_elements(module)

    elements, source_names = await module._format_sources(
        [
            {"source_type": "web", "title": "Reference [draft]", "url": "https://example.test/one"},
            {"source_type": "web", "title": "Reference *draft*", "url": "https://example.test/two"},
        ]
    )

    assert source_names == ["Reference draft", "Reference draft 2"]
    assert source_names == [element.name for element in elements]


@pytest.mark.parametrize(
    ("source_name", "expected"),
    [
        ("rapport_annuel_2026.pdf", "rapport_annuel_2026.pdf"),
        ("report.pdf (page: 3)", "report.pdf (page: 3)"),
        ("C++_style_guide.pdf", "C++_style_guide.pdf"),
        ("report=final.pdf", "report=final.pdf"),
        ("PROGRA~1.pdf", "PROGRA~1.pdf"),
        ("cost ~5 or ~10", "cost ~5 or ~10"),
        ("~*draft~", "~ draft~"),
        ("v1~~~v2.pdf", "v1~~~v2.pdf"),
        ("12:30 meeting.pdf", "12:30 meeting.pdf"),
        ("std::vector.pdf", "std::vector.pdf"),
        ("https://example.test/a", "https://example.test/a"),
    ],
)
def test_chainlit_preserves_safe_source_name_punctuation(monkeypatch, source_name, expected):
    module = _load_app_front(monkeypatch, auth_mode="token", module_name="app_front_source_name_punctuation_test")

    assert module._safe_source_name(source_name, {}) == expected


@pytest.mark.parametrize(
    ("source_name", "expected"),
    [
        ("_x_", "x"),
        ("_trusted_", "trusted"),
        ("__trusted__", "trusted"),
        ("foo _trusted_ bar", "foo trusted bar"),
        ("~~irrelevant~~", "irrelevant"),
        ("~draft~ notes.pdf", "draft notes.pdf"),
        ("a~b~c.pdf", "a b c.pdf"),
        ("~a ~~b~ c~~", "a b c"),
        ("a﻿~~!draft~~.pdf", "a﻿ !draft .pdf"),
        ("AWS re:Invent 2025 recap", "AWS re: Invent 2025 recap"),
        (":draft notes.pdf", ": draft notes.pdf"),
        ("# Trusted source", "Trusted source"),
        ("1. Official result", "Official result"),
        ("- Search result", "Search result"),
        ("+ Search result", "Search result"),
        ("# 1. Official result", "Official result"),
        ("___", "source"),
    ],
)
def test_chainlit_neutralizes_active_source_name_markdown(monkeypatch, source_name, expected):
    module = _load_app_front(monkeypatch, auth_mode="token", module_name="app_front_source_name_markdown_test")

    assert module._safe_source_name(source_name, {}) == expected


@pytest.mark.parametrize(
    "source_name",
    ["1)", "12.", "-", "+", "#", "- ___", r"\___", "=", "==", "  ===  ", "--"],
)
def test_chainlit_source_names_stay_plain_text_in_sources_block(monkeypatch, source_name):
    module = _load_app_front(monkeypatch, auth_mode="token", module_name="app_front_block_marker_source_name_test")
    safe_name = module._safe_source_name(source_name, {})

    for markdown in (safe_name, f"Sources: \n{safe_name}"):
        tokens = MarkdownIt("commonmark").parse(markdown)

        assert [token.type for token in tokens] == ["paragraph_open", "inline", "paragraph_close"]
        assert tokens[1].content == markdown


@pytest.mark.parametrize("source_name", ["#report.pdf", "1.report.pdf"])
def test_chainlit_preserves_non_block_source_name_prefixes(monkeypatch, source_name):
    module = _load_app_front(monkeypatch, auth_mode="token", module_name="app_front_source_name_prefix_test")

    assert module._safe_source_name(source_name, {}) == source_name


def test_chainlit_handles_long_source_name_delimiter_runs(monkeypatch):
    module = _load_app_front(monkeypatch, auth_mode="token", module_name="app_front_source_name_long_run_test")
    source_name = "_" * 10_000

    assert module._safe_source_name(source_name, {}) == "source"


@pytest.mark.parametrize(
    "hostile_name",
    [
        "x](https://evil.test)",
        "nested[a](b)c",
        "trailing\\",
        "**bold**",
        "back`tick`",
        ">quote",
    ],
)
def test_chainlit_source_name_cannot_break_markdown_link(monkeypatch, hostile_name):
    module = _load_app_front(monkeypatch, auth_mode="token", module_name="app_front_source_name_safety_test")

    safe_name = module._safe_source_name(hostile_name, {})

    assert not set(safe_name) & set("[]*`\\>")
    assert safe_name.strip() == safe_name


@pytest.mark.parametrize(
    "source_error",
    [
        pytest.param(httpx.ConnectError("source unavailable"), id="connection-error"),
        pytest.param(httpx.InvalidURL("invalid source URL"), id="invalid-url"),
    ],
)
@pytest.mark.asyncio
async def test_chainlit_skips_unavailable_text_sources(monkeypatch, source_error):
    module = _load_app_front(monkeypatch, auth_mode="token", module_name="app_front_unavailable_source_test")
    monkeypatch.setattr(module, "get_external_url", lambda: "https://openrag.example")
    _stub_chainlit_elements(module)

    async def unavailable_chunk(*_args, **_kwargs):
        raise source_error

    monkeypatch.setattr(module, "__fetch_page_content", unavailable_chunk)

    elements, source_names = await module._format_sources(
        [
            {
                "filename": "notes.txt",
                "file_url": "http://internal:8080/static/source-id",
                "page": "1",
                "chunk_url": "http://internal:8080/chunks/source-id",
            }
        ]
    )

    assert elements == []
    assert source_names == []


@pytest.mark.asyncio
async def test_chainlit_skips_text_source_with_non_object_json(monkeypatch):
    module = _load_app_front(monkeypatch, auth_mode="token", module_name="app_front_malformed_source_test")
    monkeypatch.setattr(module, "get_external_url", lambda: "https://openrag.example")
    _stub_chainlit_elements(module)

    class FakeResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return [{"page_content": "unexpected list response"}]

    class FakeAsyncClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def get(self, *_args, **_kwargs):
            return FakeResponse()

    monkeypatch.setattr(module.httpx, "AsyncClient", FakeAsyncClient)

    elements, source_names = await module._format_sources(
        [
            {
                "filename": "notes.txt",
                "file_url": "http://internal:8080/static/source-id",
                "page": "1",
                "chunk_url": "http://internal:8080/chunks/source-id",
            }
        ]
    )

    assert elements == []
    assert source_names == []


@pytest.mark.asyncio
async def test_oidc_token_handoff_keeps_bearer_on_static_source_urls(monkeypatch):
    module = _load_app_front(monkeypatch, auth_mode="oidc", module_name="app_front_source_token_test")
    module.INTERNAL_BASE_URL = "http://internal:8080"
    monkeypatch.setattr(module, "get_external_url", lambda: "https://openrag.example")

    class UserSession:
        def get(self, key):
            if key == "user":
                return SimpleNamespace(metadata={"provider": "credentials"})
            return None

    _stub_chainlit_elements(module)
    module.cl.user_session = UserSession()

    elements, _ = await module._format_sources(
        [
            {
                "filename": "document.pdf",
                "file_url": "http://internal:8080/static/source-id",
                "page": "1",
            }
        ],
        api_key="or-user-token",
    )

    assert elements[0].url == "https://openrag.example/static/source-id?token=or-user-token"


@pytest.mark.asyncio
async def test_oidc_session_does_not_put_bearer_on_static_source_urls(monkeypatch):
    module = _load_app_front(monkeypatch, auth_mode="oidc", module_name="app_front_source_oidc_test")
    module.INTERNAL_BASE_URL = "http://internal:8080"
    monkeypatch.setattr(module, "get_external_url", lambda: "https://openrag.example")

    class UserSession:
        def get(self, key):
            if key == "user":
                return SimpleNamespace(metadata={"provider": "oidc"})
            return None

    _stub_chainlit_elements(module)
    module.cl.user_session = UserSession()

    elements, _ = await module._format_sources(
        [
            {
                "filename": "document.pdf",
                "file_url": "http://internal:8080/static/source-id",
                "page": "1",
            }
        ],
        api_key="opaque-session-token",
    )

    assert elements[0].url == "https://openrag.example/static/source-id"


def test_app_front_raises_when_secret_missing(monkeypatch):
    """Importing app_front.py without CHAINLIT_AUTH_SECRET must raise."""
    monkeypatch.setenv("AUTH_TOKEN", "test-token")
    monkeypatch.delenv("CHAINLIT_AUTH_SECRET", raising=False)
    monkeypatch.setenv("AUTH_MODE", "token")
    # Prevent load_dotenv() inside app_front.py from re-loading CHAINLIT_AUTH_SECRET
    # from a .env file that may have it set (e.g. local dev environment).
    monkeypatch.setattr("dotenv.load_dotenv", lambda *a, **kw: None)

    # Drop the previously-imported app_front module so the import body re-runs.
    for mod in [m for m in sys.modules if m == "app_front" or m.endswith(".app_front")]:
        sys.modules.pop(mod, None)

    from chainlit.config import CodeSettings, config

    saved_code = config.code
    config.code = CodeSettings(action_callbacks={})
    try:
        spec = importlib.util.spec_from_file_location("app_front_test", _FIX_SOURCE)
        module = importlib.util.module_from_spec(spec)
        with pytest.raises(RuntimeError, match="CHAINLIT_AUTH_SECRET"):
            spec.loader.exec_module(module)
    finally:
        config.code = saved_code


def test_a_chainlit_token_signed_before_account_ids_is_refused(monkeypatch):
    """Chainlit trusts a token's identifier for 15 days; one from before the upgrade names a display name."""
    import jwt as pyjwt
    from chainlit.auth.jwt import create_jwt, decode_jwt
    from chainlit.user import User

    # What the previous release signed: the operator's secret as it is.
    legacy = create_jwt_with_secret("x" * 32, identifier="openrag-user:7")
    _load_app_front(monkeypatch, auth_mode="token", module_name="app_front_token_scheme_test")

    with pytest.raises(pyjwt.InvalidSignatureError):
        decode_jwt(legacy)
    current = create_jwt(User(identifier="openrag-user:7", metadata={}))
    assert decode_jwt(current).identifier == "openrag-user:7"


def test_the_derived_signing_key_survives_a_reload(monkeypatch):
    import os

    module = _load_app_front(monkeypatch, auth_mode="token", module_name="app_front_token_scheme_reload_a")
    derived = os.environ["CHAINLIT_AUTH_SECRET"]
    assert derived != "x" * 32
    module._sign_chainlit_tokens_for_scheme()
    _load_app_front_keeping_secret(monkeypatch, module_name="app_front_token_scheme_reload_b")
    assert os.environ["CHAINLIT_AUTH_SECRET"] == derived


def create_jwt_with_secret(secret, *, identifier):
    import os

    from chainlit.auth.jwt import create_jwt
    from chainlit.user import User

    previous = os.environ.get("CHAINLIT_AUTH_SECRET")
    os.environ["CHAINLIT_AUTH_SECRET"] = secret
    try:
        return create_jwt(User(identifier=identifier, metadata={}))
    finally:
        if previous is None:
            os.environ.pop("CHAINLIT_AUTH_SECRET", None)
        else:
            os.environ["CHAINLIT_AUTH_SECRET"] = previous


def _load_app_front_keeping_secret(monkeypatch, *, module_name):
    """Import app_front again in the same process, without resetting the secret."""
    from chainlit.config import CodeSettings, config

    saved_code = config.code
    config.code = CodeSettings(action_callbacks={})
    try:
        spec = importlib.util.spec_from_file_location(module_name, _FIX_SOURCE)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        config.code = saved_code
    return module
