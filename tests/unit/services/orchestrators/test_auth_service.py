"""Unit tests for :class:`AuthService` (Phase 8A.1).

The OIDC primitives (PKCE/state generation, state-cookie signing, Fernet
token encryption, opaque session-token issuance) are exercised for real;
only the IdP-facing :class:`OIDCClient` and the persistence repos are
faked. Each test asserts behaviour the legacy router used to own.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta

import pytest
from core.auth.chainlit import CHAINLIT_IDP_LOGOUT_MAX_AGE_SECONDS
from core.config.auth import OIDCConfig
from core.models.user import FileSlotGrant, PartitionRole, User, UserPartition
from core.utils.exceptions import OpenRAGError
from core.utils.logging import hash_oidc_sub
from cryptography.fernet import Fernet
from loguru import logger
from services.auth import StateCookieSerializer, hash_session_token
from services.auth.oidc_client import _CLOCK_SKEW_LEEWAY, LogoutTokenClaims, TokenBundle
from services.orchestrators.auth_service import AuthService, OIDCFlowError

KEY = Fernet.generate_key().decode()


# --------------------------------------------------------------------------- #
# Fakes
# --------------------------------------------------------------------------- #


class FakeUserRepo:
    def __init__(self, users: dict[str, User] | None = None):
        self._by_ext = users or {}
        self._by_email = {
            user.email.strip().lower(): user
            for user in self._by_ext.values()
            if isinstance(user.email, str) and user.email.strip()
        }
        self.created: list[User] = []
        self.updated: list[tuple[int, dict]] = []
        self._next_id = 100

    async def get_user_by_external_id(self, external_id: str) -> User | None:
        return self._by_ext.get(external_id)

    async def get_user_by_email(self, email: str) -> User | None:
        return self._by_email.get(email.strip().lower())

    async def create_user(self, user: User) -> User:
        normalized_email = user.email.strip().lower() if user.email else None
        if normalized_email and normalized_email in self._by_email:
            raise ValueError("duplicate key value violates unique constraint")
        self._next_id += 1
        user.id = self._next_id
        user.email = normalized_email
        self.created.append(user)
        if user.external_user_id:
            self._by_ext[user.external_user_id] = user
        if user.email:
            self._by_email[user.email] = user
        return user

    async def update_user(self, user_id: int, **fields):
        self.updated.append((user_id, fields))
        for u in self._by_ext.values():
            if u.id == user_id:
                for k, v in fields.items():
                    if k == "email" and isinstance(v, str):
                        v = v.strip().lower()
                    setattr(u, k, v)
                if u.email:
                    self._by_email[u.email] = u
                return u
        return None


class FakeSessionRepo:
    def __init__(self):
        self.created = []
        self.revoked_ids: list[int] = []
        self.revoked_sids: list[str] = []
        self.revoked_users: list[int] = []
        self.revoked_lookup_windows: list = []
        self._by_hash = {}

    async def create_session(self, session):
        self.created.append(session)
        self._by_hash[session.session_token_hash] = session
        return session

    async def get_by_token_hash(self, token_hash: str):
        session = self._by_hash.get(token_hash)
        return None if session is None or session.id in self.revoked_ids else session

    async def get_recently_revoked_by_token_hash(self, token_hash: str, within):
        self.revoked_lookup_windows.append(within)
        session = self._by_hash.get(token_hash)
        return session if session is not None and session.id in self.revoked_ids else None

    async def revoke_session(self, session_id: int) -> bool:
        self.revoked_ids.append(session_id)
        return True

    async def revoke_by_sid(self, sid: str) -> int:
        self.revoked_sids.append(sid)
        return 3

    async def revoke_by_user(self, user_id: int) -> int:
        self.revoked_users.append(user_id)
        return 2


class FakeOIDCClient:
    def __init__(self, *, bundle=None, logout_claims=None, meta=None, userinfo=None):
        self._bundle = bundle
        self._logout_claims = logout_claims
        self._meta = meta or {}
        self._userinfo = userinfo or {}
        self.exchange_calls: list[dict] = []

    async def build_authorization_url(self, *, state, nonce, code_challenge):
        return f"https://idp.example/auth?state={state}&cc={code_challenge}"

    async def exchange_code(self, *, code, code_verifier, expected_nonce):
        self.exchange_calls.append({"code": code, "cv": code_verifier, "nonce": expected_nonce})
        if isinstance(self._bundle, Exception):
            raise self._bundle
        return self._bundle

    async def verify_logout_token(self, token):
        if isinstance(self._logout_claims, Exception):
            raise self._logout_claims
        return self._logout_claims

    async def discover(self):
        return self._meta

    async def fetch_userinfo(self, access_token):
        return self._userinfo


def _cfg(**over) -> OIDCConfig:
    base = {
        "enabled": True,
        "client_id": "openrag",
        "token_encryption_key": KEY,
        "claim_source": "id_token",
        "claim_mapping": "",
        "post_logout_redirect_uri": "",
        "auto_provision_login": False,
    }
    base.update(over)
    return OIDCConfig(**base)


class FakeMembershipRepo:
    """In-memory ``partition_memberships`` keyed by (user_id, partition).

    ``fk_missing`` names partitions that do not exist in ``partitions`` — an
    ``assign_partition`` against one raises, mimicking the real FK violation so
    the sync's per-membership isolation can be exercised.
    """

    def __init__(self, *, seed=None, fk_missing=None):
        # seed: list of (user_id, partition, role-str)
        self._rows: dict[tuple[int, str], str] = {(uid, part): role for uid, part, role in (seed or [])}
        self._fk_missing = set(fk_missing or [])
        self.assigned: list[tuple[int, str, str]] = []
        self.updated: list[tuple[int, str, str]] = []
        self.removed: list[tuple[int, str]] = []

    async def list_user_partitions(self, user_id: int):
        return [
            UserPartition(user_id=uid, partition=part, role=PartitionRole(role))
            for (uid, part), role in self._rows.items()
            if uid == user_id
        ]

    async def list_partition_users(self, partition: str):
        return [
            UserPartition(user_id=uid, partition=part, role=PartitionRole(role))
            for (uid, part), role in self._rows.items()
            if part == partition
        ]

    async def assign_partition(self, assignment: UserPartition):
        if assignment.partition in self._fk_missing:
            raise RuntimeError("insert or update violates foreign key constraint")
        self._rows[(assignment.user_id, assignment.partition)] = assignment.role.value
        self.assigned.append((assignment.user_id, assignment.partition, assignment.role.value))
        return assignment

    async def update_partition_role(self, user_id: int, partition: str, role: PartitionRole) -> bool:
        self._rows[(user_id, partition)] = role.value
        self.updated.append((user_id, partition, role.value))
        return True

    async def remove_partition(self, user_id: int, partition: str) -> bool:
        existed = self._rows.pop((user_id, partition), None) is not None
        self.removed.append((user_id, partition))
        return existed


def _service(*, user_repo=None, session_repo=None, client=None, cfg=None, membership_repo=None) -> AuthService:
    return AuthService(
        user_repo=user_repo or FakeUserRepo(),
        oidc_session_repo=session_repo or FakeSessionRepo(),
        membership_repo=membership_repo if membership_repo is not None else object(),
        oidc_client=client,
        config=cfg or _cfg(),
    )


def _bundle(**over) -> TokenBundle:
    base = {
        "id_token": "idtok",
        "access_token": "acctok",
        "refresh_token": "reftok",
        "expires_in": 3600,
        "token_type": "Bearer",
        "claims": {"sub": "kc-alice", "sid": "sess-1"},
    }
    base.update(over)
    return TokenBundle(**base)


# --------------------------------------------------------------------------- #
# start_oidc_login
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_login_builds_url_and_roundtrips_state_cookie():
    svc = _service(client=FakeOIDCClient())
    result = await svc.start_oidc_login("/dashboard")

    assert result.authorization_url.startswith("https://idp.example/auth?state=")
    payload = StateCookieSerializer(secret_key=KEY).loads(result.state_cookie_value)
    assert payload.next_url == "/dashboard"
    # The state in the signed cookie must match the one in the auth URL.
    assert f"state={payload.state}" in result.authorization_url


@pytest.mark.asyncio
async def test_login_sanitizes_open_redirect():
    svc = _service(client=FakeOIDCClient())
    result = await svc.start_oidc_login("//evil.com/phish")
    payload = StateCookieSerializer(secret_key=KEY).loads(result.state_cookie_value)
    assert payload.next_url == "/"


# Regression for #360 — backslash-host and CRLF/NUL injection in next_url.
@pytest.mark.parametrize(
    "evil",
    [
        "/\\evil.com/phish",  # Chrome/Edge treat /\evil as netloc=evil.com
        "/\\\\evil.com",
        "/path\r\nLocation: http://evil",  # CRLF response splitting
        "/path\n\nSet-Cookie: stolen=1",
        "/path\x00admin",
        "//evil.com",
        "http://evil.com",
    ],
)
@pytest.mark.asyncio
async def test_login_blocks_backslash_and_crlf_in_next_url(evil):
    svc = _service(client=FakeOIDCClient())
    result = await svc.start_oidc_login(evil)
    payload = StateCookieSerializer(secret_key=KEY).loads(result.state_cookie_value)
    assert payload.next_url == "/", f"unsafe next_url leaked through: {payload.next_url!r}"


@pytest.mark.asyncio
async def test_login_preserves_safe_relative_path():
    svc = _service(client=FakeOIDCClient())
    result = await svc.start_oidc_login("/dashboard?foo=bar")
    payload = StateCookieSerializer(secret_key=KEY).loads(result.state_cookie_value)
    assert payload.next_url == "/dashboard?foo=bar"


@pytest.mark.asyncio
async def test_login_without_client_raises():
    svc = _service(client=None)
    with pytest.raises(OIDCFlowError) as ei:
        await svc.start_oidc_login("/")
    assert ei.value.status_code == 400


# --------------------------------------------------------------------------- #
# handle_oidc_callback
# --------------------------------------------------------------------------- #


async def _login_and_get_state(svc) -> tuple[str, str]:
    """Run login, return (state, signed_cookie_value)."""
    result = await svc.start_oidc_login("/home")
    payload = StateCookieSerializer(secret_key=KEY).loads(result.state_cookie_value)
    return payload.state, result.state_cookie_value


@pytest.mark.asyncio
async def test_callback_happy_path_creates_session():
    user = User(id=7, display_name="Alice", external_user_id="kc-alice")
    urepo = FakeUserRepo({"kc-alice": user})
    srepo = FakeSessionRepo()
    client = FakeOIDCClient(bundle=_bundle())
    svc = _service(user_repo=urepo, session_repo=srepo, client=client)

    state, cookie = await _login_and_get_state(svc)
    result = await svc.handle_oidc_callback(code="abc", state=state, state_cookie_raw=cookie)

    assert result.next_url == "/home"
    assert len(srepo.created) == 1
    sess = srepo.created[0]
    assert sess.user_id == 7
    assert sess.sub == "kc-alice"
    assert sess.sid == "sess-1"
    # Only the hash is persisted; the plaintext cookie must hash to it.
    assert sess.session_token_hash == hash_session_token(result.session_cookie_value)
    # IdP tokens are stored encrypted, not in the clear.
    assert sess.access_token_encrypted not in (None, b"acctok")


@pytest.fixture(params=["UTC", "Asia/Tokyo", "America/New_York"])
def process_timezone(request, monkeypatch):
    with monkeypatch.context() as env:
        env.setenv("TZ", request.param)
        time.tzset()
        yield request.param
    time.tzset()


@pytest.mark.asyncio
async def test_session_expiry_is_utc_whatever_the_process_timezone(process_timezone):
    """The database compares the stored expiry with its own UTC clock."""
    srepo = FakeSessionRepo()
    svc = _service(
        user_repo=FakeUserRepo({"kc-alice": User(id=7, external_user_id="kc-alice")}),
        session_repo=srepo,
        client=FakeOIDCClient(bundle=_bundle(refresh_token=None, expires_in=3600)),
    )
    state, cookie = await _login_and_get_state(svc)
    await svc.handle_oidc_callback(code="abc", state=state, state_cookie_raw=cookie)

    utc_now = datetime.now(UTC).replace(tzinfo=None)
    [session] = srepo.created
    assert abs(session.session_expires_at - utc_now - timedelta(hours=1)) < timedelta(minutes=1)

    assert not svc.oidc_session_needs_refresh({"access_token_expires_at": utc_now + timedelta(minutes=10)})
    assert svc.oidc_session_needs_refresh({"access_token_expires_at": utc_now - timedelta(minutes=10)})


@pytest.mark.asyncio
async def test_callback_missing_code_or_state():
    svc = _service(client=FakeOIDCClient(bundle=_bundle()))
    with pytest.raises(OIDCFlowError, match="Missing 'code' or 'state'"):
        await svc.handle_oidc_callback(code=None, state="x", state_cookie_raw="y")


@pytest.mark.asyncio
async def test_callback_state_mismatch():
    svc = _service(client=FakeOIDCClient(bundle=_bundle()))
    _, cookie = await _login_and_get_state(svc)
    with pytest.raises(OIDCFlowError, match="state mismatch"):
        await svc.handle_oidc_callback(code="abc", state="not-the-state", state_cookie_raw=cookie)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("claims", "marker"),
    [
        ({}, None),
        ({"sub": None}, None),
        ({"sub": ""}, None),
        ({"sub": "   "}, None),
        ({"sub": 987654321}, "987654321"),
        ({"sub": 0}, None),
        ({"sub": ["malformed-subject-in-list"]}, "malformed-subject-in-list"),
        ({"sub": []}, None),
        ({"sub": {"nested": "malformed-subject-in-dict"}}, "malformed-subject-in-dict"),
        ({"sub": {}}, None),
    ],
)
async def test_callback_rejects_malformed_sub_claim(claims, marker):
    svc = _service(client=FakeOIDCClient(bundle=_bundle(claims=claims)))

    log_messages = []
    handler_id = logger.add(
        lambda message: log_messages.append(str(message)),
        format="{message} {extra}\n{exception}",
        level="DEBUG",
    )

    try:
        state, cookie = await _login_and_get_state(svc)
        with pytest.raises(OIDCFlowError) as ei:
            await svc.handle_oidc_callback(
                code="abc",
                state=state,
                state_cookie_raw=cookie,
            )
    finally:
        logger.remove(handler_id)

    assert ei.value.status_code == 400
    assert "must be a non-empty string" in ei.value.message

    captured_logs = "".join(log_messages)
    assert "Invalid OIDC ID token: 'sub' claim must be a non-empty string" in captured_logs
    assert "AttributeError" not in captured_logs
    if marker is not None:
        assert marker not in captured_logs


@pytest.mark.asyncio
async def test_callback_unregistered_user_rejected():
    sub = "kc-unregistered"
    svc = _service(
        user_repo=FakeUserRepo({}),
        client=FakeOIDCClient(bundle=_bundle(claims={"sub": sub})),
    )

    log_messages = []
    handler_id = logger.add(
        lambda message: log_messages.append(str(message)),
        level="WARNING",
    )

    try:
        state, cookie = await _login_and_get_state(svc)
        with pytest.raises(OIDCFlowError) as ei:
            await svc.handle_oidc_callback(
                code="abc",
                state=state,
                state_cookie_raw=cookie,
            )
    finally:
        logger.remove(handler_id)

    assert ei.value.status_code == 403
    assert ei.value.message == "User not registered"

    captured_logs = "".join(log_messages)
    assert sub not in captured_logs
    assert f"sub_hash={hash_oidc_sub(sub)}" in captured_logs


@pytest.mark.asyncio
async def test_callback_auto_provisions_when_enabled():
    sub = "kc-bob"
    urepo = FakeUserRepo({})
    svc = _service(
        user_repo=urepo,
        client=FakeOIDCClient(bundle=_bundle(claims={"sub": sub, "name": "Bob", "email": "bob@x.io"})),
        cfg=_cfg(auto_provision_login=True),
    )

    log_messages = []
    handler_id = logger.add(
        lambda message: log_messages.append(str(message)),
        level="INFO",
    )

    try:
        state, cookie = await _login_and_get_state(svc)
        result = await svc.handle_oidc_callback(
            code="abc",
            state=state,
            state_cookie_raw=cookie,
        )
    finally:
        logger.remove(handler_id)

    assert len(urepo.created) == 1
    created = urepo.created[0]
    assert created.external_user_id == sub
    assert created.display_name == "Bob"
    assert created.is_admin is False
    assert result.next_url == "/home"

    captured_logs = "".join(log_messages)
    assert sub not in captured_logs
    assert f"sub_hash={hash_oidc_sub(sub)}" in captured_logs


@pytest.mark.asyncio
async def test_callback_auto_provision_email_collision_returns_conflict():
    existing = User(id=7, display_name="Existing", external_user_id="kc-old", email="alice@example.com")
    urepo = FakeUserRepo({"kc-old": existing})
    svc = _service(
        user_repo=urepo,
        client=FakeOIDCClient(bundle=_bundle(claims={"sub": "kc-new", "email": "alice@example.com"})),
        cfg=_cfg(auto_provision_login=True),
    )

    log_messages = []
    handler_id = logger.add(
        lambda message: log_messages.append(str(message)),
        level="ERROR",
    )

    try:
        state, cookie = await _login_and_get_state(svc)
        with pytest.raises(OIDCFlowError) as ei:
            await svc.handle_oidc_callback(
                code="abc",
                state=state,
                state_cookie_raw=cookie,
            )
    finally:
        logger.remove(handler_id)

    assert ei.value.status_code == 409
    assert "already exists" in ei.value.message
    assert not urepo.created

    captured_logs = "".join(log_messages)
    assert "kc-new" not in captured_logs
    assert f"sub_hash={hash_oidc_sub('kc-new')}" in captured_logs


@pytest.mark.asyncio
async def test_callback_refuses_an_account_managed_by_config():
    """An IdP ``sub`` equal to a seed user's external_user_id must not log in as it (#1153).

    Refused before any write: no profile sync, no claim mapping, no group sync,
    no session.
    """
    managed = User(id=42, display_name="cozy-stack", external_user_id="svc-cozy", is_admin=True, managed_by_config=True)
    urepo = FakeUserRepo({"svc-cozy": managed})
    srepo = FakeSessionRepo()
    mrepo = FakeMembershipRepo(seed=[(42, "twake", "editor")])
    claims = {"sub": "svc-cozy", "name": "Mallory", "email": "m@evil.io", "groups": ["/openrag/other/owner"]}
    svc = _service(
        user_repo=urepo,
        session_repo=srepo,
        membership_repo=mrepo,
        client=FakeOIDCClient(bundle=_bundle(claims=claims)),
        cfg=_group_cfg(auto_provision_login=True, claim_mapping="display_name:name,email:email", group_sync_prune=True),
    )

    state, cookie = await _login_and_get_state(svc)
    with pytest.raises(OIDCFlowError) as ei:
        await svc.handle_oidc_callback(code="abc", state=state, state_cookie_raw=cookie)

    assert ei.value.status_code == 403
    assert urepo.updated == [] and urepo.created == []
    assert (managed.display_name, managed.email, managed.is_admin) == ("cozy-stack", None, True)
    assert mrepo.assigned == [] and mrepo.updated == [] and mrepo.removed == []
    assert srepo.created == []


class FailingUserRepo(FakeUserRepo):
    def __init__(self, *, failure_message: str):
        super().__init__({})
        self.failure_message = failure_message

    async def create_user(self, user: User) -> User:
        error = RuntimeError(self.failure_message)
        error.sqlstate = "23505"
        raise error


@pytest.mark.asyncio
async def test_callback_auto_provision_failure_does_not_log_raw_sub():
    sub = "kc-provision-failure"
    id_token = "id-token-sensitive-value"
    access_token = "access-token-sensitive-value"
    refresh_token = "refresh-token-sensitive-value"
    claim_secret = "private-claim-sensitive-value"
    svc = _service(
        user_repo=FailingUserRepo(
            failure_message=f"database error {sub} {id_token} {access_token} {refresh_token} {claim_secret}"
        ),
        client=FakeOIDCClient(
            bundle=_bundle(
                id_token=id_token,
                access_token=access_token,
                refresh_token=refresh_token,
                claims={
                    "sub": sub,
                    "name": "Bob",
                    "email": "bob@example.com",
                    "private_claim": claim_secret,
                },
            )
        ),
        cfg=_cfg(auto_provision_login=True),
    )

    log_messages = []
    handler_id = logger.add(
        lambda message: log_messages.append(str(message)),
        format="{message} {extra}\n{exception}",
        level="ERROR",
    )

    try:
        state, cookie = await _login_and_get_state(svc)
        with pytest.raises(OIDCFlowError) as ei:
            await svc.handle_oidc_callback(
                code="abc",
                state=state,
                state_cookie_raw=cookie,
            )
    finally:
        logger.remove(handler_id)

    assert ei.value.status_code == 500

    captured_logs = "".join(log_messages)
    assert sub not in captured_logs
    assert id_token not in captured_logs
    assert access_token not in captured_logs
    assert refresh_token not in captured_logs
    assert claim_secret not in captured_logs
    assert hash_oidc_sub(sub) in captured_logs
    assert "RuntimeError" in captured_logs
    assert "database error" not in captured_logs
    assert "23505" in captured_logs
    assert "exception_stack" in captured_logs
    assert "auth_service.py" in captured_logs
    assert "_resolve_user" in captured_logs


@pytest.mark.asyncio
async def test_callback_code_exchange_failure_is_masked():
    svc = _service(client=FakeOIDCClient(bundle=RuntimeError("idp 500")))
    state, cookie = await _login_and_get_state(svc)
    with pytest.raises(OIDCFlowError, match="OIDC code exchange failed"):
        await svc.handle_oidc_callback(code="abc", state=state, state_cookie_raw=cookie)


@pytest.mark.asyncio
async def test_claim_mapping_from_userinfo_updates_user():
    user = User(id=9, display_name="Old", external_user_id="kc-c", email="old@x.io")
    urepo = FakeUserRepo({"kc-c": user})
    client = FakeOIDCClient(
        bundle=_bundle(claims={"sub": "kc-c", "sid": "s"}),
        # OIDC Core 1.0 §5.3.2: userinfo must echo the same sub as the
        # id_token before claim mapping is allowed.
        userinfo={"sub": "kc-c", "mail": "new@x.io"},
    )
    svc = _service(
        user_repo=urepo,
        client=client,
        cfg=_cfg(claim_source="userinfo", claim_mapping="email:mail"),
    )
    state, cookie = await _login_and_get_state(svc)
    await svc.handle_oidc_callback(code="abc", state=state, state_cookie_raw=cookie)

    assert urepo.updated and urepo.updated[0][1] == {"email": "new@x.io"}


@pytest.mark.asyncio
async def test_claim_mapping_rejects_userinfo_sub_mismatch():
    user = User(id=9, display_name="Old", external_user_id="kc-c", email="old@x.io")
    urepo = FakeUserRepo({"kc-c": user})
    client = FakeOIDCClient(
        bundle=_bundle(claims={"sub": "kc-c", "sid": "s"}),
        # userinfo sub differs from id_token sub — token-substitution scenario.
        userinfo={"sub": "kc-attacker", "mail": "evil@x.io"},
    )
    svc = _service(
        user_repo=urepo,
        client=client,
        cfg=_cfg(claim_source="userinfo", claim_mapping="email:mail"),
    )
    state, cookie = await _login_and_get_state(svc)
    with pytest.raises(OIDCFlowError, match="Userinfo sub does not match"):
        await svc.handle_oidc_callback(code="abc", state=state, state_cookie_raw=cookie)
    assert not urepo.updated


# --------------------------------------------------------------------------- #
# backchannel logout / logout
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_backchannel_logout_revokes_by_sid():
    srepo = FakeSessionRepo()
    claims = LogoutTokenClaims(iss="i", aud="openrag", sub="s", sid="sess-9", iat=0, jti="jti-revoke-sid", exp=1)
    svc = _service(session_repo=srepo, client=FakeOIDCClient(logout_claims=claims))
    count = await svc.handle_backchannel_logout("tok")
    assert count == 3
    assert srepo.revoked_sids == ["sess-9"]


@pytest.mark.asyncio
async def test_backchannel_logout_invalid_token_carries_description():
    svc = _service(client=FakeOIDCClient(logout_claims=ValueError("bad aud")))
    with pytest.raises(OIDCFlowError) as ei:
        await svc.handle_backchannel_logout("tok")
    assert ei.value.error_description == "bad aud"


@pytest.mark.asyncio
async def test_backchannel_logout_sidless_is_noop_200():
    srepo = FakeSessionRepo()
    claims = LogoutTokenClaims(iss="i", aud="openrag", sub="s", sid=None, iat=0, jti="jti-sidless-noop", exp=1)
    svc = _service(session_repo=srepo, client=FakeOIDCClient(logout_claims=claims))
    assert await svc.handle_backchannel_logout("tok") == 0
    assert srepo.revoked_sids == []


@pytest.mark.asyncio
async def test_backchannel_logout_sidless_logs_sub_hash_and_hides_raw_sub():
    sub = "private-sidless-sub-123"
    srepo = FakeSessionRepo()
    claims = LogoutTokenClaims(iss="i", aud="openrag", sub=sub, sid=None, iat=0, jti="jti-sidless-logs", exp=1)
    svc = _service(session_repo=srepo, client=FakeOIDCClient(logout_claims=claims))

    log_messages = []
    handler_id = logger.add(
        lambda message: log_messages.append(str(message)),
        format="{message} {extra}\n{exception}",
        level="WARNING",
    )

    try:
        count = await svc.handle_backchannel_logout("tok")
    finally:
        logger.remove(handler_id)

    assert count == 0
    assert srepo.revoked_sids == []

    captured_logs = "".join(log_messages)
    assert sub not in captured_logs
    assert f"sub_hash={hash_oidc_sub(sub)}" in captured_logs
    assert "Received sid-less back-channel logout token" in captured_logs


@pytest.mark.asyncio
async def test_backchannel_logout_sid_only_token_revokes_by_sid():
    srepo = FakeSessionRepo()
    claims = LogoutTokenClaims(
        iss="i",
        aud="openrag",
        sub=None,
        sid="sess-sid-only",
        iat=0,
        jti="jti-sid-only",
        exp=1,
    )
    svc = _service(session_repo=srepo, client=FakeOIDCClient(logout_claims=claims))

    assert await svc.handle_backchannel_logout("tok") == 3
    assert srepo.revoked_sids == ["sess-sid-only"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sub", "sid", "jti"),
    [
        (None, None, "jti-missing-identifiers"),
        ({"malformed": "subject"}, None, "jti-malformed-sub"),
        ("valid-sub", ["malformed", "sid"], "jti-malformed-sid"),
        ("valid-sub", "valid-sid", ["malformed", "jti"]),
    ],
)
async def test_backchannel_logout_rejects_malformed_claims(sub, sid, jti):
    claims = LogoutTokenClaims(iss="i", aud="openrag", sub=sub, sid=sid, iat=0, jti=jti, exp=1)
    svc = _service(client=FakeOIDCClient(logout_claims=claims))

    with pytest.raises(OIDCFlowError) as ei:
        await svc.handle_backchannel_logout("tok")

    assert ei.value.status_code == 400
    assert ei.value.error_description == ei.value.message


@pytest.mark.asyncio
async def test_backchannel_logout_rejects_replayed_jti():
    import time as _time

    from services.orchestrators import auth_service as _as

    _as._seen_logout_jti.clear()
    srepo = FakeSessionRepo()
    claims = LogoutTokenClaims(
        iss="i",
        aud="openrag",
        sub="s",
        sid="sess-9",
        iat=0,
        jti="jti-replay-1",
        exp=int(_time.time()) + 120,
    )
    svc = _service(session_repo=srepo, client=FakeOIDCClient(logout_claims=claims))
    # First processing succeeds and revokes the session(s).
    assert await svc.handle_backchannel_logout("tok") == 3
    # Re-processing the same jti is rejected as a replay.
    with pytest.raises(OIDCFlowError) as ei:
        await svc.handle_backchannel_logout("tok")
    assert ei.value.error_description == "logout_token replayed"


@pytest.mark.asyncio
async def test_backchannel_logout_rejects_replayed_jti_without_exp(monkeypatch):
    from services.orchestrators import auth_service as _as

    now = 1_000_000
    _as._seen_logout_jti.clear()
    monkeypatch.setattr(_as.time, "time", lambda: now)

    srepo = FakeSessionRepo()
    claims = LogoutTokenClaims(
        iss="i",
        aud="openrag",
        sub="s",
        sid="sess-9",
        iat=now,
        jti="jti-without-exp",
        exp=None,
    )
    svc = _service(session_repo=srepo, client=FakeOIDCClient(logout_claims=claims))

    assert await svc.handle_backchannel_logout("tok") == 3
    with pytest.raises(OIDCFlowError) as ei:
        await svc.handle_backchannel_logout("tok")
    assert ei.value.error_description == "logout_token replayed"


def test_logout_replay_cache_keeps_jti_for_clock_skew(monkeypatch):
    """Replay protection must last through the same leeway accepted by token verification."""
    from services.orchestrators import auth_service as _as

    now = 1_000_000
    _as._seen_logout_jti.clear()
    monkeypatch.setattr(_as.time, "time", lambda: now)

    assert _as._logout_jti_is_replay("skew-jti", now - 1) is False
    assert _as._logout_jti_is_replay("skew-jti", now - 1) is True

    monkeypatch.setattr(_as.time, "time", lambda: now + _CLOCK_SKEW_LEEWAY + 1)
    assert _as._logout_jti_is_replay("skew-jti", now - 1) is False
    _as._seen_logout_jti.clear()


@pytest.mark.asyncio
async def test_revoke_oidc_sessions_by_user_delegates_to_repo():
    srepo = FakeSessionRepo()
    svc = _service(session_repo=srepo)

    assert await svc.revoke_oidc_sessions_by_user(42) == 2
    assert srepo.revoked_users == [42]


@pytest.mark.asyncio
async def test_logout_revokes_and_builds_end_session_url():
    # Seed a real session via the callback path so the stored id_token is
    # encrypted with the configured key.
    user = User(id=5, external_user_id="kc-d")
    urepo = FakeUserRepo({"kc-d": user})
    srepo = FakeSessionRepo()
    client = FakeOIDCClient(
        bundle=_bundle(claims={"sub": "kc-d", "sid": "z"}),
        meta={"end_session_endpoint": "https://idp.example/logout"},
    )
    svc = _service(user_repo=urepo, session_repo=srepo, client=client)
    state, cookie = await _login_and_get_state(svc)
    cb = await svc.handle_oidc_callback(code="abc", state=state, state_cookie_raw=cookie)

    target = await svc.logout(cb.session_cookie_value)
    assert target.startswith("https://idp.example/logout?")
    assert "client_id=openrag" in target
    assert "id_token_hint=idtok" in target
    assert srepo.revoked_ids == [srepo.created[0].id]


@pytest.mark.asyncio
async def test_chat_logout_ends_the_session_and_the_idp_logout_still_gets_its_hint():
    user = User(id=5, external_user_id="kc-d")
    srepo = FakeSessionRepo()
    client = FakeOIDCClient(
        bundle=_bundle(claims={"sub": "kc-d", "sid": "z"}),
        meta={"end_session_endpoint": "https://idp.example/logout"},
    )
    svc = _service(user_repo=FakeUserRepo({"kc-d": user}), session_repo=srepo, client=client)
    state, cookie = await _login_and_get_state(svc)
    cb = await svc.handle_oidc_callback(code="abc", state=state, state_cookie_raw=cookie)

    assert await svc.end_oidc_session(cb.session_cookie_value) is True
    assert await svc.get_oidc_session_by_token_for_request(cb.session_cookie_value) is None

    target = await svc.logout(cb.session_cookie_value)
    assert "id_token_hint=idtok" in target
    # The window outlasts the Chat logout cookie, which starts after the revoke.
    assert srepo.revoked_lookup_windows == [timedelta(seconds=2 * CHAINLIT_IDP_LOGOUT_MAX_AGE_SECONDS)]


@pytest.mark.asyncio
async def test_logout_goes_on_without_the_hint_when_the_session_cannot_be_read():
    class Unreachable(FakeSessionRepo):
        async def get_by_token_hash(self, token_hash):
            raise RuntimeError("db down")

    client = FakeOIDCClient(meta={"end_session_endpoint": "https://idp.example/logout"})
    svc = _service(session_repo=Unreachable(), client=client)

    target = await svc.logout("some-cookie")

    assert target.startswith("https://idp.example/logout?")
    assert "id_token_hint" not in target


@pytest.mark.asyncio
async def test_end_oidc_session_without_a_live_session_revokes_nothing():
    srepo = FakeSessionRepo()
    svc = _service(session_repo=srepo)

    assert await svc.end_oidc_session("unknown-cookie") is False
    assert srepo.revoked_ids == []


@pytest.mark.asyncio
async def test_a_chat_logout_is_pending_for_the_session_it_ended_and_no_other():
    user = User(id=5, external_user_id="kc-d")
    srepo = FakeSessionRepo()
    client = FakeOIDCClient(bundle=_bundle(claims={"sub": "kc-d", "sid": "z"}))
    svc = _service(user_repo=FakeUserRepo({"kc-d": user}), session_repo=srepo, client=client)
    state, cookie = await _login_and_get_state(svc)
    cb = await svc.handle_oidc_callback(code="abc", state=state, state_cookie_raw=cookie)

    # Live: Chat logout could not revoke it, /auth/logout retries.
    assert await svc.is_chat_logout_pending(cb.session_cookie_value) is True
    await svc.end_oidc_session(cb.session_cookie_value)
    assert await svc.is_chat_logout_pending(cb.session_cookie_value) is True
    assert srepo.revoked_lookup_windows == [timedelta(seconds=2 * CHAINLIT_IDP_LOGOUT_MAX_AGE_SECONDS)]
    # A value Chat logout never set, e.g. planted by a sibling subdomain.
    assert await svc.is_chat_logout_pending("planted-value") is False


@pytest.mark.asyncio
async def test_logout_no_end_session_returns_none():
    svc = _service(client=FakeOIDCClient(meta={}))
    assert await svc.logout(None) is None


# --------------------------------------------------------------------------- #
# pure auth-policy helpers
# --------------------------------------------------------------------------- #


def test_require_admin():
    assert AuthService.require_admin({"is_admin": True}) == {"is_admin": True}
    with pytest.raises(OIDCFlowError.__bases__[0]):  # OpenRAGError subclass (AuthError)
        AuthService.require_admin({"is_admin": False})


def test_check_partition_access_role_hierarchy():
    parts = [{"partition": "p1", "role": "viewer"}]
    assert AuthService.check_partition_access(
        user={"is_admin": False}, partition="p1", user_partitions=parts, required_role="viewer"
    )
    with pytest.raises(Exception):
        AuthService.check_partition_access(
            user={"is_admin": False}, partition="p1", user_partitions=parts, required_role="owner"
        )


def test_check_partition_access_super_admin_bypass():
    assert AuthService.check_partition_access(
        user={"is_admin": True},
        partition="anything",
        user_partitions=[],
        required_role="owner",
        super_admin_mode=True,
    )


def test_authorize_task_access_owner_admin_and_deny():
    # Owner is allowed.
    assert AuthService.authorize(user={"id": 7, "is_admin": False}, action="task:access", resource={"user_id": 7})
    # Admin may access any task.
    assert AuthService.authorize(user={"id": 1, "is_admin": True}, action="task:access", resource={"user_id": 2})
    # Non-owner non-admin is denied (deny-by-default).
    assert not AuthService.authorize(user={"id": 1, "is_admin": False}, action="task:access", resource={"user_id": 2})
    # Missing resource denies rather than crashes.
    assert not AuthService.authorize(user={"id": 1, "is_admin": False}, action="task:access")


def test_authorize_task_access_denies_missing_identities():
    # Deny-by-default: two missing ids must NOT match (no None == None bypass).
    assert not AuthService.authorize(user=None, action="task:access", resource={"user_id": None})
    assert not AuthService.authorize(user={"id": None}, action="task:access", resource={"user_id": None})
    # A real user vs a malformed task with no owner is denied.
    assert not AuthService.authorize(user={"id": 5}, action="task:access", resource={"user_id": None})


def test_authorize_unknown_action_raises():
    # An unknown action is a programming error — denied loudly, never silently allowed.
    with pytest.raises(ValueError, match="Unknown authorization action"):
        AuthService.authorize(user={"id": 1, "is_admin": True}, action="bogus:action")


@pytest.mark.parametrize(
    ("user", "default_quota", "unlimited"),
    [
        ({"is_admin": True, "file_quota": 0}, 1, True),
        ({"file_quota": None}, -1, True),
        ({"file_quota": -1}, 10, True),
        ({"file_quota": 5}, 10, False),
        ({"file_quota": None}, 0, False),
        # A per-user limit holds even when the global default is unlimited.
        ({"file_quota": 10}, -1, False),
    ],
    ids=["admin", "unlimited-default", "unlimited-user", "capped-user", "zero-default", "limit-over-negative-default"],
)
def test_has_unlimited_file_quota(user, default_quota, unlimited):
    assert AuthService.has_unlimited_file_quota(user, default_quota=default_quota) is unlimited


class _SlotRepo:
    def __init__(self, grant: FileSlotGrant = FileSlotGrant.RESERVED, release_error: Exception | None = None):
        self.grant = grant
        self.release_error = release_error
        self.reserved: list[tuple[int, str, int]] = []
        self.released: list[str] = []

    async def try_reserve_file_slot(self, user_id, reservation_id, *, default_quota):
        self.reserved.append((user_id, reservation_id, default_quota))
        return self.grant

    async def release_file_slot(self, reservation_id):
        if self.release_error is not None:
            raise self.release_error
        self.released.append(reservation_id)
        return True


@pytest.mark.parametrize("grant", [FileSlotGrant.RESERVED, FileSlotGrant.UNLIMITED])
@pytest.mark.asyncio
async def test_reserve_file_slot_returns_the_grant(grant):
    repo = _SlotRepo(grant)

    assert await _service(user_repo=repo).reserve_file_slot(7, "r-1", default_quota=3) is grant
    assert repo.reserved == [(7, "r-1", 3)]


@pytest.mark.asyncio
async def test_reserve_file_slot_refuses_a_full_quota_with_403():
    with pytest.raises(OpenRAGError) as ei:
        await _service(user_repo=_SlotRepo(FileSlotGrant.DENIED)).reserve_file_slot(7, "r-1", default_quota=3)

    assert ei.value.code == "FILE_QUOTA_EXCEEDED"
    assert ei.value.status_code == 403


@pytest.mark.asyncio
async def test_release_file_slot_never_raises():
    """It runs on cleanup paths; raising there would replace the caller's real error."""
    repo = _SlotRepo(release_error=RuntimeError("postgres down"))

    await _service(user_repo=repo).release_file_slot("r-1")


# --------------------------------------------------------------------------- #
# _sync_oidc_memberships (Phase 15)
# --------------------------------------------------------------------------- #


def _group_cfg(**over) -> OIDCConfig:
    return _cfg(
        claim_groups="groups",
        group_prefix="/openrag/",
        group_pattern=r"(.+)/(owner|editor|viewer)$",
        **over,
    )


@pytest.mark.asyncio
async def test_membership_sync_is_noop_when_disabled():
    repo = FakeMembershipRepo()
    svc = _service(cfg=_cfg(), membership_repo=repo)  # claim_groups unset
    await svc._sync_oidc_memberships(User(id=1), {"groups": ["/openrag/alpha/owner"]})
    assert repo.assigned == [] and repo.updated == [] and repo.removed == []


@pytest.mark.asyncio
async def test_membership_sync_adds_missing():
    repo = FakeMembershipRepo(seed=[(1, "alpha", "viewer")])
    svc = _service(cfg=_group_cfg(), membership_repo=repo)
    await svc._sync_oidc_memberships(User(id=1), {"groups": ["/openrag/alpha/viewer", "/openrag/beta/editor"]})
    # alpha unchanged (already viewer); beta added.
    assert repo.assigned == [(1, "beta", "editor")]
    assert repo.updated == []
    assert repo.removed == []


@pytest.mark.asyncio
async def test_membership_sync_updates_changed_role():
    repo = FakeMembershipRepo(seed=[(1, "alpha", "viewer")])
    svc = _service(cfg=_group_cfg(), membership_repo=repo)
    await svc._sync_oidc_memberships(User(id=1), {"groups": ["/openrag/alpha/owner"]})
    assert repo.updated == [(1, "alpha", "owner")]
    assert repo.assigned == []


@pytest.mark.asyncio
async def test_membership_sync_prune_off_keeps_stale():
    repo = FakeMembershipRepo(seed=[(1, "stale", "editor")])
    svc = _service(cfg=_group_cfg(group_sync_prune=False), membership_repo=repo)
    await svc._sync_oidc_memberships(User(id=1), {"groups": ["/openrag/alpha/viewer"]})
    assert repo.assigned == [(1, "alpha", "viewer")]
    assert repo.removed == []  # 'stale' kept


@pytest.mark.asyncio
async def test_membership_sync_prune_on_removes_stale():
    repo = FakeMembershipRepo(seed=[(1, "stale", "editor"), (1, "alpha", "viewer")])
    svc = _service(cfg=_group_cfg(group_sync_prune=True), membership_repo=repo)
    await svc._sync_oidc_memberships(User(id=1), {"groups": ["/openrag/alpha/viewer"]})
    assert repo.removed == [(1, "stale")]  # only the one absent from the token


@pytest.mark.asyncio
async def test_membership_sync_prune_skips_when_groups_claim_absent():
    """Mass-revocation guard: a missing groups claim (mapper disabled / wrong
    claim name) must NOT prune — that's 'no signal', not 'revoke everything'."""
    repo = FakeMembershipRepo(seed=[(1, "alpha", "editor"), (1, "beta", "viewer")])
    svc = _service(cfg=_group_cfg(group_sync_prune=True), membership_repo=repo)
    await svc._sync_oidc_memberships(User(id=1), {"sub": "kc-1"})  # no 'groups' key
    assert repo.removed == []  # nothing wiped


@pytest.mark.asyncio
async def test_membership_sync_prune_skips_when_groups_claim_is_null():
    """An explicit ``groups: null`` is also treated as no assertion."""
    repo = FakeMembershipRepo(seed=[(1, "alpha", "editor")])
    svc = _service(cfg=_group_cfg(group_sync_prune=True), membership_repo=repo)
    await svc._sync_oidc_memberships(User(id=1), {"groups": None})
    assert repo.removed == []


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_claim", [42, {"a": 1}, 3.14, True])
async def test_membership_sync_prune_skips_when_groups_claim_is_malformed_type(bad_claim):
    """A present-but-malformed claim (number/dict) maps to zero groups via
    ``_coerce_groups`` — the same misconfiguration the guard defends against,
    so it must NOT prune. Only ``str``/``list`` count as an asserted signal."""
    repo = FakeMembershipRepo(seed=[(1, "alpha", "editor"), (1, "beta", "viewer")])
    svc = _service(cfg=_group_cfg(group_sync_prune=True), membership_repo=repo)
    await svc._sync_oidc_memberships(User(id=1), {"groups": bad_claim})
    assert repo.removed == []  # nothing wiped on a garbage claim


@pytest.mark.asyncio
async def test_membership_sync_prune_runs_on_explicit_empty_group_list():
    """``groups: []`` is a real signal (user genuinely in no groups) → prune."""
    repo = FakeMembershipRepo(seed=[(1, "alpha", "editor"), (1, "beta", "viewer")])
    svc = _service(cfg=_group_cfg(group_sync_prune=True), membership_repo=repo)
    await svc._sync_oidc_memberships(User(id=1), {"groups": []})
    assert sorted(repo.removed) == [(1, "alpha"), (1, "beta")]


@pytest.mark.asyncio
async def test_membership_sync_unknown_partition_is_isolated():
    """A group naming a non-existent partition (FK violation) is logged and
    skipped; other valid memberships in the same token still apply."""
    repo = FakeMembershipRepo(fk_missing=["ghost"])
    svc = _service(cfg=_group_cfg(), membership_repo=repo)
    await svc._sync_oidc_memberships(User(id=1), {"groups": ["/openrag/ghost/owner", "/openrag/alpha/editor"]})
    # ghost failed, alpha succeeded — the login is never blocked.
    assert (1, "alpha", "editor") in repo.assigned
    assert (1, "ghost") not in [(u, p) for (u, p, _) in repo.assigned]


class _FailingWritesRepo(FakeMembershipRepo):
    """Membership store whose role updates and removals fail."""

    async def update_partition_role(self, user_id, partition, role):
        raise RuntimeError("db down")

    async def remove_partition(self, user_id, partition):
        raise RuntimeError("db down")


@pytest.mark.asyncio
async def test_membership_sync_fails_the_login_when_memberships_cannot_be_read():
    class Boom(FakeMembershipRepo):
        async def list_user_partitions(self, user_id):
            raise RuntimeError("db down")

    svc = _service(cfg=_group_cfg(), membership_repo=Boom())
    with pytest.raises(OIDCFlowError) as ei:
        await svc._sync_oidc_memberships(User(id=1), {"groups": ["/openrag/alpha/owner"]})
    assert ei.value.status_code == 503
    assert "db down" not in ei.value.message


@pytest.mark.asyncio
async def test_membership_sync_fails_the_login_when_a_role_cannot_be_lowered():
    repo = _FailingWritesRepo(seed=[(1, "alpha", "owner")])
    svc = _service(cfg=_group_cfg(), membership_repo=repo)
    with pytest.raises(OIDCFlowError) as ei:
        await svc._sync_oidc_memberships(User(id=1), {"groups": ["/openrag/alpha/viewer"]})
    assert ei.value.status_code == 503


@pytest.mark.asyncio
async def test_membership_sync_fails_the_login_when_a_stale_membership_cannot_be_removed():
    repo = _FailingWritesRepo(seed=[(1, "stale", "editor")])
    svc = _service(cfg=_group_cfg(group_sync_prune=True), membership_repo=repo)
    with pytest.raises(OIDCFlowError) as ei:
        await svc._sync_oidc_memberships(User(id=1), {"groups": []})
    assert ei.value.status_code == 503


@pytest.mark.asyncio
async def test_membership_sync_keeps_what_it_granted_when_a_later_removal_fails():
    repo = _FailingWritesRepo(seed=[(1, "stale", "editor")])
    svc = _service(cfg=_group_cfg(group_sync_prune=True), membership_repo=repo)
    with pytest.raises(OIDCFlowError):
        await svc._sync_oidc_memberships(User(id=1), {"groups": ["/openrag/beta/editor"]})
    # Each write moves toward what the IdP asserts: the grant stays, the stale
    # membership the sync could not remove is the only access left over.
    assert repo.assigned == [(1, "beta", "editor")]


@pytest.mark.asyncio
async def test_membership_sync_skips_a_role_that_cannot_be_raised():
    repo = _FailingWritesRepo(seed=[(1, "alpha", "viewer")])
    svc = _service(cfg=_group_cfg(), membership_repo=repo)
    # The user keeps less access than the token grants: the login goes on.
    await svc._sync_oidc_memberships(User(id=1), {"groups": ["/openrag/alpha/owner", "/openrag/beta/editor"]})
    assert repo.assigned == [(1, "beta", "editor")]


@pytest.fixture
def warnings_logged():
    from loguru import logger

    messages: list[str] = []
    sink_id = logger.add(messages.append, level="WARNING", format="{message} {extra}")
    yield messages
    logger.remove(sink_id)


def _ownerless_warnings(messages):
    return [m for m in messages if "no owner left" in m]


@pytest.mark.asyncio
async def test_membership_sync_follows_the_idp_when_it_demotes_the_last_owner(warnings_logged):
    repo = FakeMembershipRepo(seed=[(1, "alpha", "owner"), (2, "alpha", "viewer")])
    svc = _service(cfg=_group_cfg(), membership_repo=repo)
    await svc._sync_oidc_memberships(User(id=1), {"groups": ["/openrag/alpha/editor"]})
    assert repo.updated == [(1, "alpha", "editor")]
    [warning] = _ownerless_warnings(warnings_logged)
    assert "alpha" in warning


@pytest.mark.asyncio
async def test_membership_sync_follows_the_idp_when_it_prunes_the_last_owner(warnings_logged):
    repo = FakeMembershipRepo(seed=[(1, "alpha", "owner")])
    svc = _service(cfg=_group_cfg(group_sync_prune=True), membership_repo=repo)
    await svc._sync_oidc_memberships(User(id=1), {"groups": []})
    assert repo.removed == [(1, "alpha")]
    [warning] = _ownerless_warnings(warnings_logged)
    assert "alpha" in warning


@pytest.mark.asyncio
async def test_membership_sync_says_nothing_when_another_owner_remains(warnings_logged):
    repo = FakeMembershipRepo(seed=[(1, "alpha", "owner"), (2, "alpha", "owner")])
    svc = _service(cfg=_group_cfg(), membership_repo=repo)
    await svc._sync_oidc_memberships(User(id=1), {"groups": ["/openrag/alpha/viewer"]})
    assert repo.updated == [(1, "alpha", "viewer")]
    assert _ownerless_warnings(warnings_logged) == []


@pytest.mark.asyncio
async def test_membership_sync_login_goes_on_when_the_owner_check_fails(warnings_logged):
    class OwnersUnreadable(FakeMembershipRepo):
        async def list_partition_users(self, partition):
            raise RuntimeError("db down")

    repo = OwnersUnreadable(seed=[(1, "alpha", "owner")])
    svc = _service(cfg=_group_cfg(), membership_repo=repo)
    await svc._sync_oidc_memberships(User(id=1), {"groups": ["/openrag/alpha/viewer"]})
    assert repo.updated == [(1, "alpha", "viewer")]
    assert any("could not check the partition's owners" in m for m in warnings_logged)


@pytest.mark.asyncio
async def test_callback_creates_no_session_when_group_sync_cannot_take_access_away():
    user = User(id=7, external_user_id="kc-alice")
    srepo = FakeSessionRepo()
    client = FakeOIDCClient(bundle=_bundle(claims={"sub": "kc-alice", "groups": ["/openrag/alpha/viewer"]}))
    svc = _service(
        user_repo=FakeUserRepo({"kc-alice": user}),
        session_repo=srepo,
        client=client,
        cfg=_group_cfg(),
        membership_repo=_FailingWritesRepo(seed=[(7, "alpha", "owner")]),
    )

    state, cookie = await _login_and_get_state(svc)
    with pytest.raises(OIDCFlowError):
        await svc.handle_oidc_callback(code="abc", state=state, state_cookie_raw=cookie)

    assert srepo.created == []


class _RacingUserRepo(FakeUserRepo):
    """First lookup misses, the insert loses a race, the re-read finds ``winner``."""

    def __init__(self, winner: User):
        super().__init__({})
        self._winner = winner
        self._lookups = 0

    async def get_user_by_external_id(self, external_id: str) -> User | None:
        self._lookups += 1
        return None if self._lookups == 1 else self._winner

    async def create_user(self, user: User) -> User:
        raise ValueError("duplicate key value violates unique constraint")


@pytest.mark.asyncio
async def test_callback_refuses_a_managed_account_found_on_the_provisioning_retry():
    """The unique-conflict retry re-reads by ``sub``: a managed row found there is refused too (#1153)."""
    managed = User(id=42, display_name="cozy-stack", external_user_id="svc-cozy", managed_by_config=True)
    urepo = _RacingUserRepo(managed)
    srepo = FakeSessionRepo()
    svc = _service(
        user_repo=urepo,
        session_repo=srepo,
        client=FakeOIDCClient(bundle=_bundle(claims={"sub": "svc-cozy", "name": "Mallory"})),
        cfg=_cfg(auto_provision_login=True),
    )

    state, cookie = await _login_and_get_state(svc)
    with pytest.raises(OIDCFlowError) as ei:
        await svc.handle_oidc_callback(code="abc", state=state, state_cookie_raw=cookie)

    assert ei.value.status_code == 403
    assert urepo.updated == []
    assert srepo.created == []


@pytest.mark.asyncio
async def test_callback_returns_an_unmanaged_account_found_on_the_provisioning_retry():
    winner = User(id=43, display_name="Bob", external_user_id="kc-bob")
    svc = _service(
        user_repo=_RacingUserRepo(winner),
        client=FakeOIDCClient(bundle=_bundle(claims={"sub": "kc-bob", "name": "Bob"})),
        cfg=_cfg(auto_provision_login=True),
    )

    state, cookie = await _login_and_get_state(svc)
    result = await svc.handle_oidc_callback(code="abc", state=state, state_cookie_raw=cookie)
    assert result.next_url == "/home"


@pytest.mark.asyncio
async def test_request_partitions_skip_reserved_names():
    repo = FakeMembershipRepo(
        seed=[(7, "all", "owner"), (7, "ALL", "viewer"), (7, "team", "editor"), (8, "x", "viewer")]
    )
    partitions = await _service(membership_repo=repo).list_user_partitions_for_request(7)
    assert [(p["partition"], p["role"]) for p in partitions] == [("team", "editor")]


def test_authorize_manage_members_owner_or_admin_only():
    """#287: an admin manages any partition's members; otherwise only its owner."""
    owner_of_legal = [{"partition": "legal", "role": "owner"}, {"partition": "hr", "role": "editor"}]
    resource = {"partition": "legal", "user_partitions": owner_of_legal}
    assert AuthService.authorize(
        user={"id": 7, "is_admin": False}, action="partition:manage_members", resource=resource
    )
    assert AuthService.authorize(
        user={"id": 1, "is_admin": True},
        action="partition:manage_members",
        resource={"partition": "legal", "user_partitions": []},
    )
    for partition in ("hr", "secret"):
        assert not AuthService.authorize(
            user={"id": 7, "is_admin": False},
            action="partition:manage_members",
            resource={"partition": partition, "user_partitions": owner_of_legal},
        )
    assert not AuthService.authorize(user={"id": 7, "is_admin": False}, action="partition:manage_members")
    assert not AuthService.authorize(
        user=None, action="partition:manage_members", resource=resource | {"user_partitions": []}
    )
