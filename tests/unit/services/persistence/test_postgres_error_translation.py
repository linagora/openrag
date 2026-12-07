"""3b's adapter audit: the repositories translate the driver's transport errors (IDX_03B_SPEC section 6)."""

from __future__ import annotations

import socket

import asyncpg
import pytest
from core.utils.exceptions import PostgresError, PostgresUnavailableError
from core.utils.failure_kind import classify_failure
from services.persistence.document_repo import PgDocumentRepository
from services.persistence.errors import translate_postgres_error, translates_postgres_errors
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
