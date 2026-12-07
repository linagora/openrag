"""``add_file_to_partition`` tells a write that never began from one whose COMMIT may have applied."""

from __future__ import annotations

import asyncio
import socket

import asyncpg
import pytest
from core.utils.exceptions import CatalogWriteCancelledBeforeStartError, CatalogWriteNotStartedError
from services.persistence.document_repo import PgDocumentRepository


class _Context:
    """An async context that can fail to enter or to exit, and records how it was left."""

    def __init__(
        self, value=None, *, enter_error: BaseException | None = None, exit_error: BaseException | None = None
    ):
        self.value = value
        self.enter_error = enter_error
        self.exit_error = exit_error
        self.left_with: BaseException | None | str = "not left"

    async def __aenter__(self):
        if self.enter_error is not None:
            raise self.enter_error
        return self.value

    async def __aexit__(self, exc_type, exc, tb):
        self.left_with = exc
        if self.exit_error is not None:
            raise self.exit_error
        return False


class _Connection:
    def __init__(self, *, begin_error=None, commit_error=None, statement_error=None):
        self.transaction_context = _Context(enter_error=begin_error, exit_error=commit_error)
        self.statement_error = statement_error
        self.statements: list[str] = []

    def transaction(self):
        return self.transaction_context

    async def fetchval(self, query: str, *params):
        self.statements.append(query)
        return None  # no row yet, and the partition already exists

    async def execute(self, query: str, *params):
        self.statements.append(query)
        if self.statement_error is not None and query.startswith("INSERT INTO files"):
            raise self.statement_error
        return "INSERT 0 1"


class _Pool:
    def __init__(self, conn: _Connection, *, acquire_error=None, release_error=None):
        self.conn = conn
        self.acquire_context = _Context(conn, enter_error=acquire_error, exit_error=release_error)

    def acquire(self):
        return self.acquire_context


async def _add(pool: _Pool) -> bool:
    repo = PgDocumentRepository(pool_getter=lambda: pool)
    return await repo.add_file_to_partition(file_id="copy-1", partition="tenant-b", file_metadata={})


@pytest.mark.parametrize(
    "error",
    [
        ConnectionRefusedError("Connect call failed ('127.0.0.1', 5432)"),
        # Every address of a host name refused (localhost: ::1 and 127.0.0.1).
        OSError("Multiple exceptions: [Errno 111] Connect call failed, [Errno 99] Cannot assign requested address"),
        socket.gaierror(-2, "Name or service not known"),
        TimeoutError(),
        asyncpg.InvalidPasswordError('password authentication failed for user "openrag"'),
        asyncpg.TooManyConnectionsError("sorry, too many clients already"),
        asyncpg.CannotConnectNowError("the database system is starting up"),
        asyncpg.InterfaceError("pool is closed"),
    ],
    ids=["refused", "every-address-refused", "not-resolved", "timeout", "password", "too-many", "starting", "closed"],
)
@pytest.mark.asyncio
async def test_a_write_that_gets_no_connection_never_started(error) -> None:
    conn = _Connection()
    pool = _Pool(conn, acquire_error=error)

    with pytest.raises(CatalogWriteNotStartedError) as raised:
        await _add(pool)

    assert raised.value.__cause__ is error
    assert raised.value.status_code == 503
    assert conn.statements == []


@pytest.mark.asyncio
async def test_a_write_whose_begin_fails_never_started_and_gives_its_connection_back() -> None:
    # A pooled connection the server closed meanwhile fails at its first statement, the BEGIN.
    lost = asyncpg.ConnectionDoesNotExistError("connection was closed in the middle of operation")
    conn = _Connection(begin_error=lost)
    pool = _Pool(conn)

    with pytest.raises(CatalogWriteNotStartedError) as raised:
        await _add(pool)

    assert raised.value.__cause__ is lost
    assert conn.statements == []
    assert pool.acquire_context.left_with is raised.value


@pytest.mark.parametrize("where", ["acquire", "begin"])
@pytest.mark.asyncio
async def test_a_write_cancelled_before_it_began_is_a_cancellation_that_says_so(where) -> None:
    # Waiting for a connection of an exhausted pool, the request is cancelled.
    cancelled = asyncio.CancelledError()
    conn = _Connection(begin_error=cancelled if where == "begin" else None)
    pool = _Pool(conn, acquire_error=cancelled if where == "acquire" else None)

    with pytest.raises(CatalogWriteCancelledBeforeStartError) as raised:
        await _add(pool)

    assert isinstance(raised.value, asyncio.CancelledError)
    assert raised.value.__cause__ is cancelled
    assert conn.statements == []


@pytest.mark.asyncio
async def test_a_write_cancelled_once_begun_stays_a_bare_cancellation() -> None:
    # The COMMIT may have applied.
    cancelled = asyncio.CancelledError()
    conn = _Connection(commit_error=cancelled)

    with pytest.raises(asyncio.CancelledError) as raised:
        await _add(_Pool(conn))

    assert raised.value is cancelled


@pytest.mark.parametrize("where", ["statement", "commit", "release"])
@pytest.mark.asyncio
async def test_a_write_that_fails_once_begun_raises_its_own_error(where) -> None:
    # A statement's error rolls back; one at the COMMIT, or at the release that
    # follows it, may come once the row is written. The caller tells them apart
    # by the error itself, so neither is marked.
    error = {
        "statement": asyncpg.UniqueViolationError(
            'duplicate key value violates unique constraint "uix_file_id_partition"'
        ),
        "commit": asyncpg.ConnectionDoesNotExistError("connection was closed in the middle of operation"),
        "release": ConnectionResetError("Connection reset by peer"),
    }[where]
    conn = _Connection(
        statement_error=error if where == "statement" else None,
        commit_error=error if where == "commit" else None,
    )
    pool = _Pool(conn, release_error=error if where == "release" else None)

    with pytest.raises(type(error)) as raised:
        await _add(pool)

    assert raised.value is error
    assert any(query.startswith("INSERT INTO files") for query in conn.statements)
    # The transaction was left with the statement's error: rolled back.
    assert conn.transaction_context.left_with is (error if where == "statement" else None)
