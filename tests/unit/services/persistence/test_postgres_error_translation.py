"""The adapter audit (#1574): the repositories translate the driver's transport errors."""

from __future__ import annotations

import asyncio
import errno
import socket
from contextlib import asynccontextmanager

import asyncpg
import pytest
from core.utils.exceptions import PostgresError, PostgresUnavailableError
from core.utils.failure_kind import classify_failure
from services.persistence.document_repo import PgDocumentRepository
from services.persistence.errors import (
    _is_async_context_manager,
    translate_postgres_error,
    translates_postgres_errors,
)
from services.persistence.file_fence_repo import PgFileFenceRepository
from services.persistence.job_repo import PgJobRepository
from services.persistence.topic_tag_repo import PgTopicTagRepository
from services.persistence.user_repo import PgUserRepository
from services.persistence.workspace_repo import PgWorkspaceRepository


@pytest.mark.parametrize(
    ("driver_error", "expected", "code"),
    [
        (
            asyncpg.exceptions.ConnectionDoesNotExistError("connection was closed"),
            PostgresUnavailableError,
            "dependency_unavailable",
        ),
        (
            asyncpg.exceptions.CannotConnectNowError("the database system is starting up"),
            PostgresUnavailableError,
            "dependency_unavailable",
        ),
        (
            asyncpg.exceptions.AdminShutdownError("terminating connection"),
            PostgresUnavailableError,
            "dependency_unavailable",
        ),
        (
            asyncpg.exceptions.TooManyConnectionsError("too many clients"),
            PostgresUnavailableError,
            "dependency_unavailable",
        ),
        (ConnectionRefusedError(111, "Connection refused"), PostgresUnavailableError, "dependency_unavailable"),
        (socket.gaierror(-2, "Name or service not known"), PostgresUnavailableError, "dependency_unavailable"),
        # CodeRabbit on #1574: a bare OSError for a host or a network that can't be reached.
        (OSError(errno.EHOSTUNREACH, "No route to host"), PostgresUnavailableError, "dependency_unavailable"),
        (OSError(errno.ENETUNREACH, "Network is unreachable"), PostgresUnavailableError, "dependency_unavailable"),
        (asyncpg.exceptions.SerializationError("could not serialize access"), PostgresError, "transient"),
        (asyncpg.exceptions.DeadlockDetectedError("deadlock detected"), PostgresError, "transient"),
        (asyncpg.exceptions.LockNotAvailableError("could not obtain lock"), PostgresError, "transient"),
        (
            asyncpg.exceptions.QueryCanceledError("canceling statement due to statement timeout"),
            PostgresError,
            "transient",
        ),
    ],
)
def test_transport_errors_become_ours_and_classify(driver_error, expected, code):
    translated = translate_postgres_error(driver_error)
    assert type(translated) is expected
    try:
        raise translated from driver_error
    except PostgresError as raised:
        assert raised.__cause__ is driver_error
        assert classify_failure(raised).error_code == code


def test_our_message_names_the_drivers_error_class_and_not_its_text():
    """The message reaches an API error body, and the driver's text can name the server's address."""
    refused = ConnectionRefusedError(111, "Connect call failed ('10.0.0.5', 5432)")

    translated = translate_postgres_error(refused)

    assert "10.0.0.5" not in str(translated)
    assert "ConnectionRefusedError" in str(translated)
    assert translated.__class__ is PostgresUnavailableError


def test_a_session_that_died_inside_a_transaction_is_unavailable():
    """asyncpg raises InterfaceError from the transaction's exit, the connection error as its context."""
    try:
        try:
            raise asyncpg.exceptions.ConnectionDoesNotExistError("connection was closed in the middle of operation")
        except asyncpg.exceptions.PostgresConnectionError:
            raise asyncpg.exceptions.InterfaceError("cannot call Transaction.__aexit__(): the connection is closed")
    except asyncpg.exceptions.InterfaceError as error:
        assert type(translate_postgres_error(error)) is PostgresUnavailableError
    # Without a connection error behind it, an InterfaceError is a bug, left as it is.
    assert translate_postgres_error(asyncpg.exceptions.InterfaceError("another operation is in progress")) is None


def test_a_transaction_exit_after_an_outage_already_translated_is_unavailable():
    """Review of #1574: a decorated call inside the transaction translated the dropped session first."""
    try:
        try:
            raise PostgresUnavailableError("Postgres is unavailable (ConnectionDoesNotExistError)")
        except PostgresUnavailableError:
            raise asyncpg.exceptions.InterfaceError("cannot call Transaction.__aexit__(): the connection is closed")
    except asyncpg.exceptions.InterfaceError as error:
        assert type(translate_postgres_error(error)) is PostgresUnavailableError


async def test_a_timeout_of_our_own_is_not_a_command_timeout():
    """Only a TimeoutError asyncpg's protocol raised is its ``command_timeout``; ours, and a pool's, go through."""
    with pytest.raises(TimeoutError) as raised:
        await asyncio.wait_for(asyncio.sleep(1), timeout=0.01)
    assert translate_postgres_error(raised.value) is None
    assert translate_postgres_error(TimeoutError()) is None


@pytest.mark.parametrize(
    "driver_error",
    [
        asyncpg.exceptions.UniqueViolationError("duplicate key"),
        asyncpg.exceptions.CheckViolationError("violates check constraint"),
        asyncpg.exceptions.CharacterNotInRepertoireError("invalid byte sequence"),
        FileNotFoundError(2, "No such file"),
        PostgresUnavailableError("already ours"),
        ValueError("a bug"),
    ],
)
def test_everything_else_goes_through_unchanged(driver_error):
    assert translate_postgres_error(driver_error) is None


async def test_the_decorator_wraps_public_coroutines_only():
    @translates_postgres_errors
    class Repository:
        async def read(self):
            raise asyncpg.exceptions.ConnectionDoesNotExistError("connection was closed")

        async def write(self):
            raise asyncpg.exceptions.UniqueViolationError("duplicate key")

        async def _helper(self):
            raise asyncpg.exceptions.ConnectionDoesNotExistError("left to its caller")

    with pytest.raises(PostgresUnavailableError) as raised:
        await Repository().read()
    assert isinstance(raised.value.__cause__, asyncpg.exceptions.ConnectionDoesNotExistError)
    with pytest.raises(asyncpg.exceptions.UniqueViolationError):
        await Repository().write()
    with pytest.raises(asyncpg.exceptions.ConnectionDoesNotExistError):
        await Repository()._helper()


async def test_the_decorator_translates_a_context_managers_entry_and_exit():
    """``cleanup_session``, ``task_list_snapshot``: a driver error taking or letting go of their locks (review of #1574)."""

    @translates_postgres_errors
    class Repository:
        @asynccontextmanager
        async def enter_fails(self):
            raise ConnectionResetError("dropped while taking the lock")
            yield

        @asynccontextmanager
        async def exit_fails(self):
            yield "session"
            raise asyncpg.exceptions.ConnectionDoesNotExistError("dropped while letting go")

        @asynccontextmanager
        async def fine(self):
            yield "session"

    with pytest.raises(PostgresUnavailableError) as raised:
        async with Repository().enter_fails():
            pass
    assert isinstance(raised.value.__cause__, ConnectionResetError)
    with pytest.raises(PostgresUnavailableError):
        async with Repository().exit_fails() as session:
            assert session == "session"
    # The caller's own error in the body goes through as it is.
    with pytest.raises(asyncpg.exceptions.ConnectionDoesNotExistError):
        async with Repository().fine():
            raise asyncpg.exceptions.ConnectionDoesNotExistError("the caller's")


@pytest.mark.parametrize(
    "repository",
    [
        PgJobRepository,
        PgDocumentRepository,
        PgFileFenceRepository,
        PgUserRepository,
        PgTopicTagRepository,
        PgWorkspaceRepository,
    ],
)
def test_every_repository_on_the_indexing_path_translates(repository):
    method = next(
        attribute
        for name, attribute in vars(repository).items()
        if not name.startswith("_") and callable(attribute) and hasattr(attribute, "__wrapped__")
    )
    assert method.__wrapped__ is not None


@pytest.mark.parametrize(
    ("repository", "method"),
    [(PgWorkspaceRepository, "cleanup_session"), (PgJobRepository, "task_list_snapshot")],
)
def test_the_repositories_context_managers_translate(repository, method):
    attribute = vars(repository).get(method)
    if attribute is None:
        pytest.skip(f"{repository.__name__} has no {method}")
    # Wrapped around the context manager itself, not just the generator it wraps.
    assert _is_async_context_manager(attribute.__wrapped__)
    assert attribute.__name__ == method


async def test_a_cleanup_session_whose_connection_was_lost_is_unavailable():
    """Review of #1574: asyncpg raises a bare InterfaceError on a connection it has seen close, with nothing
    behind it to translate; the owning session checks its connection first."""
    from unittest.mock import MagicMock

    repository = PgWorkspaceRepository(lambda: None)
    connection = MagicMock()
    connection.is_closed.return_value = True
    repository._cleanup_conn, repository._cleanup_target = connection, ("f", "p")

    with pytest.raises(PostgresUnavailableError):
        await repository.finalize_claimed_file_cleanup("f", "p")
    connection.transaction.assert_not_called()


def _raised_in(filename: str, error: OSError) -> OSError:
    """``error`` raised from code whose frame says it lives in ``filename``."""
    namespace: dict = {}
    exec(compile("def connect(error):\n    raise error\n", filename, "exec"), namespace)
    try:
        namespace["connect"](error)
    except OSError as raised:
        return raised
    raise AssertionError("not raised")


def test_a_connection_every_address_refused_is_unavailable():
    """Review of #1574: asyncio's dual-address refusal has no errno and no cause; it is told apart by being
    raised inside asyncpg's connect."""
    refused = OSError("Multiple exceptions: [Errno 111] Connect call failed ('::1', 5432, 0, 0), [Errno 111] ...")

    translated = translate_postgres_error(_raised_in("/venv/site-packages/asyncpg/connect_utils.py", refused))

    assert type(translated) is PostgresUnavailableError
    assert classify_failure(translated).error_code == "dependency_unavailable"
    # The same error raised anywhere else, and a file error inside asyncpg's connect, go through.
    assert (
        translate_postgres_error(_raised_in("/srv/openrag/services/other.py", OSError("Multiple exceptions"))) is None
    )
    assert (
        translate_postgres_error(_raised_in("/venv/asyncpg/connect_utils.py", FileNotFoundError(2, "passfile"))) is None
    )


@pytest.mark.parametrize(
    "message",
    [
        "connection is closed",
        "cannot perform operation: connection is closed",
        "cannot call Connection.fetch(): the underlying connection is closed",
    ],
)
def test_a_session_found_closed_between_two_commands_is_unavailable(message):
    """Review of #1574: asyncpg's closed-state check raises InterfaceError with nothing behind it."""
    translated = translate_postgres_error(asyncpg.exceptions.InterfaceError(message))

    assert type(translated) is PostgresUnavailableError
    assert classify_failure(translated).error_code == "dependency_unavailable"


def test_a_session_lost_after_a_command_timeout_is_unavailable():
    """Review of #1574: a call timed out (translated to PostgresError), then the session dropped before the
    transaction's exit, which raises the closed-session error with that timeout as its context."""
    try:
        try:
            raise PostgresError("Postgres did not answer within the command timeout")
        except PostgresError:
            raise asyncpg.exceptions.InterfaceError(
                "cannot call Transaction.__aexit__(): the underlying connection is closed"
            )
    except asyncpg.exceptions.InterfaceError as error:
        translated = translate_postgres_error(error)
    assert type(translated) is PostgresUnavailableError
    assert classify_failure(translated).error_code == "dependency_unavailable"


def test_a_session_lost_after_the_body_failed_otherwise_keeps_that_error():
    """A body that failed for its own reason (a bug) keeps it: the closed session behind it isn't translated."""
    try:
        try:
            raise ValueError("a bug in the body")
        except ValueError:
            raise asyncpg.exceptions.InterfaceError(
                "cannot call Transaction.__aexit__(): the underlying connection is closed"
            )
    except asyncpg.exceptions.InterfaceError as error:
        assert translate_postgres_error(error) is None


@pytest.mark.parametrize("message", ["pool is closed", "cannot perform operation: another operation is in progress"])
def test_an_interface_error_that_is_a_bug_goes_through(message):
    assert translate_postgres_error(asyncpg.exceptions.InterfaceError(message)) is None


def test_transaction_exit_after_pool_disconnect_is_an_outage():
    error = asyncpg.InterfaceError("cannot call Transaction.__aexit__(): the underlying connection is closed")
    error.__context__ = asyncpg.InterfaceError(
        "cannot call Connection.execute(): connection has been released back to the pool"
    )
    assert isinstance(translate_postgres_error(error), PostgresUnavailableError)


@pytest.mark.parametrize("error", [OSError(errno.ENOSPC, "No space left on device"), OSError(errno.ENOENT, "missing")])
def test_an_oserror_that_is_not_a_network_failure_goes_through(error):
    """Only the socket errors the classifier counts as an outage: a full disk or a missing file is not one."""
    assert translate_postgres_error(error) is None
