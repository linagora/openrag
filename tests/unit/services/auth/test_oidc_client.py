from __future__ import annotations

import time
from typing import Any

import httpx
import pytest

pytest.importorskip("authlib")

from authlib.jose import JsonWebKey, JsonWebToken  # noqa: E402
from services.auth import oidc_client as oidc_module  # noqa: E402
from services.auth.oidc_client import OIDCClient  # noqa: E402

ISSUER = "https://idp.example.com/realms/openrag"
CLIENT_ID = "openrag-client"

_RSA_PRIVATE = JsonWebKey.generate_key("RSA", 2048, is_private=True)
_RSA_PUBLIC_JWK = _RSA_PRIVATE.as_dict()
_RSA_PUBLIC_JWK["use"] = "sig"
_RSA_PUBLIC_JWK["alg"] = "RS256"
_RSA_PUBLIC_JWK["kid"] = "test-key-1"
JWKS_RESPONSE = {"keys": [_RSA_PUBLIC_JWK]}


def _sign_jwt(payload: dict[str, Any]) -> str:
    token = JsonWebToken(["RS256"]).encode({"alg": "RS256", "kid": "test-key-1"}, payload, _RSA_PRIVATE)
    return token.decode() if isinstance(token, bytes) else token


def _logout_token(
    *,
    iat: int,
    exp: int | None = None,
    overrides: dict[str, Any] | None = None,
    omit: tuple[str, ...] = (),
) -> str:
    payload: dict[str, Any] = {
        "iss": ISSUER,
        "aud": CLIENT_ID,
        "iat": iat,
        "jti": "logout-jti-1",
        "events": {"http://schemas.openid.net/event/backchannel-logout": {}},
        "sid": "sid-1",
        "sub": "sub-1",
    }
    if exp is not None:
        payload["exp"] = exp
    if overrides:
        payload.update(overrides)
    for claim_name in omit:
        payload.pop(claim_name, None)
    return _sign_jwt(payload)


def _client() -> OIDCClient:
    client = OIDCClient(
        issuer=ISSUER,
        client_id=CLIENT_ID,
        client_secret="secret",
        redirect_uri="https://openrag.example.com/auth/callback",
        scopes="openid",
    )
    client._metadata = {"issuer": ISSUER, "jwks_uri": f"{ISSUER}/certs"}
    client._metadata_fetched_at = time.time()
    client._jwks = JsonWebKey.import_key_set(JWKS_RESPONSE)
    client._jwks_fetched_at = time.time()
    return client


@pytest.mark.asyncio
async def test_verify_logout_token_accepts_current_token_without_exp(monkeypatch) -> None:
    now = 1_700_000_000
    monkeypatch.setattr(oidc_module.time, "time", lambda: now)

    claims = await _client().verify_logout_token(_logout_token(iat=now))

    assert claims.jti == "logout-jti-1"
    assert claims.exp is None


@pytest.mark.asyncio
async def test_verify_logout_token_rejects_stale_token_without_exp(monkeypatch) -> None:
    now = 1_700_000_000
    monkeypatch.setattr(oidc_module.time, "time", lambda: now)

    token = _logout_token(iat=now - 10_000)

    with pytest.raises(ValueError, match="too old"):
        await _client().verify_logout_token(token)


@pytest.mark.asyncio
async def test_verify_logout_token_rejects_future_iat_without_exp(monkeypatch) -> None:
    now = 1_700_000_000
    monkeypatch.setattr(oidc_module.time, "time", lambda: now)

    token = _logout_token(iat=now + 120)

    with pytest.raises(ValueError, match="not yet valid"):
        await _client().verify_logout_token(token)


@pytest.mark.asyncio
async def test_verify_logout_token_accepts_sid_without_sub(monkeypatch) -> None:
    now = 1_700_000_000
    monkeypatch.setattr(oidc_module.time, "time", lambda: now)
    token = _logout_token(iat=now, omit=("sub",))

    claims = await _client().verify_logout_token(token)

    assert claims.sub is None
    assert claims.sid == "sid-1"


@pytest.mark.asyncio
async def test_verify_logout_token_accepts_null_sub_with_valid_sid(monkeypatch) -> None:
    now = 1_700_000_000
    monkeypatch.setattr(oidc_module.time, "time", lambda: now)
    token = _logout_token(iat=now, overrides={"sub": None})

    claims = await _client().verify_logout_token(token)

    assert claims.sub is None
    assert claims.sid == "sid-1"


@pytest.mark.asyncio
async def test_verify_logout_token_accepts_null_sid_with_valid_sub(monkeypatch) -> None:
    now = 1_700_000_000
    monkeypatch.setattr(oidc_module.time, "time", lambda: now)
    token = _logout_token(iat=now, overrides={"sid": None})

    claims = await _client().verify_logout_token(token)

    assert claims.sub == "sub-1"
    assert claims.sid is None


@pytest.mark.asyncio
async def test_verify_logout_token_rejects_both_null_sub_and_sid(monkeypatch) -> None:
    now = 1_700_000_000
    monkeypatch.setattr(oidc_module.time, "time", lambda: now)
    token = _logout_token(iat=now, overrides={"sub": None, "sid": None})

    with pytest.raises(ValueError, match="must contain sub or sid"):
        await _client().verify_logout_token(token)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("claim_name", "claim_value"),
    [("sub", {"unexpected": "object"}), ("sid", ["unexpected", "list"])],
)
async def test_verify_logout_token_rejects_non_string_subject_or_session_id(
    monkeypatch, claim_name: str, claim_value: Any
) -> None:
    now = 1_700_000_000
    monkeypatch.setattr(oidc_module.time, "time", lambda: now)
    token = _logout_token(iat=now, overrides={claim_name: claim_value})

    with pytest.raises(ValueError, match=f"{claim_name} claim must be a non-empty string"):
        await _client().verify_logout_token(token)


@pytest.mark.asyncio
async def test_verify_logout_token_rejects_missing_subject_and_session_id(monkeypatch) -> None:
    now = 1_700_000_000
    monkeypatch.setattr(oidc_module.time, "time", lambda: now)
    token = _logout_token(iat=now, omit=("sub", "sid"))

    with pytest.raises(ValueError, match="must contain sub or sid"):
        await _client().verify_logout_token(token)


@pytest.mark.asyncio
async def test_verify_logout_token_rejects_non_string_jti(monkeypatch) -> None:
    now = 1_700_000_000
    monkeypatch.setattr(oidc_module.time, "time", lambda: now)
    token = _logout_token(iat=now, overrides={"jti": ["unexpected", "list"]})

    with pytest.raises(ValueError, match="missing jti claim"):
        await _client().verify_logout_token(token)


# ---------------------------------------------------------------------------
# JWKS reload on IdP key rotation (#1492)
# ---------------------------------------------------------------------------

_ROTATED_PRIVATE = JsonWebKey.generate_key("RSA", 2048, is_private=True)
_ROTATED_PUBLIC_JWK = _ROTATED_PRIVATE.as_dict()
_ROTATED_PUBLIC_JWK.update({"use": "sig", "alg": "RS256", "kid": "test-key-2"})


def _sign_with(private_key: Any, kid: str, payload: dict[str, Any]) -> str:
    token = JsonWebToken(["RS256"]).encode({"alg": "RS256", "kid": kid}, payload, private_key)
    return token.decode() if isinstance(token, bytes) else token


def _id_token_payload(now: int) -> dict[str, Any]:
    return {"iss": ISSUER, "aud": CLIENT_ID, "sub": "sub-1", "iat": now, "exp": now + 300}


def _client_serving_jwks(jwks: dict[str, Any]) -> tuple[OIDCClient, list[str]]:
    """A client whose cached JWKS holds only k1 and whose IdP now serves ``jwks``."""
    fetched: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        fetched.append(str(request.url))
        return httpx.Response(200, json=jwks)

    client = _client()
    client._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return client, fetched


@pytest.mark.asyncio
@pytest.mark.parametrize("keep_old_key", [True, False])
async def test_verify_id_token_reloads_jwks_once_on_unknown_kid(monkeypatch, keep_old_key: bool) -> None:
    now = 1_700_000_000
    monkeypatch.setattr(oidc_module.time, "time", lambda: now)
    served = [_RSA_PUBLIC_JWK, _ROTATED_PUBLIC_JWK] if keep_old_key else [_ROTATED_PUBLIC_JWK]
    client, fetched = _client_serving_jwks({"keys": served})

    token = _sign_with(_ROTATED_PRIVATE, "test-key-2", _id_token_payload(now))
    claims = await client._verify_id_token(token, expected_nonce=None)

    assert claims["sub"] == "sub-1"
    assert fetched == [f"{ISSUER}/certs"]


@pytest.mark.asyncio
async def test_verify_logout_token_reloads_jwks_once_on_unknown_kid(monkeypatch) -> None:
    now = 1_700_000_000
    monkeypatch.setattr(oidc_module.time, "time", lambda: now)
    client, fetched = _client_serving_jwks({"keys": [_ROTATED_PUBLIC_JWK]})
    payload = {
        "iss": ISSUER,
        "aud": CLIENT_ID,
        "iat": now,
        "jti": "logout-jti-1",
        "events": {"http://schemas.openid.net/event/backchannel-logout": {}},
        "sid": "sid-1",
    }

    claims = await client.verify_logout_token(_sign_with(_ROTATED_PRIVATE, "test-key-2", payload))

    assert claims.sid == "sid-1"
    assert fetched == [f"{ISSUER}/certs"]


@pytest.mark.asyncio
async def test_kid_still_unknown_after_reload_fails_after_one_fetch(monkeypatch) -> None:
    now = 1_700_000_000
    monkeypatch.setattr(oidc_module.time, "time", lambda: now)
    client, fetched = _client_serving_jwks(JWKS_RESPONSE)
    token = _sign_with(_ROTATED_PRIVATE, "test-key-2", _id_token_payload(now))

    with pytest.raises(ValueError, match="Key not found"):
        await client._verify_id_token(token, expected_nonce=None)
    with pytest.raises(ValueError, match="Key not found"):
        await client.verify_logout_token(token)

    assert fetched == [f"{ISSUER}/certs"] * 2


@pytest.mark.asyncio
async def test_unrelated_value_error_does_not_reload_jwks(monkeypatch) -> None:
    now = 1_700_000_000
    monkeypatch.setattr(oidc_module.time, "time", lambda: now)
    client, fetched = _client_serving_jwks(JWKS_RESPONSE)

    def boom(self, *args, **kwargs):
        raise ValueError("something else")

    monkeypatch.setattr(oidc_module.JsonWebToken, "decode", boom)

    with pytest.raises(ValueError, match="something else"):
        await client._verify_id_token(_sign_jwt(_id_token_payload(now)), expected_nonce=None)

    assert fetched == []
