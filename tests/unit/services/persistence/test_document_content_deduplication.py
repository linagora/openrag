from __future__ import annotations

from collections import deque
from datetime import UTC, datetime

import pytest


class _AsyncContext:
    def __init__(self, value):
        self.value = value

    async def __aenter__(self):
        return self.value

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _ClaimConnection:
    def __init__(self, fetch_values):
        self.fetch_values = deque(fetch_values)
        self.executed: list[tuple[str, tuple]] = []
        self.execute_result = "DELETE 0"

    def transaction(self, *, isolation=None):
        assert isolation in (None, "read_committed")
        return _AsyncContext(self)

    async def fetchval(self, query: str, *params):
        self.executed.append((query, params))
        if "SELECT id FROM partitions" in query and "FOR KEY SHARE" in query:
            return 1
        return self.fetch_values.popleft()

    async def fetchrow(self, query: str, *params):
        self.executed.append((query, params))
        return self.fetch_values.popleft()

    async def execute(self, query: str, *params):
        self.executed.append((query, params))
        return self.execute_result


class _ClaimPool:
    def __init__(self, fetch_values):
        self.conn = _ClaimConnection(fetch_values)
        self.executed: list[tuple[str, tuple]] = []

    def acquire(self):
        return _AsyncContext(self.conn)

    async def fetchrow(self, query: str, *params):
        return await self.conn.fetchrow(query, *params)

    async def execute(self, query: str, *params):
        self.executed.append((query, params))
        return "DELETE 1"


@pytest.mark.asyncio
async def test_claim_content_hash_reserves_new_content() -> None:
    from services.persistence.document_repo import PgDocumentRepository

    pool = _ClaimPool([None, None, "new-file"])
    repo = PgDocumentRepository(pool_getter=lambda: pool)

    conflict = await repo.claim_content_sha256(
        file_id="new-file",
        partition="tenant-a",
        content_sha256="abc123",
        claim_token="attempt-1",
    )

    assert conflict is None
    assert any("INSERT INTO file_content_claims" in query for query, _ in pool.conn.executed)


@pytest.mark.asyncio
async def test_claim_content_hash_returns_completed_duplicate() -> None:
    from services.persistence.document_repo import PgDocumentRepository

    pool = _ClaimPool(["existing-file"])
    repo = PgDocumentRepository(pool_getter=lambda: pool)

    conflict = await repo.claim_content_sha256(
        file_id="new-file",
        partition="tenant-a",
        content_sha256="abc123",
        claim_token="attempt-1",
    )

    assert conflict == "existing-file"
    assert not any("INSERT INTO file_content_claims" in query for query, _ in pool.conn.executed)
    assert not any("23 hours 59 minutes" in query for query, _ in pool.conn.executed)


@pytest.mark.asyncio
async def test_claim_content_hash_returns_active_duplicate() -> None:
    from services.persistence.document_repo import PgDocumentRepository

    pool = _ClaimPool([None, None, None, {"file_id": "active-file", "claim_token": "attempt-0"}])
    repo = PgDocumentRepository(pool_getter=lambda: pool)

    conflict = await repo.claim_content_sha256(
        file_id="new-file",
        partition="tenant-a",
        content_sha256="abc123",
        claim_token="attempt-1",
    )

    assert conflict == "active-file"


@pytest.mark.asyncio
async def test_claim_content_hash_does_not_recover_nonexpired_claim_from_a_snapshot() -> None:
    from services.persistence.document_repo import PgDocumentRepository

    pool = _ClaimPool([None, None, None, {"file_id": "abandoned-file", "claim_token": "task:abandoned-task"}])
    repo = PgDocumentRepository(pool_getter=lambda: pool)

    conflict = await repo.claim_content_sha256(
        file_id="new-file",
        partition="tenant-a",
        content_sha256="abc123",
        claim_token="attempt-2",
    )

    assert conflict == "abandoned-file"
    assert all(params[2] == "job:%" for query, params in pool.conn.executed if "23 hours 59 minutes" in query)


@pytest.mark.asyncio
async def test_recoverable_claim_exposes_the_lease_version() -> None:
    from services.persistence.document_repo import PgDocumentRepository

    expires_at = datetime(2026, 9, 2, tzinfo=UTC)
    pool = _ClaimPool(
        [
            {
                "file_id": "abandoned-file",
                "partition_name": "tenant-a",
                "content_sha256": "abc123",
                "claim_token": "task:abandoned-task",
                "expires_at": expires_at,
            }
        ]
    )
    repo = PgDocumentRepository(pool_getter=lambda: pool)

    lease = await repo.get_recoverable_content_sha256_claim(
        partition="tenant-a",
        content_sha256="abc123",
    )

    assert lease is not None
    assert lease.file_id == "abandoned-file"
    assert lease.claim_token == "task:abandoned-task"
    assert lease.expires_at == expires_at
    query, params = pool.conn.executed[0]
    assert "claim_token LIKE" in query
    assert "23 hours 59 minutes" in query
    assert params == ("tenant-a", "abc123", "task:%")


@pytest.mark.asyncio
async def test_recoverable_claim_release_requires_the_same_lease_version() -> None:
    from core.ports.document_repo import ContentClaimLease
    from services.persistence.document_repo import PgDocumentRepository

    expires_at = datetime(2026, 9, 2, tzinfo=UTC)
    lease = ContentClaimLease(
        file_id="abandoned-file",
        partition="tenant-a",
        content_sha256="abc123",
        claim_token="task:abandoned-task",
        expires_at=expires_at,
    )
    pool = _ClaimPool([])
    pool.conn.execute_result = "DELETE 1"
    repo = PgDocumentRepository(pool_getter=lambda: pool)

    assert await repo.release_recoverable_content_sha256_claim(lease) is True

    query, params = next(
        (query, params) for query, params in pool.conn.executed if "DELETE FROM file_content_claims" in query
    )
    assert "claim_token = $4" in query
    assert "expires_at = $5" in query
    assert "23 hours 59 minutes" in query
    assert params == (
        "tenant-a",
        "abc123",
        "abandoned-file",
        "task:abandoned-task",
        expires_at,
        "task:%",
    )


@pytest.mark.asyncio
async def test_replacement_can_claim_its_own_existing_content() -> None:
    from services.persistence.document_repo import PgDocumentRepository

    pool = _ClaimPool(["same-file", None, "same-file"])
    repo = PgDocumentRepository(pool_getter=lambda: pool)

    conflict = await repo.claim_content_sha256(
        file_id="same-file",
        partition="tenant-a",
        content_sha256="abc123",
        claim_token="attempt-1",
        replace=True,
    )

    assert conflict is None


@pytest.mark.asyncio
async def test_release_content_hash_claim_is_scoped_to_its_indexing_attempt() -> None:
    from services.persistence.document_repo import PgDocumentRepository

    pool = _ClaimPool([])
    repo = PgDocumentRepository(pool_getter=lambda: pool)

    await repo.release_content_sha256_claim(
        file_id="new-file",
        partition="tenant-a",
        content_sha256="abc123",
        claim_token="attempt-1",
    )

    query, params = next(
        (query, params) for query, params in pool.conn.executed if "DELETE FROM file_content_claims" in query
    )
    assert "file_id = $3" in query
    assert "claim_token = $4" in query
    assert params == ("tenant-a", "abc123", "new-file", "attempt-1")


@pytest.mark.asyncio
async def test_renew_content_hash_claim_extends_only_its_owner() -> None:
    from services.persistence.document_repo import PgDocumentRepository

    pool = _ClaimPool([])
    repo = PgDocumentRepository(pool_getter=lambda: pool)

    assert (
        await repo.renew_content_sha256_claim(
            file_id="new-file",
            partition="tenant-a",
            content_sha256="abc123",
            claim_token="attempt-1",
        )
        is True
    )

    query, params = pool.executed[0]
    assert "SET expires_at" in query
    assert "file_id = $3" in query
    assert "claim_token = $4" in query
    assert params == ("tenant-a", "abc123", "new-file", "attempt-1")


def test_persistence_schema_enforces_partition_scoped_content_uniqueness() -> None:
    from services.persistence.schema import file_content_claims, files

    assert "content_sha256" in files.c
    index = next(index for index in files.indexes if index.name == "uix_files_partition_content_sha256")
    assert index.unique is True
    assert [column.name for column in index.columns] == ["partition_name", "content_sha256"]
    assert set(file_content_claims.primary_key.columns.keys()) == {"partition_name", "content_sha256"}
    assert file_content_claims.c.claim_token.nullable is False
