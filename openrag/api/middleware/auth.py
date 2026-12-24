"""AuthMiddleware (Phase 10C — moved from ``components/auth/middleware.py``).

Pure relocation. Phase 8 already swapped the original Ray-actor calls
(``vectordb.get_user.remote()``, ``vectordb.get_oidc_session_by_token.remote()``,
``vectordb.list_user_partitions.remote()``) for ``AuthService`` methods on
the request-scoped service container, so the dispatch logic moves
without modification. The middleware supports both auth modes:

* ``AUTH_MODE=token`` (legacy) — single Bearer token from
  ``Authorization: Bearer ...`` or ``?token=`` for ``/static``. Missing
  or invalid token returns **403** with the legacy JSON body — the
  Robot Framework suite under ``tests/api/`` asserts the exact shape.
* ``AUTH_MODE=oidc`` — cookie-based session set by the OIDC callback,
  with lazy access-token refresh. A Bearer token is still accepted as
  a fallback for programmatic clients. Missing/invalid credentials:

    - UI paths → **302** to ``/auth/login?next=<encoded>``
    - API paths → **401** JSON ``{"detail": "Unauthenticated"}``

Either mode answers **429** while the client's address is locked out after
too many failures (``AuthFailureRateLimiter``), except as ``_gate`` describes.

Environment configuration (``AUTH_MODE``, ``AUTH_TOKEN``,
``OIDC_TOKEN_ENCRYPTION_KEY``) is read at **dispatch** time via
``os.getenv`` so tests can monkeypatch ``os.environ`` per case.

Phase 10G migrated the last three legacy importers
(``chainlit_api.py``, the ``components/auth`` test module, and the
``tests/integration/api/test_oidc_lifecycle.py`` fixture) onto this module
and deleted the ``components/auth/middleware.py`` shim.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import time
from collections import OrderedDict, deque
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from functools import partial
from typing import Any, Literal, NamedTuple
from urllib.parse import quote

from core.auth.chainlit import CHAINLIT_IDP_LOGOUT_COOKIE_NAME, CHAINLIT_TOKEN_COOKIE_NAME
from core.config.auth import AuthBypassConfig
from core.utils.consts import DEFAULT_ADMIN_USER_ID
from core.utils.logging import get_logger
from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from limits import RateLimitItem, WindowStats, parse
from limits.aio.storage import MemoryStorage
from limits.aio.strategies import MovingWindowRateLimiter
from starlette.middleware.base import BaseHTTPMiddleware

logger = get_logger()


SESSION_COOKIE_NAME = "openrag_session"


# Default policy used by the module-level helpers below. The path lists
# themselves live on :class:`core.config.auth.AuthBypassConfig` so the
# Phase 10C "config-driven bypass paths" rule is satisfied; callers that
# need a tighter policy hand a custom :class:`AuthBypassConfig` to
# :class:`AuthMiddleware` at registration time.
_DEFAULT_BYPASS_CONFIG = AuthBypassConfig()


def is_ui_path(path: str, *, bypass_config: AuthBypassConfig | None = None) -> bool:
    """True if this path is a browser-facing page (UI), not an API route.

    Used only in ``AUTH_MODE=oidc`` to decide between a 302 redirect to
    ``/auth/login`` (UI) and a 401 JSON response (API). When in doubt we
    return ``False`` to avoid redirect loops on non-browser clients.
    """
    cfg = bypass_config or _DEFAULT_BYPASS_CONFIG
    if path == "/":
        return True
    if any(path.startswith(p) for p in cfg.api_prefixes):
        return False
    if any(path.startswith(p) for p in cfg.ui_path_prefixes):
        return True
    return False


def is_bypass_path(path: str, *, bypass_config: AuthBypassConfig | None = None) -> bool:
    """True if ``AuthMiddleware`` should let the request through without
    consulting the auth service.

    Matches a literal bypass list (``/docs``, health probes, OIDC
    callback endpoints) plus the entire ``/chainlit`` subtree — Chainlit
    handles its own header-auth callback for those routes.

    ``/assets/`` is also bypassed: Chainlit is submounted at ``/chainlit`` but
    its bundled pdf.js worker requests itself from the origin-root
    ``/assets/pdf.worker*.mjs`` (a runtime-computed URL the HTML root-path
    rewrite never sees). Those files are public frontend bundles — the same
    ones already served (and bypassed) under ``/chainlit/assets`` — so serving
    them at ``/assets`` lets the module worker load with a JS MIME type instead
    of a 403 JSON body that breaks source PDF previews.
    """
    cfg = bypass_config or _DEFAULT_BYPASS_CONFIG
    return path in cfg.bypass_paths or path == "/chainlit" or path.startswith(("/chainlit/", "/assets/"))


def _login_redirect(request: Request, path: str) -> RedirectResponse:
    # The query comes from the scope for the same reason ``path`` does (see
    # ``AuthMiddleware.dispatch``).
    query = request.scope.get("query_string", b"").decode()
    next_path = f"{path}?{query}" if query else path
    return RedirectResponse(url=f"/auth/login?next={quote(next_path, safe='')}", status_code=302)


def _idp_logout_redirect() -> RedirectResponse:
    """Finish a Chat logout at the IdP, as the admin UI's logout does.

    Chat logout revokes the OpenRAG session and sets the cookie that leads
    here on the page reload that follows. ``/auth/logout`` revokes the session
    again if Chat logout couldn't, redirects to the IdP, and clears that
    cookie: until it has, every Chat page load comes back here.
    """
    return RedirectResponse(url="/auth/logout", status_code=302)


async def _is_chat_logout_pending(request: Request, auth_service_for) -> bool:
    """Whether this page load follows a Chat logout and must go on to the IdP.

    Only when the browser no longer holds a session cookie, which Chat logout
    deletes, and the hand-off cookie names a session Chat logout just ended. A
    page on a sibling subdomain can set the hand-off cookie for the parent
    domain, where our deletions never reach it: followed as is, it would log
    the user out on every Chat load. A lookup failure follows nothing, and
    the browser is sent to log in as without the cookie.
    """
    handoff = request.cookies.get(CHAINLIT_IDP_LOGOUT_COOKIE_NAME)
    if not handoff or request.cookies.get(SESSION_COOKIE_NAME):
        return False
    try:
        return await auth_service_for(request).is_chat_logout_pending(handoff)
    except Exception as e:
        logger.bind(error=str(e)).warning("Chat logout hand-off check failed; not following it")
        return False


def _allow_no_auth() -> bool:
    """Whether the no-auth dev bypass (AUTH_TOKEN unset → admin) is allowed.

    Read lazily so it can be toggled per-test, mirroring the other env reads.
    """
    return os.getenv("ALLOW_NO_AUTH", "false").strip().lower() == "true"


def _env_flag(name: str, default: bool) -> bool:
    val = os.environ.get(name)
    if val is None:
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


_CredentialKind = Literal["session", "token"]
_Credential = tuple[str, _CredentialKind]
#: A credential as kept: a digest of its value, and its kind.
_CredentialKey = tuple[bytes, _CredentialKind]


class _Pass(NamedTuple):
    """A generated credential that authenticated from an address lately."""

    expires_at: float
    failed_before: tuple[_CredentialKey, ...]


_Authenticated = tuple[Any, Any]
# The credentials OpenRag generates: a user token (``or-`` and 128 random bits)
# and an OIDC session token (``secrets.token_urlsafe(32)``, 256 bits).
_GENERATED_USER_TOKEN_PATTERN = re.compile(r"or-[0-9a-f]{32}")
_SESSION_TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_-]{43}")
#: During a lockout, failures past the limit still count, up to this many times
#: the limit within a moving window: a rolling budget, which the base window
#: reopening doesn't reset. Once it is spent, only credentials that
#: authenticated from the address lately are checked.
_LOCKOUT_CHECKS_FACTOR = 5
#: Chat calls the API from loopback for every user, so the address is shared by
#: all of them, and any client reaches it through Chat's login check: its budget
#: is larger, so new Chat sign-ins go on longer during a spray, and still
#: bounded, so it can't drive lookups without limit.
_SHARED_LOOPBACK_CHECKS_FACTOR = 50
_SHARED_LOOPBACK_IDENTITIES = frozenset({"ip:127.0.0.1", "ip:::1"})
#: Generated credentials that authenticated lately, per address, kept through a
#: spent lockout budget so a spray doesn't cut off the users working there. Past
#: this many in the process, expired ones go first, then the address quiet
#: longest gives way.
_RECENT_AUTHENTICATED_CACHE_MAX_ENTRIES = 16384
#: Credentials that failed, per address, kept for a window so they aren't checked
#: or counted again. Past this many in the process, the oldest go first: a client
#: whose failure is pushed out has it checked and counted once more.
_FAILED_CREDENTIALS_MAX_ENTRIES = 65536
#: Each keeps the credentials that failed before it in a request it
#: authenticated, up to this many: they hold no identity to put first, so they
#: don't stop it during a lockout. A request carries at most three credentials.
_FAILED_BEFORE_MAX_ENTRIES = 4
#: Checks of a credential the lockout wouldn't check that wait, per address, for
#: one in flight to settle. Past this many, a request is answered as locked out.
_MAX_WAITING_CHECKS = 64


def _is_unguessable(credential: str) -> bool:
    """Whether a credential has the shape of one OpenRag generates, a user token or a session.

    Guessing one is hopeless, so checking it while its client is locked out
    tells an attacker nothing. The shape is all that is known: a hand-set
    ``AUTH_TOKEN`` that happens to match it counts too, whatever kind it is
    offered as.
    """
    return bool(_GENERATED_USER_TOKEN_PATTERN.fullmatch(credential) or _SESSION_TOKEN_PATTERN.fullmatch(credential))


class _Gate(NamedTuple):
    """The credentials to check, and what the failure path needs to know about them."""

    credentials: tuple[_Credential, ...]
    #: Names the credentials, so a failure isn't checked or counted again.
    fingerprint: bytes | None
    #: Answered without counting: they already failed within the window, or
    #: none was refused for certain.
    repeated: bool
    #: Some of the request's credentials were left out, never checked: one may
    #: be valid, so a failure is answered ``429``, not as a refusal.
    unchecked: bool = False


class _CheckSlot:
    """Whether a request holds one of the failures left in its address's window."""

    __slots__ = ("held",)

    def __init__(self) -> None:
        self.held = False


class _ChecksInFlight:
    """An address's checks that hold a failure left in its window, and those waiting for one."""

    __slots__ = ("running", "settled", "waiting")

    def __init__(self) -> None:
        self.running = 0
        #: In order of arrival: a failure freed goes to the first, so a
        #: request arriving as one settles doesn't take it from those waiting.
        self.waiting: deque[object] = deque()
        self.settled = asyncio.Condition()


def _credentials_fingerprint(credentials: tuple[_Credential, ...]) -> bytes:
    joined = "\0".join(f"{kind}\0{value}" for value, kind in credentials)
    return hashlib.sha256(joined.encode("utf-8")).digest()


class AuthFailureRateLimiter:
    """Count failed authentication attempts per client IP, and tell when it is locked out."""

    def __init__(self) -> None:
        self.enabled = _env_flag("RATE_LIMIT_ENABLED", True)
        self._limiter = MovingWindowRateLimiter(MemoryStorage())
        self._limit = (
            parse(os.environ.get("RATE_LIMIT_AUTH_FAILURE", os.environ.get("RATE_LIMIT_AUTH", "20/minute")))
            if self.enabled
            else None
        )
        self._lockout_limit = (
            type(self._limit)(self._limit.amount * _LOCKOUT_CHECKS_FACTOR, self._limit.multiples, self._limit.namespace)
            if self._limit is not None
            else None
        )
        self._loopback_lockout_limit = (
            type(self._limit)(
                self._limit.amount * _SHARED_LOOPBACK_CHECKS_FACTOR, self._limit.multiples, self._limit.namespace
            )
            if self._limit is not None
            else None
        )
        # One failure per credential set and window: answered without another
        # check, and without counting again. Each lasts one window from when it
        # was added, so they expire in that order.
        self._failed_credentials: OrderedDict[tuple[str, bytes], float] = OrderedDict()
        # Checks the lockout guards that are running or waiting, per address.
        self._checks: dict[str, _ChecksInFlight] = {}

    @property
    def window_seconds(self) -> int:
        return self._limit.get_expiry() if self._limit is not None else 0

    @staticmethod
    def identity(request: Request) -> str:
        client = request.client
        return f"ip:{client.host}" if client else "ip:unknown"

    @staticmethod
    def _safe_log_value(value: str, *, max_len: int = 200) -> str:
        return value.replace("\r", "\\r").replace("\n", "\\n").replace("\x00", "\\0")[:max_len]

    async def is_limited(self, request: Request) -> bool:
        if not self.enabled or self._limit is None:
            return False
        identity = self.identity(request)
        tier = "auth-failure"
        return not await self._limiter.test(self._limit, tier, identity)

    def _lockout_limit_for(self, identity: str) -> RateLimitItem | None:
        if identity in _SHARED_LOOPBACK_IDENTITIES:
            return self._loopback_lockout_limit
        return self._lockout_limit

    async def hold_check(self, request: Request, slot: _CheckSlot, *, wait: bool) -> bool:
        """Hold one of the failures left in the window for a check about to run.

        ``False`` when none is left: the address is locked out. Requests
        checked at once all find the window open before any of them fails, so
        each check holds a failure until it settles: no more run at once than
        could fail before the lockout. With ``wait``, one finding them all
        held waits for one to settle, unless too many wait already. Those
        waiting get them in order of arrival.
        """
        if slot.held or not self.enabled or self._limit is None:
            return True
        identity = self.identity(request)
        checks = self._checks.get(identity)
        if checks is None:
            checks = self._checks[identity] = _ChecksInFlight()
        # In line before taking the lock, so the entry isn't forgotten meanwhile.
        turn = object()
        checks.waiting.append(turn)
        # The cap turns away the one arriving, never one already in line.
        line_full = len(checks.waiting) > _MAX_WAITING_CHECKS
        try:
            async with checks.settled:
                try:
                    while True:
                        stats = await self._limiter.get_window_stats(self._limit, "auth-failure", identity)
                        if checks.waiting[0] is turn and checks.running < stats.remaining:
                            checks.running += 1
                            slot.held = True
                            return True
                        if stats.remaining <= 0 or not wait or line_full:
                            return False
                        await self._wait_for_a_failure(checks, stats)
                finally:
                    first = checks.waiting[0] is turn
                    checks.waiting.remove(turn)
                    if first and checks.waiting:
                        # The next in line may find a failure free now.
                        checks.settled.notify_all()
        finally:
            if turn in checks.waiting:
                # Cancelled while taking the lock: out of line, and the next
                # one in it told, as above.
                checks.waiting.remove(turn)
                await asyncio.shield(self._wake_waiting_checks(identity, checks))
            else:
                self._forget_idle_checks(identity, checks)

    async def _wait_for_a_failure(self, checks: _ChecksInFlight, stats: WindowStats) -> None:
        """Wait, holding ``checks.settled``, until a failure may have been freed."""
        assert self._limit is not None
        if stats.remaining >= self._limit.amount:
            # No failure in the window: only a check settling frees one.
            await checks.settled.wait()
            return
        # A check settling frees one, and so does the oldest failure in the
        # window expiring, at its reset time.
        with suppress(TimeoutError):
            async with asyncio.timeout(stats.reset_time - time.time()):
                await checks.settled.wait()

    async def release_check(self, request: Request, slot: _CheckSlot) -> None:
        """Give back the failure a check held, once its failure, if any, is counted."""
        if not slot.held:
            return
        slot.held = False
        identity = self.identity(request)
        checks = self._checks[identity]
        # Given back before anything can interrupt it; the waiters are woken
        # even if this request is cancelled meanwhile.
        checks.running -= 1
        await asyncio.shield(self._wake_waiting_checks(identity, checks))

    async def _wake_waiting_checks(self, identity: str, checks: _ChecksInFlight) -> None:
        async with checks.settled:
            checks.settled.notify_all()
        self._forget_idle_checks(identity, checks)

    def _forget_idle_checks(self, identity: str, checks: _ChecksInFlight) -> None:
        if checks.running == 0 and not checks.waiting and self._checks.get(identity) is checks:
            del self._checks[identity]

    async def checks_exhausted(self, request: Request) -> bool:
        """Whether the failures past the limit have piled up too, so nothing is checked any more."""
        identity = self.identity(request)
        lockout_limit = self._lockout_limit_for(identity)
        if not self.enabled or lockout_limit is None:
            return False
        return not await self._limiter.test(lockout_limit, "auth-lockout", identity)

    def credential_failed(self, request: Request, fingerprint: bytes) -> bool:
        """Whether these credentials already failed from this address within the window."""
        if not self.enabled or self._limit is None:
            return False
        failed = self._failed_credentials
        now = time.monotonic()
        while failed and next(iter(failed.values())) <= now:
            failed.popitem(last=False)
        return (self.identity(request), fingerprint) in failed

    async def limited_response(self, request: Request) -> JSONResponse:
        identity = self.identity(request)
        return await self._limited_response(request, identity)

    async def record_failure(self, request: Request, fingerprint: bytes | None = None) -> JSONResponse | None:
        """Count a failure; past the limit, the ``429`` to send.

        ``fingerprint`` names the credentials that failed, so they aren't
        checked or counted again within the window.
        """
        identity = self.identity(request)
        lockout_limit = self._lockout_limit_for(identity)
        if not self.enabled or self._limit is None or lockout_limit is None:
            return None
        tier = "auth-failure"
        if fingerprint is not None:
            if self.credential_failed(request, fingerprint):
                # Counted already, by a request checked alongside this one.
                if await self._limiter.test(self._limit, tier, identity):
                    return None
                return await self._limited_response(request, identity)
            self._failed_credentials[(identity, fingerprint)] = time.monotonic() + self.window_seconds
            while len(self._failed_credentials) > _FAILED_CREDENTIALS_MAX_ENTRIES:
                self._failed_credentials.popitem(last=False)
        allowed = await self._limiter.hit(self._limit, tier, identity)
        if allowed:
            return None
        # Past the limit, a failure counts towards the lockout's own bucket:
        # an address that keeps failing with many different generated-looking
        # credentials ends up with only its recent successes checked.
        await self._limiter.hit(lockout_limit, "auth-lockout", identity)
        return await self._limited_response(request, identity)

    async def _limited_response(self, request: Request, identity: str) -> JSONResponse:
        assert self._limit is not None
        tier = "auth-failure"
        # The failure window alone: once it reopens, credentials are checked
        # again whatever the lockout's own bucket holds.
        stats = await self._limiter.get_window_stats(self._limit, tier, identity)
        log = logger.bind(
            path=self._safe_log_value(str(request.scope["path"])),
            identity=self._safe_log_value(identity),
        )
        if stats.remaining > 0:
            # Not locked out: the failures left are all held by checks running,
            # with too many waiting for them, or the window reopened after a
            # credential was left out. Either settles in moments.
            retry_after = 1
            log.warning("Auth failure check deferred, retry shortly")
        else:
            retry_after = max(1, int(stats.reset_time - time.time()))
            log.warning("Auth failure rate limit exceeded")
        return JSONResponse(
            status_code=429,
            content={"detail": "Rate limit exceeded. Please retry later.", "extra": {}},
            headers={"Retry-After": str(retry_after)},
        )


class AuthMiddleware(BaseHTTPMiddleware):
    """FastAPI middleware enforcing authentication for both token and oidc modes.

    Constructor takes a ``get_auth_service`` callable so tests can inject a
    fake service and the live app can resolve the request-time container.
    An optional :class:`AuthBypassConfig` overrides which paths bypass
    the auth check; the default matches the legacy hardcoded sets.
    """

    def __init__(
        self,
        app,
        *,
        get_auth_service: Callable[[Request], Any],
        bypass_config: AuthBypassConfig | None = None,
    ):
        super().__init__(app)
        self._get_auth_service = get_auth_service
        self._bypass_config = bypass_config or AuthBypassConfig()
        self._auth_failure_limiter = AuthFailureRateLimiter()
        self._credential_locks: dict[tuple[str, bytes], tuple[asyncio.Lock, int]] = {}
        # Address → credential → pass, both in order of their last success.
        self._recently_authenticated: OrderedDict[str, OrderedDict[_CredentialKey, _Pass]] = OrderedDict()
        # Every pass in order of its last success: as all last as long, the
        # order they expire in.
        self._passes_by_age: OrderedDict[tuple[str, _CredentialKey], None] = OrderedDict()
        # A bucket can fill near the end of one window: keep the last success
        # through the rest of the lockout too.
        self._recently_authenticated_ttl = 2 * self._auth_failure_limiter.window_seconds

    @property
    def _recently_authenticated_count(self) -> int:
        return len(self._passes_by_age)

    async def _auth_failure(
        self, request: Request, *, status_code: int, detail: str, fingerprint: bytes | None = None
    ) -> JSONResponse:
        limited = await self._auth_failure_limiter.record_failure(request, fingerprint)
        if limited is not None:
            return limited
        return JSONResponse(status_code=status_code, content={"detail": detail})

    def _credential_key(self, credential: _Credential) -> _CredentialKey:
        value, kind = credential
        return self._token_fingerprint(value), kind

    def _recent_pass(self, identity: str, credential: _Credential) -> _Pass | None:
        entries = self._recently_authenticated.get(identity)
        if entries is None:
            return None
        key = self._credential_key(credential)
        held = entries.get(key)
        if held is None:
            return None
        if held.expires_at <= time.monotonic():
            self._forget_authenticated(identity, key)
            return None
        return held

    def _kept_in(
        self, identity: str, credentials: tuple[_Credential, ...]
    ) -> tuple[list[_Credential], set[_CredentialKey]]:
        """The credentials of a request kept for its address, and those that failed before them."""
        kept: list[_Credential] = []
        failed_before: set[_CredentialKey] = set()
        for credential in credentials:
            held = self._recent_pass(identity, credential)
            if held is not None:
                kept.append(credential)
                failed_before.update(held.failed_before)
        return kept, failed_before

    def _forget_authenticated(self, identity: str, key: _CredentialKey) -> None:
        entries = self._recently_authenticated.get(identity)
        if entries is None or entries.pop(key, None) is None:
            return
        del self._passes_by_age[(identity, key)]
        if not entries:
            del self._recently_authenticated[identity]

    def _forget_expired_passes(self, now: float) -> None:
        while self._passes_by_age:
            identity, key = next(iter(self._passes_by_age))
            if self._recently_authenticated[identity][key].expires_at > now:
                return
            self._forget_authenticated(identity, key)

    def _note_failure(self, identity: str, credential: _Credential) -> None:
        """A credential that failed loses its pass. Nothing else is kept for it."""
        self._forget_authenticated(identity, self._credential_key(credential))

    def _note_success(self, identity: str, credential: _Credential, failed_before: list[_Credential]) -> None:
        """Keep a generated credential that authenticated, refreshing it, with those that failed before it.

        Those failed in the same request, from the same client: for as long as it
        is kept, a lockout passes over those it would not check, and, once its
        budget is spent, the generated ones too.
        """
        if self._recently_authenticated_ttl <= 0:
            return  # The limiter is off: there is no lockout to get through.
        key = self._credential_key(credential)
        if not _is_unguessable(credential[0]):
            self._forget_authenticated(identity, key)
            return
        now = time.monotonic()
        self._forget_expired_passes(now)
        cache = self._recently_authenticated
        entries = cache.setdefault(identity, OrderedDict())
        held = entries.get(key)
        earlier = held.failed_before if held is not None else ()
        # The latest last, a credential that fails again included. The same
        # secret tried as another kind holds no identity of its own: it is
        # passed over anyway.
        latest = tuple(dict.fromkeys(self._credential_key(each) for each in failed_before if each[0] != credential[0]))
        failed = (*(each for each in earlier if each not in latest), *latest)
        entries[key] = _Pass(now + self._recently_authenticated_ttl, failed[-_FAILED_BEFORE_MAX_ENTRIES:])
        entries.move_to_end(key)
        cache.move_to_end(identity)
        self._passes_by_age[(identity, key)] = None
        self._passes_by_age.move_to_end((identity, key))
        # Past the cap, with none expired, the address quiet longest gives way
        # first: one whose users are active keeps moving to the end.
        while len(self._passes_by_age) > _RECENT_AUTHENTICATED_CACHE_MAX_ENTRIES:
            quiet_identity, quiet = next(iter(cache.items()))
            self._forget_authenticated(quiet_identity, next(iter(quiet)))

    def _lockout_checkable(
        self, credentials: tuple[_Credential, ...], failed_before: set[_CredentialKey]
    ) -> tuple[_Credential, ...]:
        """The credentials a lockout still checks: the generated ones, up to the first that isn't.

        The order is the order of precedence, so a later credential that can't be
        checked only matters if every one before it fails. One that failed
        before a kept credential of the request is passed over instead.
        """
        prefix: list[_Credential] = []
        for credential in credentials:
            if _is_unguessable(credential[0]):
                prefix.append(credential)
            elif self._credential_key(credential) not in failed_before:
                break
        return tuple(prefix)

    async def _gate(
        self,
        request: Request,
        credentials: tuple[_Credential, ...],
        *,
        locked_out: bool,
        page: bool,
        path: str,
    ) -> _Gate | Response:
        """Which credentials to check, or the answer to send without checking any.

        Credentials that already failed together from the address within the
        window are answered without another check, and without counting again
        (the set is remembered, not each credential in it): a client
        retrying a stale token spends one failure per window, and can't keep
        its address locked out on its own.

        A locked-out address still has the credentials OpenRag generates
        checked: guessing one is hopeless, so the answer tells an attacker
        nothing, and a valid one keeps working. They are checked in order up to
        the first one that isn't generated, a hand-set AUTH_TOKEN above all:
        that one waits for the window, and the request fails if all those
        before it do, unless it failed before a kept credential of the request,
        in a request that credential authenticated: it is passed over.

        Once failures past the limit pile up anyway, from many different
        credentials, only the leading ones that authenticated from the address
        lately are checked until they expire, so the users working there carry
        on. A page asks for a login when it carries no credential or its
        credentials already failed: that is how a user behind the address gets
        a new session. One it can't check, or that isn't kept once the budget
        is spent, gets `429` like any request.
        """
        limiter = self._auth_failure_limiter
        if not credentials and locked_out:
            return _login_redirect(request, path) if page else await limiter.limited_response(request)
        identity = limiter.identity(request)
        kept: list[_Credential] = []
        failed_before: set[_CredentialKey] = set()
        if locked_out:
            kept, failed_before = self._kept_in(identity, credentials)
        checked = self._lockout_checkable(credentials, failed_before) if locked_out else credentials
        gate = _Gate(checked, _credentials_fingerprint(checked), repeated=False)
        # The whole request failing within the window covers those the lockout
        # narrows it to: each of them was checked and refused.
        if limiter.credential_failed(request, _credentials_fingerprint(credentials)) or (
            checked and checked != credentials and limiter.credential_failed(request, gate.fingerprint)
        ):
            return gate._replace(repeated=True)
        if locked_out and await limiter.checks_exhausted(request):
            # In order of precedence: one that can't be checked stops the run,
            # or a later credential could authenticate past it. Unless it holds
            # no identity to put first: the same secret as one kept, tried as
            # another kind, or one that failed before a kept one.
            kept_values = {value for value, _kind in kept}
            leading: list[_Credential] = []
            stopped_at: _Credential | None = None
            for credential in credentials:
                if credential in kept:
                    leading.append(credential)
                elif credential[0] not in kept_values and self._credential_key(credential) not in failed_before:
                    stopped_at = credential
                    break
            recent = tuple(leading)
            if not recent:
                if stopped_at is not None:
                    # A kept credential that failed here a moment ago, with one
                    # never checked behind it: answered as a repeat, so a page
                    # asks for a login again.
                    repeat = _Gate((stopped_at,), _credentials_fingerprint((stopped_at,)), repeated=True)
                    if limiter.credential_failed(request, repeat.fingerprint):
                        return repeat
                return await limiter.limited_response(request)
            # Named as the lockout's check names the request when every
            # credential left out holds no identity, so the same request finds
            # it again. Otherwise named by those checked: one that never was is
            # checked once the lockout ends.
            fingerprint = gate.fingerprint if stopped_at is None else _credentials_fingerprint(recent)
            return _Gate(recent, fingerprint, repeated=False)
        if credentials and not checked:
            return await limiter.limited_response(request)
        return gate

    async def _failure(
        self,
        request: Request,
        path: str,
        gate: _Gate,
        *,
        locked_out: bool,
        page: bool,
        status_code: int,
        detail: str,
    ) -> Response:
        """The answer when no credential authenticated the request, counting the failure."""
        limiter = self._auth_failure_limiter
        if page:
            return await self._page_failure(request, path, gate)
        if gate.repeated:
            if locked_out:
                return await limiter.limited_response(request)
            return JSONResponse(status_code=status_code, content={"detail": detail})
        if gate.unchecked:
            # The window may have reopened meanwhile, but a credential was never
            # checked: a refusal would make its client drop it (the Admin UI
            # does on a 401), so the failure counts and the answer is a 429.
            limited = await limiter.record_failure(request, gate.fingerprint)
            return limited if limited is not None else await limiter.limited_response(request)
        return await self._auth_failure(request, status_code=status_code, detail=detail, fingerprint=gate.fingerprint)

    async def _page_failure(self, request: Request, path: str, gate: _Gate) -> Response:
        """The answer to a page whose credentials failed: a login.

        The failure counts as on an API route, or a page would answer checks
        without limit; a reload with the same credentials isn't counted again.
        Past the limit, the credentials checked were generated
        ones (the lockout checks nothing else), so the login page tells nothing
        about them: that is how a user whose session expired signs in again.
        """
        if not gate.repeated and gate.credentials:
            await self._auth_failure_limiter.record_failure(request, gate.fingerprint)
        return _login_redirect(request, path)

    @staticmethod
    def _request_token(request: Request, path: str) -> str | None:
        if path.startswith("/static"):
            return getattr(request.state, "original_token", None)
        auth = request.headers.get("authorization", "")
        if auth and auth.lower().startswith("bearer "):
            return auth.split(" ", 1)[1]
        return None

    @staticmethod
    def _token_fingerprint(token: str) -> bytes:
        return hashlib.sha256(token.encode("utf-8")).digest()

    @asynccontextmanager
    async def _lock_credentials(self, keys: list[tuple[str, bytes]]) -> AsyncIterator[None]:
        entries: list[tuple[tuple[str, bytes], asyncio.Lock]] = []
        acquired: list[asyncio.Lock] = []
        try:
            for key in keys:
                current = self._credential_locks.get(key)
                lock, references = current if current is not None else (asyncio.Lock(), 0)
                self._credential_locks[key] = (lock, references + 1)
                entries.append((key, lock))

            for _, lock in entries:
                await lock.acquire()
                acquired.append(lock)
            yield
        finally:
            for lock in reversed(acquired):
                lock.release()
            for key, lock in entries:
                current = self._credential_locks.get(key)
                if current is None or current[0] is not lock:
                    continue
                if current[1] == 1:
                    del self._credential_locks[key]
                else:
                    self._credential_locks[key] = (lock, current[1] - 1)

    def _resolve_auth_service(self, request: Request) -> tuple[Any, JSONResponse | None]:
        """Resolve the auth service, or the response to send when it is unavailable.

        The resolver goes through `di.providers.get_container`, which raises
        `HTTPException(503)` on a degraded boot. Middleware runs outside the
        router, so FastAPI's exception handlers never see this — uncaught it
        becomes a 500 `[UNEXPECTED_ERROR]`, the opposite of the "serving degraded
        (503)" the boot guard logged (#937). Every call site that is not already
        inside its own ``except`` must go through here.

        The resolver's own status, detail and headers are relayed rather than
        flattened to 503, so a future resolver reporting something else — or
        attaching ``Retry-After`` — is not masked.
        """
        # The routed path is percent-decoded, so `%0A` arrives as a newline and
        # would forge a line in the text log format.
        path = AuthFailureRateLimiter._safe_log_value(request.scope["path"])
        try:
            return self._get_auth_service(request), None
        except HTTPException as exc:
            logger.warning("Auth service unavailable", reason="service_unavailable", status=exc.status_code, path=path)
            return None, JSONResponse(
                status_code=exc.status_code,
                content={"detail": exc.detail or "Service unavailable"},
                headers=exc.headers,
            )
        except RuntimeError:
            logger.warning("Auth service unavailable", reason="service_unavailable", status=503, path=path)
            return None, JSONResponse(status_code=503, content={"detail": "Service unavailable"})

    async def _authenticate_oidc_session(
        self, auth_service: Any, token: str, enc_key: str
    ) -> tuple[_Authenticated | None, bool]:
        """``(user, session)``, or ``None`` when the session doesn't authenticate the request.

        Paired with whether it was refused for certain: not when a session
        whose refresh failed couldn't be revoked, so it may still be live.
        """
        session = await auth_service.get_oidc_session_by_token_for_request(token)
        needs_refresh = session is not None and auth_service.oidc_session_needs_refresh(session)
        if session is not None and not needs_refresh:
            user = await auth_service.get_user_for_request(session["user_id"])
            # A session with no refresh token can expire while the user lookup runs.
            if not session.get("refresh_token_encrypted"):
                needs_refresh = auth_service.oidc_session_needs_refresh(session)
            if user is not None and not needs_refresh:
                return (user, session), True

        if session is not None and needs_refresh:
            observed_session = session
            # Rotation is per session, independent of IP or transport. Read
            # again under the lock so we act on the latest stored tokens.
            async with self._lock_credentials([("oidc-session", self._token_fingerprint(token))]):
                session = await auth_service.get_oidc_session_by_token_for_request(token)
                if session is not None:
                    if not auth_service.oidc_session_was_refreshed_since(observed_session, session):
                        session_id = session["id"]
                        session = await auth_service.refresh_session_if_needed(session=session, enc_key=enc_key)
                        if session is None:
                            try:
                                await auth_service.revoke_oidc_session_by_id_for_request(session_id)
                            except Exception as exc:
                                logger.bind(error=str(exc)).warning("Failed to revoke invalid OIDC session")
                                return None, False
                if session is None:
                    return None, True
                user = await auth_service.get_user_for_request(session["user_id"])
                if user is not None:
                    return (user, session), True
                return None, True

        return None, True

    async def _check_api_credential(
        self, auth_service: Any, enc_key: str, credential: _Credential
    ) -> tuple[_Authenticated | None, bool]:
        token, kind = credential
        if kind == "session":
            return await self._authenticate_oidc_session(auth_service, token, enc_key)
        user = await auth_service.get_user_by_token_for_request(token)
        return ((user, None) if user is not None else None), True

    async def _check_page_credential(self, request: Request, credential: _Credential) -> tuple[bool | None, bool]:
        value, kind = credential
        # Never let a lookup failure (e.g. a degraded boot where the container's
        # pool was never opened) surface as a 500 on a plain page load: treat it
        # as no credential and send the browser through /auth/login.
        try:
            auth_service = self._get_auth_service(request)
            if kind == "session":
                found = await auth_service.get_oidc_session_by_token_for_request(value)
            else:
                found = await auth_service.get_user_by_token_for_request(value)
        except Exception as e:
            message = (
                "OIDC session check failed on chainlit bypass; redirecting to login"
                if kind == "session"
                else "Chainlit token handoff check failed; redirecting to login"
            )
            logger.bind(error=str(e)).warning(message)
            return None, False
        return (True if found is not None else None), True

    async def _check(
        self,
        request: Request,
        credentials: tuple[_Credential, ...],
        gate: _Gate,
        *,
        locked_out: bool,
        check: Callable[[_Credential], Awaitable[tuple[Any, bool]]],
        slot: _CheckSlot,
    ) -> tuple[Any, _Gate, bool]:
        """Check the gate's credentials in order, for the first result that authenticates.

        Returns it, or ``None`` with the gate the failure counts under; then
        whether the address is still locked out. ``check`` gives a credential's
        result, or ``None`` and whether it was refused for certain. One that
        wasn't, a lookup that failed or a session that couldn't be revoked, is
        neither kept nor passed over later, and the failure is named by those
        refused: a retry checks it again without counting them again. During a
        lockout it stops the run, as one that can't be checked does: it may
        still be valid, so nothing after it authenticates the request.

        When the window reopens while the lockout narrowed the request, the
        credentials it left out are checked too, as they would be now, if one
        of the failures left can be held for them without waiting. A request
        with a credential never checked, which only a lockout leaves out, fails
        as ``unchecked``: that one may be valid.
        """
        limiter = self._auth_failure_limiter
        identity = limiter.identity(request)
        refused: list[_Credential] = []
        tried: set[_Credential] = set()
        unsettled = False
        pending = gate.credentials
        while pending:
            for credential in pending:
                tried.add(credential)
                result, settled = await check(credential)
                if result is not None:
                    self._note_success(identity, credential, refused)
                    return result, gate, locked_out
                if settled:
                    self._note_failure(identity, credential)
                    refused.append(credential)
                else:
                    unsettled = True
                    if locked_out:
                        break
            pending = tuple(credential for credential in credentials if credential not in gate.credentials)
            if locked_out and not unsettled and pending and await self._may_check_left_out(request, pending, slot):
                locked_out = False
                gate = _Gate(credentials, _credentials_fingerprint(credentials), repeated=False)
            else:
                pending = ()
        if unsettled:
            if not refused:
                return None, gate._replace(credentials=(), repeated=True), locked_out
            gate = _Gate(tuple(refused), _credentials_fingerprint(tuple(refused)), repeated=False)
        unchecked = any(credential not in tried for credential in credentials)
        return None, gate._replace(unchecked=unchecked), locked_out

    async def _may_check_left_out(self, request: Request, pending: tuple[_Credential, ...], slot: _CheckSlot) -> bool:
        """Whether the credentials a lockout left out may be checked now that the window may have reopened.

        Generated ones hold nothing, as in :meth:`_locked_out`: the window being
        open is enough. Any other takes a failure left, without waiting.
        """
        limiter = self._auth_failure_limiter
        if all(_is_unguessable(value) for value, _kind in pending):
            return not await limiter.is_limited(request)
        return await limiter.hold_check(request, slot, wait=False)

    async def _locked_out(self, request: Request, credentials: tuple[_Credential, ...], slot: _CheckSlot) -> bool:
        """Whether the address is locked out for this request.

        A request with a credential the lockout wouldn't check holds one of the
        failures left in the window, waiting for one if all are held: requests
        sent at once don't all find the window open. Generated credentials are
        checked during the lockout anyway, so those alone hold nothing, and
        credentials that failed together are answered without a check.
        """
        limiter = self._auth_failure_limiter
        if all(_is_unguessable(value) for value, _kind in credentials) or limiter.credential_failed(
            request, _credentials_fingerprint(credentials)
        ):
            return await limiter.is_limited(request)
        return not await limiter.hold_check(request, slot, wait=True)

    async def _check_chainlit_page(self, request: Request, path: str) -> Response | None:
        """``None`` when a Chainlit page load may go through, else the answer to send.

        The session cookie and the Chainlit handoff cookie (a Bearer token) go
        through the same lockout and failure counting as any other page.
        """
        limiter = self._auth_failure_limiter
        credentials = tuple(
            (value, kind)
            for value, kind in (
                (request.cookies.get(SESSION_COOKIE_NAME), "session"),
                (request.cookies.get(CHAINLIT_TOKEN_COOKIE_NAME), "token"),
            )
            if value
        )
        slot = _CheckSlot()
        try:
            locked_out = await self._locked_out(request, credentials, slot)
            gate = await self._gate(request, credentials, locked_out=locked_out, page=True, path=path)
            if isinstance(gate, Response):
                return gate

            if not gate.repeated:
                valid, gate, locked_out = await self._check(
                    request,
                    credentials,
                    gate,
                    locked_out=locked_out,
                    check=partial(self._check_page_credential, request),
                    slot=slot,
                )
                if valid is not None:
                    return None
            return await self._failure(
                request, path, gate, locked_out=locked_out, page=True, status_code=401, detail="Unauthenticated"
            )
        finally:
            await limiter.release_check(request, slot)

    async def _authenticate_request(
        self,
        request: Request,
        *,
        path: str,
        auth_mode: str,
        oidc_gated: bool,
        enc_key: str,
        token: str | None,
        cookie_token: str | None,
    ) -> tuple[Any, Any, Any] | Response:
        limiter = self._auth_failure_limiter
        candidates: tuple[tuple[str | None, _CredentialKind], ...] = (
            (cookie_token, "session"),
            (token if auth_mode == "oidc" else None, "session"),
            (token, "token"),
        )
        credentials = tuple(
            dict.fromkeys(
                (value, kind) for value, kind in candidates if value is not None and (value or kind == "token")
            )
        )
        page = oidc_gated or (auth_mode == "oidc" and is_ui_path(path, bypass_config=self._bypass_config))
        slot = _CheckSlot()
        try:
            locked_out = await self._locked_out(request, credentials, slot)
            gate = await self._gate(request, credentials, locked_out=locked_out, page=page, path=path)
            if isinstance(gate, Response):
                return gate

            if not gate.repeated:
                auth_service, unavailable = self._resolve_auth_service(request)
                if unavailable is not None:
                    return unavailable
                result, gate, locked_out = await self._check(
                    request,
                    credentials,
                    gate,
                    locked_out=locked_out,
                    check=partial(self._check_api_credential, auth_service, enc_key),
                    slot=slot,
                )
                if result is not None:
                    user, session = result
                    return user, session, auth_service
            if auth_mode == "token":
                # The API's existing token-mode contract is a 403 with this detail.
                status_code, detail = 403, "Invalid token" if token is not None else "Missing token"
            else:
                status_code, detail = 401, "Unauthenticated"
            return await self._failure(
                request, path, gate, locked_out=locked_out, page=page, status_code=status_code, detail=detail
            )
        finally:
            await limiter.release_check(request, slot)

    async def dispatch(self, request: Request, call_next):
        # Read env lazily so tests can flip AUTH_MODE per-test.
        auth_mode = os.getenv("AUTH_MODE", "token").strip().lower()
        auth_token = os.getenv("AUTH_TOKEN")
        enc_key = os.getenv("OIDC_TOKEN_ENCRYPTION_KEY") or ""

        # --- Dev mode: AUTH_MODE=token + AUTH_TOKEN unset → user 1 bypass.
        #     This disables authentication entirely (every request becomes the
        #     admin user), so it is gated behind an explicit ALLOW_NO_AUTH=true
        #     opt-in. Without that flag, an unset AUTH_TOKEN does not grant
        #     access: requests fall through to normal Bearer auth and
        #     unauthenticated callers get 401.
        if auth_mode == "token" and auth_token is None and _allow_no_auth():
            logger.warning(
                "ALLOW_NO_AUTH=true and AUTH_TOKEN is unset: authentication is DISABLED — "
                "every request is treated as admin user 1. Never use this in production."
            )
            # Resolved before the bypass list, so on a degraded boot an unguarded
            # call here would 500 every path, /health_check and /ready included.
            auth_service, unavailable = self._resolve_auth_service(request)
            if unavailable is not None:
                return unavailable
            user = await auth_service.get_user_for_request(DEFAULT_ADMIN_USER_ID)
            user_partitions = await auth_service.list_user_partitions_for_request(DEFAULT_ADMIN_USER_ID)
            request.state.user = user
            request.state.user_partitions = user_partitions
            request.state.oidc_session = None
            return await call_next(request)

        # --- Bypass list (docs, health, /auth/* callbacks, chainlit).
        # Decisions below key on ``scope["path"]``, the path the router
        # dispatches on. ``request.url.path`` is parsed back out of a URL rebuilt
        # from the Host header, so it is not guaranteed to be the same string.
        path = request.scope["path"]

        # In oidc mode the interactive API docs are gated behind login rather
        # than served anonymously: they expose the full route + schema surface,
        # and an authenticated browser session still reaches them after the IdP
        # redirect. In token mode they stay public — a browser has no login flow
        # to bounce through — preserving the legacy bypass contract. ``oidc_gated``
        # therefore suppresses the bypass for these paths only when AUTH_MODE=oidc,
        # so they fall through to the normal auth + UI-redirect path below.
        oidc_gated = auth_mode == "oidc" and path in self._bypass_config.oidc_gated_paths

        if not oidc_gated and is_bypass_path(path, bypass_config=self._bypass_config):
            # Special case: browser HTML page-loads on /chainlit/* without an
            # active session can't be served usefully — Chainlit configures no
            # in-app auth provider when headerAuth is used, so the SPA shows
            # a dead-end "Login to access the app" screen with no actionable
            # button. Redirect those to /auth/login so the OIDC flow takes
            # over. API/asset/WebSocket requests (Accept != text/html) keep
            # the bypass so Chainlit's own headerAuth callback can validate.
            if (
                auth_mode == "oidc"
                and path.startswith("/chainlit")
                and "text/html" in request.headers.get("accept", "").lower()
                and not request.headers.get("authorization", "").lower().startswith("bearer ")
            ):
                if await _is_chat_logout_pending(request, self._get_auth_service):
                    return _idp_logout_redirect()
                refused = await self._check_chainlit_page(request, path)
                if refused is not None:
                    return refused
            return await call_next(request)

        result = await self._authenticate_request(
            request,
            path=path,
            auth_mode=auth_mode,
            oidc_gated=oidc_gated,
            enc_key=enc_key,
            token=self._request_token(request, path),
            cookie_token=request.cookies.get(SESSION_COOKIE_NAME) if auth_mode == "oidc" else None,
        )

        if isinstance(result, Response):
            return result
        user, session, auth_service = result
        request.state.user = user
        request.state.user_partitions = await auth_service.list_user_partitions_for_request(user["id"])
        request.state.oidc_session = session  # None when authenticated via Bearer
        return await call_next(request)


__all__ = [
    "AuthMiddleware",
    "SESSION_COOKIE_NAME",
    "is_bypass_path",
    "is_ui_path",
]
