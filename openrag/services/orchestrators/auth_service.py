"""AuthService — OIDC flow + auth-policy orchestration (Phase 8A.1).

Business logic extracted from ``routers/auth.py`` and the auth helpers in
``routers/utils.py``. The router keeps HTTP transport only (cookies,
redirects, JSON error shaping, the ``AUTH_MODE`` gate); every decision
lives here and is unit-testable with fake repos / OIDC client.

Compared to the legacy router this service talks to the Phase 7 domain
repositories (``UserRepository``, ``OIDCSessionRepository``) instead of
the Ray ``vectordb`` actor, so it deals in :class:`User` /
:class:`OIDCSession` models rather than ad-hoc dicts.

The cryptographic / cookie primitives (``OIDCClient``, the state-cookie
serializer, Fernet token (de)encryption, opaque session-token issuance)
come from ``services.auth`` — the infrastructure adapters for OIDC.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode, urlparse

from core.auth.chainlit import CHAINLIT_IDP_LOGOUT_MAX_AGE_SECONDS
from core.models.user import FileSlotGrant, OIDCSession, PartitionRole, User, UserPartition
from core.utils.consts import is_reserved_partition_name
from core.utils.exceptions import AuthError, OpenRAGError
from core.utils.logging import get_logger, hash_oidc_sub, mask_email, safe_exception_stack
from services.auth import (
    OIDCClient,
    StateCookiePayload,
    StateCookieSerializer,
    decrypt_token,
    encrypt_token,
    hash_session_token,
    issue_session_token,
)
from services.auth.oidc_client import _CLOCK_SKEW_LEEWAY, _LOGOUT_TOKEN_MAX_AGE_WITHOUT_EXP, LogoutTokenClaims
from services.auth.oidc_groups import extract_partition_roles

if TYPE_CHECKING:
    from core.config.auth import OIDCConfig
    from core.ports.oidc_session_repo import OIDCSessionRepository
    from core.ports.partition_membership_repo import PartitionMembershipRepository
    from core.ports.user_repo import UserRepository

logger = get_logger()

SESSION_COOKIE_NAME = "openrag_session"
# How long after a session was revoked its IdP hint can still be read. Sized
# for Chat logout: its cookie lives from when the browser receives it, which
# is after the revoke, so twice its lifetime covers a reload at the end of it.
# Any revocation in that window matches (back-channel logout, revoke-all, a
# failed refresh); it only adds the hint to a logout already under way.
_CHAT_LOGOUT_HINT_WINDOW = timedelta(seconds=2 * CHAINLIT_IDP_LOGOUT_MAX_AGE_SECONDS)


def _safe_sqlstate(error: Exception) -> str | None:
    """Return only a PostgreSQL SQLSTATE-shaped value from an exception."""
    value = getattr(error, "sqlstate", None)
    if (
        isinstance(value, str)
        and len(value) == 5
        and all(char in "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ" for char in value)
    ):
        return value
    return None


class OIDCFlowError(OpenRAGError):
    """Raised for any recoverable failure inside the OIDC flow.

    Carries the exact ``status_code`` the legacy router used so the thin
    router can reproduce the previous HTTP responses verbatim.
    ``error_description`` is only set for back-channel logout, where the
    OIDC spec wants an ``error_description`` field in the JSON body.
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: int = 400,
        error_description: str | None = None,
    ) -> None:
        super().__init__(message, code="OIDC_FLOW_ERROR", status_code=status_code)
        self.error_description = error_description


# Shown to the user when a login is refused because group sync could not take
# access away; the cause is in the server log only. Answered with 503: these
# writes have no guard and the role is checked by the database, so only an
# unavailable database fails them, and the login can be retried.
_GROUP_SYNC_FAILED = "OIDC group sync failed"


# In-process replay cache for back-channel logout token jti values, mapping
# jti -> replay expiry. A logout token may only be consumed once (OIDC spec). This
# is per-worker; with multiple workers a replay could still reach a different
# worker, but back-channel logout is idempotent (re-revoking sessions is a
# no-op), so this is a defence-in-depth guard, not the sole protection.
_seen_logout_jti: dict[str, int] = {}


def _logout_jti_is_replay(jti: str, exp: int | None, iat: int | None = None) -> bool:
    """Record a logout-token jti and report whether it was already seen."""
    now = int(time.time())
    if exp is None:
        issued_at = iat if iat is not None else now
        replay_expires_at = max(issued_at + _LOGOUT_TOKEN_MAX_AGE_WITHOUT_EXP, now) + _CLOCK_SKEW_LEEWAY
    else:
        replay_expires_at = exp + _CLOCK_SKEW_LEEWAY
    # Prune expired entries to bound memory.
    for old_jti, old_exp in list(_seen_logout_jti.items()):
        if old_exp < now:
            del _seen_logout_jti[old_jti]
    if jti in _seen_logout_jti:
        return True
    _seen_logout_jti[jti] = replay_expires_at
    return False


@dataclass
class LoginRedirect:
    """Everything the router needs to start the Authorization Code flow."""

    authorization_url: str
    state_cookie_name: str
    state_cookie_value: str
    state_cookie_max_age: int


@dataclass
class CallbackResult:
    """Everything the router needs to finish login (set session cookie)."""

    session_cookie_name: str
    session_cookie_value: str  # plaintext — only the SHA-256 hash is stored
    session_cookie_max_age: int
    next_url: str


def _utcnow() -> datetime:
    """Naive local ``now`` — matches the DB columns.

    The ``oidc_sessions`` timestamp columns are ``TIMESTAMP WITHOUT TIME
    ZONE`` and every read site compares against ``datetime.now()``; using a
    tz-aware value here would make freshly-issued sessions look pre-expired
    on non-UTC hosts (and asyncpg refuses tz-aware against tz-naive).
    """
    return datetime.now()


class AuthService:
    """Owns the OIDC Authorization-Code + PKCE flow and auth policy."""

    ROLE_HIERARCHY: dict[str, int] = {"viewer": 1, "editor": 2, "owner": 3}

    # Defence-in-depth: an IdP claim mapping may only ever write these two
    # columns. Mirrors the startup validator and the repo whitelist.
    _OIDC_CLAIM_MAPPING_ALLOWED_FIELDS = frozenset({"display_name", "email"})

    def __init__(
        self,
        *,
        user_repo: UserRepository,
        oidc_session_repo: OIDCSessionRepository,
        membership_repo: PartitionMembershipRepository,
        oidc_client: OIDCClient | None,
        config: OIDCConfig,
    ) -> None:
        self._user_repo = user_repo
        self._oidc_session_repo = oidc_session_repo
        # Read to authorize requests, and written by the OIDC group sync at login.
        self._membership_repo = membership_repo
        self._oidc_client = oidc_client
        self._config = config

    # ------------------------------------------------------------------
    # OIDC flow
    # ------------------------------------------------------------------

    async def start_oidc_login(self, next_url: str | None) -> LoginRedirect:
        """Generate PKCE + state/nonce and build the IdP authorization URL."""
        client = self._require_client()
        state, nonce = OIDCClient.generate_state_and_nonce()
        code_verifier, code_challenge = OIDCClient.generate_pkce_pair()

        try:
            auth_url = await client.build_authorization_url(
                state=state,
                nonce=nonce,
                code_challenge=code_challenge,
            )
        except Exception as e:
            logger.error(f"Failed to build OIDC authorization URL: {e}")
            raise OIDCFlowError(
                "OIDC discovery failed — see server logs.",
                status_code=502,
            ) from e

        payload = StateCookiePayload(
            state=state,
            nonce=nonce,
            code_verifier=code_verifier,
            next_url=self.sanitize_next_url(next_url),
        )
        cookie_value = self._state_serializer().dumps(payload)
        return LoginRedirect(
            authorization_url=auth_url,
            state_cookie_name=StateCookieSerializer.COOKIE_NAME,
            state_cookie_value=cookie_value,
            state_cookie_max_age=StateCookieSerializer.DEFAULT_TTL_SECONDS,
        )

    async def handle_oidc_callback(
        self,
        *,
        code: str | None,
        state: str | None,
        state_cookie_raw: str | None,
    ) -> CallbackResult:
        """Validate the IdP redirect, resolve the user, create a session."""
        client = self._require_client()

        if not code or not state:
            raise OIDCFlowError("Missing 'code' or 'state' query parameter.")
        if not state_cookie_raw:
            raise OIDCFlowError("OIDC state cookie missing.")

        try:
            payload = self._state_serializer().loads(state_cookie_raw)
        except ValueError as e:
            logger.warning(f"Invalid OIDC state cookie: {e}")
            raise OIDCFlowError("Invalid or expired OIDC state cookie.") from e

        # CSRF: the query ``state`` must match the signed cookie.
        if state != payload.state:
            logger.warning("OIDC state mismatch between query and cookie")
            raise OIDCFlowError("OIDC state mismatch.")

        try:
            bundle = await client.exchange_code(
                code=code,
                code_verifier=payload.code_verifier,
                expected_nonce=payload.nonce,
            )
        except Exception as e:
            # Generic message — IdP URLs / internals must not leak via HTTP.
            logger.exception("OIDC code exchange failed")
            raise OIDCFlowError("OIDC code exchange failed") from e

        sub = bundle.claims.get("sub")
        if not isinstance(sub, str) or not sub.strip():
            logger.warning("Invalid OIDC ID token: 'sub' claim must be a non-empty string")
            raise OIDCFlowError("ID token 'sub' claim must be a non-empty string.")

        user = await self._resolve_user(sub, bundle.claims)
        user = await self._sync_auto_provisioned(user, sub, bundle.claims)
        user = await self._apply_claim_mapping(user, bundle)
        await self._sync_oidc_memberships(user, bundle.claims)

        now = _utcnow()
        expires_in = max(int(bundle.expires_in or 0), 60)
        access_token_expires_at = now + timedelta(seconds=expires_in)
        session_expires_at = now + timedelta(days=7) if bundle.refresh_token else access_token_expires_at

        plain, token_hash = issue_session_token()
        key = self._config.token_encryption_key
        await self._oidc_session_repo.create_session(
            OIDCSession(
                session_token_hash=token_hash,
                user_id=user.id,
                sub=sub,
                sid=bundle.claims.get("sid"),
                id_token_encrypted=encrypt_token(bundle.id_token, key=key),
                access_token_encrypted=encrypt_token(bundle.access_token, key=key),
                refresh_token_encrypted=encrypt_token(bundle.refresh_token, key=key),
                access_token_expires_at=access_token_expires_at,
                session_expires_at=session_expires_at,
                created_at=now,
            )
        )

        next_url = self.sanitize_next_url(payload.next_url)
        max_age = max(int((session_expires_at - now).total_seconds()), 1)
        logger.info(f"OIDC login success — user_id={user.id}, sid={bundle.claims.get('sid')!r}, next={next_url!r}")
        return CallbackResult(
            session_cookie_name=SESSION_COOKIE_NAME,
            session_cookie_value=plain,
            session_cookie_max_age=max_age,
            next_url=next_url,
        )

    async def handle_backchannel_logout(self, logout_token: str) -> int:
        """Verify an IdP logout token and revoke the named session(s)."""
        client = self._require_client()
        try:
            claims = await client.verify_logout_token(logout_token)
            self._validate_logout_claims(claims)
        except ValueError as e:
            logger.warning(f"Invalid back-channel logout token: {e}")
            raise OIDCFlowError(str(e), error_description=str(e)) from e
        except Exception as e:
            logger.warning(f"Back-channel logout token verification failed: {e}")
            raise OIDCFlowError("invalid_request") from e

        # Reject replays: a given logout token (jti) must only be processed once.
        if claims.jti and _logout_jti_is_replay(claims.jti, claims.exp, claims.iat):
            logger.warning(f"Replayed back-channel logout token ignored — jti={claims.jti!r}")
            raise OIDCFlowError("logout_token replayed", error_description="logout_token replayed")

        if claims.sid:
            count = await self._oidc_session_repo.revoke_by_sid(claims.sid)
            logger.info(f"Back-channel logout revoked sessions — sid={claims.sid!r}, count={count}")
            return count

        # Policy: sid-less logout tokens are out of scope (still 200 to the
        # IdP so it doesn't retry).
        logger.warning(
            f"Received sid-less back-channel logout token — not supported; "
            f"ignoring per implementation policy (sub_hash={hash_oidc_sub(claims.sub)})"
        )
        return 0

    @staticmethod
    def _validate_logout_claims(claims: LogoutTokenClaims) -> None:
        """Guard claim types from the verified-token adapter before use."""
        for claim_name in ("sub", "sid"):
            value = getattr(claims, claim_name, None)
            if value is not None and (not isinstance(value, str) or not value):
                raise ValueError(f"logout_token {claim_name} claim must be a non-empty string")
        if not claims.sub and not claims.sid:
            raise ValueError("logout_token must contain sub or sid")
        if not isinstance(claims.jti, str) or not claims.jti:
            raise ValueError("logout_token missing jti claim")

    async def revoke_user_oidc_sessions(self, user_id: int) -> int:
        """Revoke all active OIDC sessions for a user.

        Used when the user's API token is rotated so their browser sessions
        can't outlive the rotation.
        """
        return await self._oidc_session_repo.revoke_by_user(user_id)

    async def end_oidc_session(self, session_cookie_value: str) -> bool:
        """Revoke the session behind a browser cookie, without the IdP logout.

        Chat logout calls this, then reloads the page into ``/auth/logout``
        for the IdP side (see :meth:`logout`). Returns whether a live session
        was revoked; a storage failure is raised to the caller.
        """
        session = await self._oidc_session_repo.get_by_token_hash(hash_session_token(session_cookie_value))
        if session is None:
            return False
        return await self._oidc_session_repo.revoke_session(session.id)

    async def is_chat_logout_pending(self, handoff_cookie_value: str) -> bool:
        """Whether Chat logout's hand-off cookie names a session it just ended.

        A session that is live (Chat logout couldn't revoke it) or was
        revoked in the last ``_CHAT_LOGOUT_HINT_WINDOW``. Any other value was
        not set by Chat logout: a page on a sibling subdomain can set a cookie
        for the parent domain, and must not send the browser into logout. A
        storage failure is raised to the caller.
        """
        token_hash = hash_session_token(handoff_cookie_value)
        if await self._oidc_session_repo.get_by_token_hash(token_hash) is not None:
            return True
        revoked = await self._oidc_session_repo.get_recently_revoked_by_token_hash(
            token_hash, within=_CHAT_LOGOUT_HINT_WINDOW
        )
        return revoked is not None

    async def _session_to_log_out(self, session_cookie_value: str) -> OIDCSession | None:
        """Revoke the session behind the cookie and return it, for the IdP hint.

        A session revoked in the last ``_CHAT_LOGOUT_HINT_WINDOW`` is returned
        too: Chat logout revokes its session itself, then reloads into this
        logout. One revoked another way in that window is returned as well,
        which only adds the hint. A storage error returns ``None``: the logout
        still clears the cookies and goes to the IdP, without the hint.
        """
        token_hash = hash_session_token(session_cookie_value)
        try:
            session = await self._oidc_session_repo.get_by_token_hash(token_hash)
            if session is None:
                return await self._oidc_session_repo.get_recently_revoked_by_token_hash(
                    token_hash, within=_CHAT_LOGOUT_HINT_WINDOW
                )
        except Exception as e:
            logger.warning(f"Failed to read oidc_session during logout: {e}")
            return None
        try:
            await self._oidc_session_repo.revoke_session(session.id)
        except Exception as e:
            logger.warning(f"Failed to revoke oidc_session during logout: {e}")
        return session

    async def logout(self, session_cookie_value: str | None) -> str | None:
        """Revoke the local session and build the IdP end-session redirect.

        Returns the redirect target, or ``None`` when neither an IdP
        ``end_session_endpoint`` nor a configured post-logout URL exists
        (the router then just confirms the logout in place).
        """
        client = self._require_client()

        id_token_hint: str | None = None
        if session_cookie_value:
            session = await self._session_to_log_out(session_cookie_value)
            if session and session.id_token_encrypted:
                try:
                    id_token_hint = decrypt_token(
                        session.id_token_encrypted,
                        key=self._config.token_encryption_key,
                    )
                except ValueError as e:
                    logger.warning(f"Failed to decrypt id_token for logout: {e}")

        local_target = self._config.post_logout_redirect_uri or None
        redirect_target: str | None = local_target
        try:
            meta = await client.discover()
            end_session = meta.get("end_session_endpoint")
            if end_session:
                params: dict[str, str] = {"client_id": self._config.client_id}
                if local_target:
                    params["post_logout_redirect_uri"] = local_target
                if id_token_hint:
                    params["id_token_hint"] = id_token_hint
                redirect_target = f"{end_session}?{urlencode(params)}"
        except Exception as e:
            logger.warning(f"OIDC discovery failed during logout, skipping IdP redirect: {e}")

        return redirect_target

    # ------------------------------------------------------------------
    # Request authentication helpers
    # ------------------------------------------------------------------

    async def get_user_for_request(self, user_id: int) -> dict[str, Any] | None:
        user = await self._user_repo.get_user(user_id)
        return self._user_to_request_dict(user) if user else None

    async def get_user_by_token_for_request(self, token: str) -> dict[str, Any] | None:
        user = await self._user_repo.get_user_by_token(hash_session_token(token))
        return self._user_to_request_dict(user) if user else None

    async def list_user_partitions_for_request(self, user_id: int) -> list[dict[str, Any]]:
        memberships = await self._membership_repo.list_user_partitions(user_id)
        # Reserved names are never memberships.
        return [
            {
                "partition": membership.partition,
                "role": membership.role.value,
                "created_at": membership.added_at.isoformat() if membership.added_at else None,
            }
            for membership in memberships
            if not is_reserved_partition_name(membership.partition)
        ]

    async def get_oidc_session_by_token_for_request(self, token: str) -> dict[str, Any] | None:
        session = await self._oidc_session_repo.get_by_token_hash(hash_session_token(token))
        return self._oidc_session_to_request_dict(session) if session else None

    async def get_oidc_session_by_id_for_request(self, session_id: int) -> dict[str, Any] | None:
        session = await self._oidc_session_repo.get_by_id(session_id)
        return self._oidc_session_to_request_dict(session) if session else None

    async def update_oidc_session_tokens_for_request(
        self,
        *,
        session_id: int,
        access_token_encrypted: bytes,
        refresh_token_encrypted: bytes | None,
        access_token_expires_at: datetime,
    ) -> None:
        updates: dict[str, Any] = {
            "access_token_encrypted": access_token_encrypted,
            "access_token_expires_at": access_token_expires_at,
            "last_refresh_at": _utcnow(),
        }
        if refresh_token_encrypted is not None:
            updates["refresh_token_encrypted"] = refresh_token_encrypted
        session = await self._oidc_session_repo.update_session(session_id, **updates)
        if session is None:
            raise ValueError(f"oidc_session id={session_id} does not exist")

    async def revoke_oidc_session_by_id_for_request(self, session_id: int) -> None:
        await self._oidc_session_repo.revoke_session(session_id)

    async def revoke_oidc_sessions_by_user(self, user_id: int) -> int:
        """Revoke every active OIDC browser session for a user."""
        count = await self._oidc_session_repo.revoke_by_user(user_id)
        logger.info("Revoked OIDC sessions by user", user_id=user_id, count=count)
        return count

    @staticmethod
    def oidc_session_needs_refresh(session: dict[str, Any]) -> bool:
        from services.auth.refresh import session_needs_refresh

        return session_needs_refresh(session)

    @staticmethod
    def oidc_session_was_refreshed_since(previous: dict[str, Any], current: dict[str, Any]) -> bool:
        from services.auth.refresh import session_was_refreshed_since

        return session_was_refreshed_since(previous, current)

    async def refresh_session_if_needed(self, *, session: dict[str, Any], enc_key: str) -> dict[str, Any] | None:
        """Refresh the IdP access token when it is near expiry.

        Thin seam over :func:`services.auth.refresh.refresh_session_if_needed`,
        passing ``self`` as the auth-service the helper calls back into. Keeping
        it on the orchestrator lets the middleware reach refresh through the same
        ``AuthService`` it already uses for every other session operation —
        the API layer never imports the services helper directly.
        """
        from services.auth.refresh import refresh_session_if_needed as _refresh

        return await _refresh(session=session, enc_key=enc_key, auth_service=self)

    # ------------------------------------------------------------------
    # Auth policy — pure helpers (no I/O)
    # ------------------------------------------------------------------

    @staticmethod
    def _uget(user: Any, key: str, default: Any = None) -> Any:
        """Read a user attribute whether ``user`` is a dict or :class:`User`.

        The legacy middleware binds ``request.state.user`` as a dict; the
        new repos return :class:`User`. Both shapes flow through these
        helpers during the shim period.
        """
        if isinstance(user, dict):
            return user.get(key, default)
        return getattr(user, key, default)

    @staticmethod
    def _user_to_request_dict(user: User) -> dict[str, Any]:
        return {
            "id": user.id,
            "display_name": user.display_name,
            "external_user_id": user.external_user_id,
            "email": user.email,
            "is_admin": user.is_admin,
            "file_quota": user.file_quota,
            "file_count": user.file_count,
            "memberships": [
                {
                    "partition": membership.partition,
                    "role": membership.role.value,
                    "added_at": membership.added_at.isoformat() if membership.added_at else None,
                }
                for membership in user.partitions
            ],
        }

    @staticmethod
    def _oidc_session_to_request_dict(session: OIDCSession) -> dict[str, Any]:
        return {
            "id": session.id,
            "user_id": session.user_id,
            "sub": session.sub,
            "sid": session.sid,
            "id_token_encrypted": session.id_token_encrypted,
            "access_token_encrypted": session.access_token_encrypted,
            "refresh_token_encrypted": session.refresh_token_encrypted,
            "access_token_expires_at": session.access_token_expires_at,
            "session_expires_at": session.session_expires_at,
            "created_at": session.created_at,
            "last_refresh_at": session.last_refresh_at,
            "revoked_at": session.revoked_at,
        }

    @classmethod
    def require_admin(cls, user: Any) -> Any:
        """Raise :class:`AuthError` (403) unless the user is an admin."""
        if not user or not cls._uget(user, "is_admin", False):
            raise AuthError("Admin privileges required", status_code=403)
        return user

    @classmethod
    def check_partition_access(
        cls,
        *,
        user: Any,
        partition: str,
        user_partitions: list[dict[str, Any]],
        required_role: str,
        super_admin_mode: bool = False,
    ) -> bool:
        """Pure port of ``ensure_partition_role``.

        Unlike the legacy helper this does **not** probe the vector DB for
        partition existence — the "unknown partition is allowed" branch was
        an I/O side effect. Callers that still need it must validate
        existence separately; here, absence of a membership for an
        otherwise-known partition is a 403.
        """
        if super_admin_mode and cls._uget(user, "is_admin", False):
            return True

        membership = next(
            (p for p in user_partitions if p.get("partition") == partition),
            None,
        )
        if not membership:
            raise AuthError(
                f"Access to partition '{partition}' forbidden",
                status_code=403,
            )

        user_role = membership.get("role")
        if user_role not in cls.ROLE_HIERARCHY:
            raise AuthError(
                f"Access to partition '{partition}' forbidden",
                status_code=403,
            )
        if cls.ROLE_HIERARCHY[user_role] < cls.ROLE_HIERARCHY[required_role]:
            raise AuthError(
                f"{required_role.capitalize()} role required for partition '{partition}'",
                status_code=403,
            )
        return True

    @classmethod
    def authorize(cls, *, user: Any, action: str, resource: dict[str, Any] | None = None) -> bool:
        """Single authorization decision point (PDP) — deny-by-default.

        The seam every capability check should route through so policy lives in one
        place instead of being inlined at call sites (which is how the rules drift).
        Each ``action`` owns its rule here; an unknown action is a programming error
        and is denied loudly rather than silently allowed.

        Intentionally minimal today (task access and managing a partition's members).
        Other checks (partition roles via :meth:`check_partition_access`) will migrate here.

        TODO(org): add an org-admin tier — allow when ``user`` is an admin of the
        organization that owns ``resource`` (``resource['org_id'] == user's org``).
        Until orgs exist, ``is_admin`` is the system-wide admin signal.
        """
        match action:
            case "task:access":
                # Admins may access any task — consistent with the admin jobs list,
                # which lists every user's tasks. Otherwise only the task's owner.
                if cls._uget(user, "is_admin", False):
                    return True
                # Deny-by-default: both identities must be present before comparing,
                # so a missing/partially-hydrated principal or a malformed task
                # (user_id=None) can never match by two Nones.
                owner_id = (resource or {}).get("user_id")
                user_id = cls._uget(user, "id", None)
                return owner_id is not None and user_id is not None and owner_id == user_id
            case "partition:manage_members":
                # An admin can already regenerate any user's token and act as the
                # partition's owner, so managing members directly gives them nothing
                # new; it only spares the detour (#287). Reading the partition's
                # documents still takes a membership or SUPER_ADMIN_MODE.
                if cls._uget(user, "is_admin", False):
                    return True
                partition = (resource or {}).get("partition")
                memberships = (resource or {}).get("user_partitions") or []
                return any(
                    m.get("partition") == partition and m.get("role") == PartitionRole.OWNER.value for m in memberships
                )
            case _:
                raise ValueError(f"Unknown authorization action: {action!r}")

    # ── File quota (#664) ─────────────────────────────────────────────

    @classmethod
    def has_unlimited_file_quota(cls, user: Any, *, default_quota: int) -> bool:
        """Whether ``user`` is exempt from the file quota.

        Quota semantics: admins bypass; a per-user ``file_quota`` of ``None``
        falls back to the global default; a *resolved* quota ``< 0`` means
        unlimited. So a negative global default only lifts the quota of users
        without a per-user override; an explicit per-user limit always holds.
        """
        if cls._uget(user, "is_admin", False):
            return True
        user_quota = cls._uget(user, "file_quota")
        if user_quota is None:
            user_quota = default_quota
        return user_quota < 0

    async def reserve_file_slot(self, user_id: int, reservation_id: str, *, default_quota: int) -> FileSlotGrant:
        """Take one file slot for an upload, or refuse it.

        The check and the increment are one conditional UPDATE in the user
        repo, so concurrent uploads can never take more slots than the quota
        leaves (the read-then-check this replaces admitted every racer). The
        in-memory pending-task count is not an input: a held slot is already
        in ``users.file_count``.

        Returns ``RESERVED`` (the caller now owns the slot and must see it
        consumed or released) or ``UNLIMITED`` (nothing to own). Raises
        ``FILE_QUOTA_EXCEEDED`` (403) when the quota is full.
        """
        grant = await self._user_repo.try_reserve_file_slot(user_id, reservation_id, default_quota=default_quota)
        if grant is FileSlotGrant.DENIED:
            raise OpenRAGError(
                "File quota exceeded. Delete a file or ask an administrator to raise your quota.",
                code="FILE_QUOTA_EXCEEDED",
                status_code=403,
            )
        return grant

    async def release_file_slot(self, reservation_id: str) -> None:
        """Give back a slot no file consumed. Idempotent, and never raises.

        It runs on cleanup paths, where raising would replace the error the
        caller needs. A lost release is retried by the completion tracker's
        sweep, so it is logged rather than raised.
        """
        try:
            await self._user_repo.release_file_slot(reservation_id)
        except Exception as exc:
            logger.bind(reservation_id=reservation_id).warning(
                "Failed to release a file-quota reservation; the reconcile sweep will retry",
                error=str(exc),
            )

    def sanitize_next_url(self, next_url: str | None) -> str:
        """Block open redirects, header injection, and protocol-relative paths.

        Accept a same-origin relative path (``/...`` but not ``//...`` and
        not ``/\\...``) or an absolute URL whose origin is explicitly
        whitelisted; fall back to ``/`` otherwise.

        Defenses applied beyond the basic prefix check:
          * any CR / LF / NUL byte triggers fallback (HTTP response splitting
            and header injection via ``Location: ...``).
          * a path-relative value whose second character is ``/`` or ``\\``
            is rejected because Chrome / Edge parse ``/\\evil.com`` as a
            host-relative URL whose host is ``evil.com``.
          * any apparent path is re-parsed and only accepted when
            ``urlsplit`` confirms an empty ``scheme`` and ``netloc``.
        """
        if not next_url:
            return "/"
        if any(ch in next_url for ch in ("\r", "\n", "\x00")):
            return "/"
        if next_url.startswith("/"):
            if len(next_url) > 1 and next_url[1] in ("/", "\\"):
                return "/"
            parsed = urlparse(next_url)
            if parsed.scheme or parsed.netloc:
                return "/"
            return next_url
        parsed = urlparse(next_url)
        if parsed.scheme in ("http", "https") and parsed.netloc:
            origin = f"{parsed.scheme}://{parsed.netloc}"
            if origin in self._allowed_next_origins():
                return next_url
        return "/"

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _require_client(self) -> OIDCClient:
        if self._oidc_client is None:
            raise OIDCFlowError("OIDC is not configured.", status_code=400)
        return self._oidc_client

    def _state_serializer(self) -> StateCookieSerializer:
        return StateCookieSerializer(secret_key=self._config.token_encryption_key)

    @staticmethod
    def _allowed_next_origins() -> set[str]:
        """Origins accepted as post-login redirect targets.

        Mirrors the CORS allowlist in ``api/main.py``: the admin UI (nginx)
        published on the host at ``ADMIN_UI_PORT``. Browsers drop the default
        port, so ``ADMIN_UI_PORT=80`` collapses to a bare ``http://localhost``.
        """
        port = os.getenv("ADMIN_UI_PORT", "8081")
        origin = "http://localhost" if port == "80" else f"http://localhost:{port}"
        return {origin}

    @staticmethod
    def _display_name_from_claims(claims: dict[str, Any], sub: str) -> str:
        """Pick a printable display name from the standard OIDC claims."""
        for key in ("name", "preferred_username"):
            value = claims.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        given = claims.get("given_name") or ""
        family = claims.get("family_name") or ""
        composed = f"{given} {family}".strip()
        if composed:
            return composed
        return f"oidc-{sub[:8]}"

    @classmethod
    def _parse_claim_mapping(cls, raw: str) -> dict[str, str]:
        """Parse ``OIDC_CLAIM_MAPPING`` (CSV of ``db_field:claim`` pairs).

        Non-whitelisted / malformed entries are dropped silently — the
        hard-failure path is the startup validator; at login time we log
        and continue rather than break the flow.
        """
        raw = (raw or "").strip()
        if not raw:
            return {}
        mapping: dict[str, str] = {}
        for pair in raw.split(","):
            pair = pair.strip()
            if not pair or ":" not in pair:
                continue
            db_field, claim = pair.split(":", 1)
            db_field = db_field.strip()
            claim = claim.strip()
            if db_field not in cls._OIDC_CLAIM_MAPPING_ALLOWED_FIELDS or not claim:
                continue
            mapping[db_field] = claim
        return mapping

    async def _resolve_user(self, sub: str, claims: dict[str, Any]) -> User:
        """Look the user up by ``sub``; auto-provision if configured.

        An account provisioned from ``auth.seed_users`` is refused: its
        external_user_id is an operator-chosen key, not an IdP ``sub``, and a
        login on it would hand the IdP its profile, memberships and possibly
        admin rights. Raised here, before any profile sync, claim mapping or
        group sync writes to it.
        """
        user = await self._user_repo.get_user_by_external_id(sub)
        if user is not None:
            return self._refuse_managed(user)

        if not self._config.auto_provision_login:
            logger.warning(f"OIDC login rejected — user not registered (sub_hash={hash_oidc_sub(sub)})")
            raise OIDCFlowError("User not registered", status_code=403)

        display_name = self._display_name_from_claims(claims, sub)
        email = claims.get("email")
        try:
            user = await self._user_repo.create_user(
                User(
                    display_name=display_name,
                    external_user_id=sub,
                    email=email if isinstance(email, str) and email.strip() else None,
                    is_admin=False,
                )
            )
        except Exception as e:
            # Concurrent first-login race or DB failure. Re-read by sub first;
            # if an email collision caused the insert failure, return an
            # actionable conflict instead of an opaque 500.
            logger.bind(
                sub_hash=hash_oidc_sub(sub),
                error_type=type(e).__name__,
                sqlstate=_safe_sqlstate(e),
                exception_stack=safe_exception_stack(e),
            ).error("OIDC auto-provisioning failed")
            user = await self._user_repo.get_user_by_external_id(sub)
            if user is not None:
                return self._refuse_managed(user)
            if isinstance(email, str) and email.strip():
                existing = await self._user_repo.get_user_by_email(email)
                if existing is not None:
                    logger.error(
                        f"OIDC auto-provisioning blocked for sub_hash={hash_oidc_sub(sub)}: an account with email "
                        f"{mask_email(email)} already exists under a different identity. Set that "
                        f"user's external_user_id to the exact subject from the identity provider. "
                        f"Use sub_hash to correlate this event with the provider's subject."
                    )
                    raise OIDCFlowError(
                        "An account with this email already exists. Ask your administrator to "
                        "link it to your identity provider login.",
                        status_code=409,
                    ) from e
            raise OIDCFlowError("Failed to provision user", status_code=500) from e
        else:
            logger.info(f"OIDC auto-provisioned new user — user_id={user.id}, sub_hash={hash_oidc_sub(sub)}")
        return user

    @staticmethod
    def _refuse_managed(user: User) -> User:
        """Return ``user``, or raise a 403 if it is managed by ``auth.seed_users``."""
        if user.managed_by_config:
            logger.bind(user_id=user.id).warning(
                "OIDC login rejected: the matching account is managed by auth.seed_users"
            )
            raise OIDCFlowError("User not allowed to log in through the identity provider", status_code=403)
        return user

    async def _sync_auto_provisioned(
        self,
        user: User,
        sub: str,
        claims: dict[str, Any],
    ) -> User:
        """Keep display_name/email in sync with the IdP on every login.

        Only active when ``auto_provision_login`` is on — then the IdP is
        the source of truth for these two fields so a rename upstream does
        not drift. No-op when the row already matches.
        """
        if not self._config.auto_provision_login:
            return user

        derived_display = self._display_name_from_claims(claims, sub)
        raw_email = claims.get("email")
        derived_email = raw_email.strip() if isinstance(raw_email, str) and raw_email.strip() else None

        updates: dict[str, Any] = {}
        if derived_display and user.display_name != derived_display:
            updates["display_name"] = derived_display
        if derived_email is not None and user.email != derived_email:
            updates["email"] = derived_email
        if not updates:
            return user

        try:
            refreshed = await self._user_repo.update_user(user.id, **updates)
        except Exception as e:
            logger.warning(f"OIDC auto-provision sync failed for user_id={user.id}: {e}")
            return user
        return refreshed or user

    async def _apply_claim_mapping(self, user: User, bundle: Any) -> User:
        """Apply the optional ``OIDC_CLAIM_MAPPING`` (display_name/email only)."""
        mapping = self._parse_claim_mapping(self._config.claim_mapping)
        if not mapping:
            return user

        if self._config.claim_source == "userinfo":
            try:
                claims_for_mapping = await self._require_client().fetch_userinfo(bundle.access_token)
            except Exception as e:
                logger.warning(f"OIDC userinfo fetch failed: {e}")
                raise OIDCFlowError("Failed to fetch userinfo from IdP.") from e
            # OIDC Core 1.0 §5.3.2: verify userinfo.sub matches id_token.sub
            # before trusting any userinfo claim, to defend against userinfo
            # response substitution.
            id_token_sub = bundle.claims.get("sub") if isinstance(bundle.claims, dict) else None
            userinfo_sub = claims_for_mapping.get("sub") if isinstance(claims_for_mapping, dict) else None
            if not userinfo_sub or userinfo_sub != id_token_sub:
                logger.warning("OIDC userinfo sub mismatch — refusing claim mapping")
                raise OIDCFlowError("Userinfo sub does not match ID token sub.")
        else:
            claims_for_mapping = bundle.claims

        updates: dict[str, Any] = {}
        for db_field, claim in mapping.items():
            value = claims_for_mapping.get(claim)
            if value is None:
                continue
            if getattr(user, db_field, None) == value:
                continue
            updates[db_field] = value
        if not updates:
            return user

        try:
            refreshed = await self._user_repo.update_user(user.id, **updates)
        except Exception as e:
            logger.warning(f"update_user failed for user_id={user.id}: {e}")
            return user
        return refreshed or user

    async def _sync_oidc_memberships(self, user: User, claims: dict[str, Any]) -> None:
        """Reconcile partition memberships from the IdP group claim (Phase 15).

        Off unless ``OIDC_CLAIM_GROUPS`` names a claim. When on, the verified
        ID-token groups are translated to ``(partition, role)`` pairs and the
        user's memberships are brought in line: missing ones are added, changed
        roles updated, and — only when ``OIDC_GROUP_SYNC_PRUNE`` is set *and*
        the token actually carries the groups claim — memberships absent from
        the token are removed (the IdP becomes the sole source of truth). A
        missing claim never prunes, to avoid mass-revocation on a
        misconfiguration. ``is_admin`` is never touched here.

        A failure that would leave the user with *less* access than the token
        grants (an add or a role raise, e.g. on a partition that does not exist
        yet, which trips the FK) is logged and skipped so it cannot block an
        otherwise-valid login. A failure that would leave *more* access (a role
        lowered, a membership pruned, or memberships that cannot be read) raises
        :class:`OIDCFlowError`, so no session is created on stale rights. Reads
        groups from the claims already in hand — no extra IdP round-trip.
        """
        if not (self._config.claim_groups or "").strip():
            return

        desired = dict(extract_partition_roles(claims, self._config))  # {partition: role}

        try:
            current_memberships = await self._membership_repo.list_user_partitions(user.id)
        except Exception as e:
            logger.bind(user_id=user.id).exception("OIDC group sync: failed to read memberships")
            raise OIDCFlowError(_GROUP_SYNC_FAILED, status_code=503) from e
        current = {m.partition: m.role.value for m in current_memberships}

        # Add missing / update changed roles from the token.
        for partition, role in desired.items():
            if current.get(partition) == role:
                continue
            lowering = partition in current and self.ROLE_HIERARCHY[role] < self.ROLE_HIERARCHY[current[partition]]
            try:
                if partition in current:
                    await self._membership_repo.update_partition_role(user.id, partition, PartitionRole(role))
                    logger.bind(user_id=user.id, partition=partition, role=role).info(
                        "OIDC group sync: updated partition role"
                    )
                else:
                    await self._membership_repo.assign_partition(
                        UserPartition(user_id=user.id, partition=partition, role=PartitionRole(role))
                    )
                    logger.bind(user_id=user.id, partition=partition, role=role).info(
                        "OIDC group sync: added partition membership"
                    )
            except Exception as e:
                log = logger.bind(user_id=user.id, partition=partition, role=role)
                if lowering:
                    log.exception("OIDC group sync: could not lower partition role")
                    raise OIDCFlowError(_GROUP_SYNC_FAILED, status_code=503) from e
                log.warning(
                    f"OIDC group sync: could not apply membership (partition may not exist or other error): {e}"
                )
            # Reached only on success: a failed change away from owner raised above.
            if current.get(partition) == PartitionRole.OWNER.value:
                await self._warn_if_left_without_owner(partition)

        # Prune memberships not present in the token (opt-in).
        #
        # Mass-revocation guard: only prune when the IdP actually *asserted* a
        # groups claim in this token. A missing claim (mapper disabled, wrong
        # OIDC_CLAIM_GROUPS, scope not granted, transient omission) yields an
        # empty ``desired`` that means "no signal" — NOT "revoke everything";
        # pruning there would wipe every synced user's access on a single
        # config mistake. An explicit empty list (``groups: []`` — user
        # genuinely in no groups) is a real signal and still prunes.
        #
        # "Asserted" must match what the mapper can actually parse
        # (``_coerce_groups`` accepts only ``str``/``list``/``tuple``): a
        # malformed non-null claim (number, dict) maps to zero groups, so
        # treating it as asserted would prune everything on the exact
        # misconfiguration this guard defends against. Such claims skip prune.
        if self._config.group_sync_prune:
            raw_groups = claims.get(self._config.claim_groups) if isinstance(claims, dict) else None
            groups_asserted = isinstance(raw_groups, (str, list, tuple))
            if not groups_asserted:
                logger.bind(user_id=user.id).warning(
                    f"OIDC group sync: skipping prune — token carries no usable {self._config.claim_groups!r} "
                    "claim (guard against mass-revocation on a missing/misconfigured claim)"
                )
                return
            for partition in current:
                if partition in desired:
                    continue
                try:
                    await self._membership_repo.remove_partition(user.id, partition)
                    logger.bind(user_id=user.id, partition=partition).info(
                        "OIDC group sync: pruned partition membership"
                    )
                except Exception as e:
                    logger.bind(user_id=user.id, partition=partition).exception("OIDC group sync: prune failed")
                    raise OIDCFlowError(_GROUP_SYNC_FAILED, status_code=503) from e
                if current[partition] == PartitionRole.OWNER.value:
                    await self._warn_if_left_without_owner(partition)

    async def _warn_if_left_without_owner(self, partition: str) -> None:
        """Log when group sync has just taken a partition's last owner away.

        Sync follows the IdP even then: a partition with no owner can still be
        read and edited, but only a super-admin can manage its members until the
        IdP gives someone its owner group and that user logs in. Checking is
        best-effort; a failure here is logged and never blocks the login.
        """
        log = logger.bind(partition=partition)
        try:
            members = await self._membership_repo.list_partition_users(partition)
        except Exception as e:
            log.warning(f"OIDC group sync: could not check the partition's owners: {e}")
            return
        if not any(m.role == PartitionRole.OWNER for m in members):
            log.warning("OIDC group sync: partition has no owner left; give a user its owner group in the IdP")


__all__ = [
    "AuthService",
    "OIDCFlowError",
    "LoginRedirect",
    "CallbackResult",
    "SESSION_COOKIE_NAME",
]
