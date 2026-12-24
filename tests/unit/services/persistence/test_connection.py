from unittest.mock import AsyncMock, Mock

import asyncpg
import pytest
from core.utils.exceptions import PostgresUnavailableError
from services.persistence.connection import ConnectionManager
from sqlalchemy.exc import OperationalError


class RDBConfigStub:
    host = "db"
    port = 5432
    user = "root"
    password = "root_password"
    database = "partitions_for_collection_test"
    auto_create_database = True
    pool_min_size = 1
    pool_max_size = 4
    command_timeout = 10


@pytest.mark.asyncio
async def test_ensure_database_exists_creates_missing_database(monkeypatch):
    manager = ConnectionManager(RDBConfigStub())
    create_database = Mock()

    monkeypatch.setattr(manager, "_database_exists", AsyncMock(return_value=False))
    monkeypatch.setattr("sqlalchemy_utils.create_database", create_database)

    await manager._ensure_database_exists()

    create_database.assert_called_once()


@pytest.mark.asyncio
async def test_ensure_database_exists_skips_existing_database(monkeypatch):
    manager = ConnectionManager(RDBConfigStub())
    create_database = Mock()

    monkeypatch.setattr(manager, "_database_exists", AsyncMock(return_value=True))
    monkeypatch.setattr("sqlalchemy_utils.create_database", create_database)

    await manager._ensure_database_exists()

    create_database.assert_not_called()


@pytest.mark.asyncio
async def test_initialize_skips_database_creation_when_auto_create_is_disabled(monkeypatch):
    class NoCreateDBConfig(RDBConfigStub):
        auto_create_database = False

    manager = ConnectionManager(NoCreateDBConfig())
    ensure_database_exists = Mock()
    create_pool = AsyncMock(return_value=object())

    monkeypatch.setattr(manager, "_ensure_database_exists", ensure_database_exists)
    monkeypatch.setattr("services.persistence.connection.asyncpg.create_pool", create_pool)

    await manager.initialize()

    ensure_database_exists.assert_not_called()
    create_pool.assert_awaited_once()


@pytest.mark.asyncio
async def test_ensure_database_exists_tolerates_concurrent_creation(monkeypatch):
    # Another process creates the database between our check and our create (#1045).
    manager = ConnectionManager(RDBConfigStub())
    database_exists = AsyncMock(side_effect=[False, True])
    create_database = Mock(side_effect=RuntimeError("already exists"))

    monkeypatch.setattr(manager, "_database_exists", database_exists)
    monkeypatch.setattr("sqlalchemy_utils.create_database", create_database)

    await manager._ensure_database_exists()

    create_database.assert_called_once()
    assert database_exists.await_count == 2


@pytest.mark.asyncio
async def test_ensure_database_exists_reraises_when_database_still_missing(monkeypatch):
    manager = ConnectionManager(RDBConfigStub())

    monkeypatch.setattr(manager, "_database_exists", AsyncMock(return_value=False))
    monkeypatch.setattr("sqlalchemy_utils.create_database", Mock(side_effect=RuntimeError("permission denied")))

    with pytest.raises(RuntimeError, match="permission denied"):
        await manager._ensure_database_exists()


@pytest.mark.asyncio
async def test_initialize_retries_when_postgres_drops_during_database_creation(monkeypatch):
    # The server is up for the check, drops during the create, and is back for
    # the recheck, so the database is still missing.
    manager = ConnectionManager(RDBConfigStub())
    create_pool = AsyncMock(return_value=object())
    create_database = Mock(
        side_effect=[OperationalError("CREATE DATABASE", {}, Exception("server closed the connection")), None]
    )

    monkeypatch.setattr(manager, "_database_exists", AsyncMock(side_effect=[False, False, False]))
    monkeypatch.setattr("services.persistence.connection.asyncpg.create_pool", create_pool)
    monkeypatch.setattr("services.persistence.connection.asyncio.sleep", AsyncMock())
    monkeypatch.setattr("sqlalchemy_utils.create_database", create_database)

    await manager.initialize()

    assert create_database.call_count == 2
    create_pool.assert_awaited_once()


@pytest.mark.asyncio
async def test_initialize_retries_database_check_until_postgres_is_up(monkeypatch):
    # Postgres refuses connections for the first attempts (#1159).
    manager = ConnectionManager(RDBConfigStub())
    conn = AsyncMock()
    connect = AsyncMock(side_effect=[ConnectionRefusedError(), ConnectionRefusedError(), conn])
    create_pool = AsyncMock(return_value=object())
    create_database = Mock(side_effect=RuntimeError("connection refused"))

    monkeypatch.setattr("services.persistence.connection.asyncpg.connect", connect)
    monkeypatch.setattr("services.persistence.connection.asyncpg.create_pool", create_pool)
    monkeypatch.setattr("services.persistence.connection.asyncio.sleep", AsyncMock())
    # sqlalchemy_utils reports a refused connection as a missing database.
    monkeypatch.setattr("sqlalchemy_utils.database_exists", lambda url: False)
    monkeypatch.setattr("sqlalchemy_utils.create_database", create_database)

    await manager.initialize()

    create_database.assert_not_called()
    assert connect.await_count == 3
    conn.close.assert_awaited_once()
    create_pool.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        ConnectionRefusedError(111, "Connect call failed ('10.0.0.5', 5432)"),
        asyncpg.exceptions.CannotConnectNowError("the database system is starting up"),
        asyncpg.exceptions.TooManyConnectionsError("sorry, too many clients already"),
    ],
    ids=["refused", "starting-up", "too-many-connections"],
)
async def test_initialize_raises_an_outage_when_postgres_stays_unreachable(monkeypatch, error):
    """A queue job opening its catalog then waits for Postgres, as it does when a repository call fails."""
    manager = ConnectionManager(RDBConfigStub())
    monkeypatch.setattr(manager, "_ensure_database_exists", AsyncMock(side_effect=error))
    monkeypatch.setattr("services.persistence.connection.asyncio.sleep", AsyncMock())

    with pytest.raises(PostgresUnavailableError) as raised:
        await manager.initialize()

    assert raised.value.__cause__ is error
    assert "10.0.0.5" not in str(raised.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        asyncpg.exceptions.InvalidPasswordError('password authentication failed for user "root"'),
        # Transient to the repositories, not an outage: the start fails rather than waiting for Postgres.
        asyncpg.exceptions.DeadlockDetectedError("deadlock detected"),
    ],
    ids=["wrong-password", "transient"],
)
async def test_initialize_keeps_a_runtime_error_for_a_failure_waiting_cannot_fix(monkeypatch, error):
    """A wrong password is a configuration fault, not an outage. Nor is a failure the repositories call transient
    (Andy on #1574): only an outage makes the start a ``PostgresUnavailableError``."""
    manager = ConnectionManager(RDBConfigStub())
    monkeypatch.setattr(manager, "_ensure_database_exists", AsyncMock(side_effect=error))
    monkeypatch.setattr("services.persistence.connection.asyncio.sleep", AsyncMock())

    with pytest.raises(RuntimeError) as raised:
        await manager.initialize()

    assert not isinstance(raised.value, PostgresUnavailableError)
    assert raised.value.__cause__ is error


@pytest.mark.asyncio
async def test_database_exists_is_false_only_for_missing_database(monkeypatch):
    manager = ConnectionManager(RDBConfigStub())

    monkeypatch.setattr(
        "services.persistence.connection.asyncpg.connect",
        AsyncMock(side_effect=asyncpg.InvalidCatalogNameError("database does not exist")),
    )
    assert await manager._database_exists() is False

    monkeypatch.setattr(
        "services.persistence.connection.asyncpg.connect",
        AsyncMock(side_effect=ConnectionRefusedError()),
    )
    with pytest.raises(ConnectionRefusedError):
        await manager._database_exists()
