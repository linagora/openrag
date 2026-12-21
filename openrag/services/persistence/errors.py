"""Translate the Postgres driver's transport errors into ours (the adapter audit, #1574).

``classify_failure`` lives in ``core`` and never imports asyncpg, so the
repositories translate: a server that can't be reached, or dropped the session,
becomes :class:`PostgresUnavailableError` (a dependency outage); a transaction
Postgres rolled back for a conflict (serialization failure, deadlock, lock not
available, statement timeout, the client's ``command_timeout``) becomes
:class:`PostgresError` (transient). Both
keep the driver's error as ``__cause__``, and name only its class in their own
message: an API error body carries that message, and the driver's text can name
the server's address.

Every other error goes through unchanged: a constraint violation or bad data is
not transient, and callers that catch a specific asyncpg error (a unique
violation, a check violation) keep catching it.
"""

from __future__ import annotations

import errno
import functools
import inspect
import socket
from collections.abc import Callable
from typing import Any

import asyncpg
from core.utils.exceptions import PostgresError, PostgresUnavailableError
from core.utils.failure_kind import NETWORK_ERRNOS

_UNAVAILABLE: tuple[type[BaseException], ...] = (
    asyncpg.exceptions.PostgresConnectionError,  # SQLSTATE class 08, a dropped session included
    asyncpg.exceptions.CannotConnectNowError,  # 57P03: starting up or shutting down
    asyncpg.exceptions.AdminShutdownError,  # 57P01
    asyncpg.exceptions.CrashShutdownError,  # 57P02
    asyncpg.exceptions.TooManyConnectionsError,  # 53300
    ConnectionError,  # refused, reset, aborted: the socket itself
    socket.gaierror,  # a host name that does not resolve
)

_TRANSIENT: tuple[type[BaseException], ...] = (
    asyncpg.exceptions.TransactionRollbackError,  # 40001 serialization, 40P01 deadlock
    asyncpg.exceptions.LockNotAvailableError,  # 55P03
    asyncpg.exceptions.QueryCanceledError,  # 57014: statement_timeout
)


def _connection_attempt_refused(exc: BaseException) -> bool:
    """A connection asyncpg tried to open, refused on every address of its host.

    asyncio raises ``OSError("Multiple exceptions: ...")`` then, with no
    ``errno`` and no cause, when the addresses' errors differ (a host resolving
    to both ``::1`` and ``127.0.0.1``). Told apart by where it was raised, inside
    asyncpg's connect, not by its message; an ``OSError`` with an ``errno`` (a
    file asyncpg reads, say) is not this.
    """
    if type(exc) is not OSError or exc.errno is not None:
        return False
    tb = exc.__traceback__
    while tb is not None:
        if "asyncpg/connect_utils" in tb.tb_frame.f_code.co_filename.replace("\\", "/"):
            return True
        tb = tb.tb_next
    return False


def _command_timeout(exc: BaseException) -> bool:
    """asyncpg's ``command_timeout`` (or a call's ``timeout=``): a ``TimeoutError`` its protocol raised.

    The server's ``statement_timeout`` is ``QueryCanceledError``, already
    transient; this is the client's own limit on the same wait. Told apart by
    where it was raised, not by its class: a pool acquire's timeout and any
    ``wait_for`` of ours raise the same ``TimeoutError``, from asyncio.
    """
    if not isinstance(exc, TimeoutError):
        return False
    tb = exc.__traceback__
    if tb is None:
        return False
    while tb.tb_next is not None:
        tb = tb.tb_next
    return "asyncpg/protocol/" in tb.tb_frame.f_code.co_filename.replace("\\", "/")


def _closed_session(exc: BaseException | None) -> bool:
    return isinstance(exc, asyncpg.InterfaceError) and str(exc).endswith(
        ("connection is closed", "connection has been released back to the pool")
    )


def session_closed(connection: asyncpg.Connection) -> bool:
    """A disconnected pool proxy can no longer answer is_closed()."""
    try:
        return connection.is_closed()
    except asyncpg.InterfaceError as exc:
        if _closed_session(exc):
            return True
        raise


def translate_postgres_error(exc: BaseException) -> BaseException | None:
    """Our exception for a driver transport error, or ``None`` to let it through."""
    if isinstance(exc, PostgresError):
        return None
    if isinstance(exc, asyncpg.exceptions.InterfaceError):
        # A session that died inside a transaction: asyncpg raises this from
        # the transaction's exit ("the underlying connection is closed"), with
        # the connection error as its context; or with our outage, when a
        # decorated call inside the transaction translated it first.
        inner = exc.__cause__ or exc.__context__
        if isinstance(inner, (*_UNAVAILABLE, PostgresUnavailableError)):
            return PostgresUnavailableError(f"Postgres is unavailable ({type(inner).__name__})")
        # A session the server dropped while it sat idle between two commands:
        # asyncpg raises this with nothing behind it, from its closed-state
        # checks ("connection is closed", "cannot perform operation:
        # connection is closed", "cannot call ...: the underlying connection
        # is closed"). Its class is the generic one; its text is fixed, and
        # sets it apart from the other InterfaceErrors ("pool is closed", "a
        # connection is already acquired"), which are bugs, left as they are.
        # Behind it may also be a Postgres error we translated first, such as
        # a command timeout, the session then dropped before the transaction's
        # exit: still the session lost. A body that failed for anything else
        # keeps its own error, which the closed session doesn't replace.
        if _closed_session(exc) and (inner is None or _closed_session(inner) or isinstance(inner, PostgresError)):
            return PostgresUnavailableError("Postgres is unavailable (the session's connection is closed)")
        return None
    if _command_timeout(exc):
        return PostgresError("Postgres did not answer within the command timeout")
    if isinstance(exc, _UNAVAILABLE):
        return PostgresUnavailableError(f"Postgres is unavailable ({type(exc).__name__})")
    if type(exc) is OSError and exc.errno in NETWORK_ERRNOS:
        # A host or a network that can't be reached (EHOSTUNREACH,
        # ENETUNREACH...), raised as a bare OSError: the classifier's own list
        # of socket errors, so an API answer and a queue job agree. Not any
        # OSError: a full disk or a missing file is not an outage.
        return PostgresUnavailableError(f"Postgres is unavailable ({errno.errorcode.get(exc.errno, 'OSError')})")
    if _connection_attempt_refused(exc):
        return PostgresUnavailableError("Postgres is unavailable (every address refused the connection)")
    if isinstance(exc, _TRANSIENT):
        return PostgresError(f"Postgres rolled the operation back ({type(exc).__name__})")
    return None


def _translating[F: Callable[..., Any]](function: F) -> F:
    @functools.wraps(function)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return await function(*args, **kwargs)
        except Exception as exc:
            translated = translate_postgres_error(exc)
            if translated is None:
                raise
            raise translated from exc

    return wrapper  # type: ignore[return-value]


class _TranslatingContext:
    """An ``@asynccontextmanager``'s context, its entry and exit translated.

    Only what the context manager itself raises (taking a lock, opening a
    transaction, letting go of them): an error the caller's ``async with``
    body raised goes through as it is, the caller's own.
    """

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    async def __aenter__(self) -> Any:
        try:
            return await self._inner.__aenter__()
        except Exception as exc:
            translated = translate_postgres_error(exc)
            if translated is None:
                raise
            raise translated from exc

    async def __aexit__(self, exc_type: Any, exc: BaseException | None, tb: Any) -> Any:
        try:
            return await self._inner.__aexit__(exc_type, exc, tb)
        except Exception as raised:
            translated = None if raised is exc else translate_postgres_error(raised)
            if translated is None:
                raise
            raise translated from raised


def _translating_context[F: Callable[..., Any]](function: F) -> F:
    @functools.wraps(function)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        return _TranslatingContext(function(*args, **kwargs))

    return wrapper  # type: ignore[return-value]


def _is_async_context_manager(attribute: Any) -> bool:
    """A function ``@asynccontextmanager`` made: it wraps an async generator function."""
    return inspect.isfunction(attribute) and inspect.isasyncgenfunction(getattr(attribute, "__wrapped__", None))


def translates_postgres_errors[C: type](cls: C) -> C:
    """Wrap a repository's public coroutine methods with :func:`translate_postgres_error`.

    The class's own public ``async def`` methods, and its public
    ``@asynccontextmanager`` ones at their entry and exit. A private helper's
    error is translated by the public method that called it; generators are
    left as they are.
    """
    for name, attribute in list(vars(cls).items()):
        if name.startswith("_"):
            continue
        if isinstance(attribute, staticmethod) and inspect.iscoroutinefunction(attribute.__func__):
            setattr(cls, name, staticmethod(_translating(attribute.__func__)))
        elif inspect.iscoroutinefunction(attribute):
            setattr(cls, name, _translating(attribute))
        elif _is_async_context_manager(attribute):
            setattr(cls, name, _translating_context(attribute))
    return cls


__all__ = ["session_closed", "translate_postgres_error", "translates_postgres_errors"]
