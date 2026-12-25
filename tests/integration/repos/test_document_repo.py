"""Phase 7F — PgDocumentRepository against a real Postgres."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from core.models.catalog import DocumentRecord, DocumentStatus
from services.storage.postgres_store import PostgresStore

from .test_file_fences import _wait_until_blocked_by

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="session")]


async def test_reconciliation_lookup_and_pages(postgres_store):
    for partition in ("a", "b"):
        await _seed_partition(postgres_store, partition)
    repo = postgres_store.document_repo
    for partition, file_id in (("a", "a1"), ("a", "a2"), ("a", "recent"), ("b", "b1")):
        await repo.create_document(_doc(file_id, partition))
    before = datetime.now(UTC) - timedelta(hours=1)
    await repo.pool.execute("UPDATE files SET indexed_at = $1 WHERE file_id != 'recent'", before - timedelta(hours=1))
    existing = await repo.get_indexed_documents({("a", "a1"), ("b", "b1"), ("a", "b1"), ("b", "a1")})
    assert set(existing) == {("a", "a1"), ("b", "b1")}
    assert await repo.list_indexed_documents("a", before=before, limit=1) == ["a1"]
    assert await repo.list_indexed_documents("a", before=before, after="a1", limit=1) == ["a2"]
    assert await repo.list_indexed_documents("a", before=before, after="a2", limit=1) == []


async def test_indexed_versions_pair_the_stamp_with_the_chunk_count(postgres_store):
    partition = await _seed_partition(postgres_store, "versions")
    repo = postgres_store.document_repo
    stamp = datetime(2026, 12, 16, 9, 30, 12, 345678, tzinfo=UTC)
    for file_id, count in (("counted", 3), ("uncounted", None)):
        assert await repo.add_file_to_partition(
            file_id=file_id, partition=partition, file_metadata={}, indexed_at=stamp, chunk_count=count
        )

    versions = await repo.get_indexed_versions([(partition, f) for f in ("counted", "uncounted", "absent")])

    assert versions == {(partition, "counted"): (stamp, 3), (partition, "uncounted"): (stamp, None)}
    assert await repo.get_indexed_versions([]) == {}


async def _seed_partition(store: PostgresStore, name: str = "p") -> str:
    """``files`` has an FK to ``partitions``; the partition row must exist first."""
    await store.partition_repo.create_partition(name)
    return name


def _doc(file_id: str, partition: str = "p", **extra) -> DocumentRecord:
    return DocumentRecord(
        id=file_id,
        file_id=file_id,
        partition=partition,
        filename=f"{file_id}.pdf",
        **extra,
    )


class TestCreateGetDelete:
    async def test_create_then_get(self, postgres_store: PostgresStore):
        partition = await _seed_partition(postgres_store)
        await postgres_store.document_repo.create_document(_doc("f1", partition, chunk_count=4))
        fetched = await postgres_store.document_repo.get_document("f1")
        assert fetched is not None
        assert fetched.file_id == "f1"
        assert fetched.partition == partition
        assert fetched.filename == "f1.pdf"
        assert fetched.chunk_count == 4

    async def test_get_missing_returns_none(self, postgres_store: PostgresStore):
        assert await postgres_store.document_repo.get_document("nope") is None

    async def test_delete_returns_true_on_success(self, postgres_store: PostgresStore):
        partition = await _seed_partition(postgres_store)
        await postgres_store.document_repo.create_document(_doc("f2", partition))
        assert await postgres_store.document_repo.delete_document("f2") is True
        assert await postgres_store.document_repo.get_document("f2") is None

    async def test_delete_missing_returns_false(self, postgres_store: PostgresStore):
        assert await postgres_store.document_repo.delete_document("ghost") is False


class TestListFilter:
    async def test_list_by_partition(self, postgres_store: PostgresStore):
        await _seed_partition(postgres_store, "alpha")
        await _seed_partition(postgres_store, "beta")
        repo = postgres_store.document_repo
        await repo.create_document(_doc("a1", "alpha"))
        await repo.create_document(_doc("a2", "alpha"))
        await repo.create_document(_doc("b1", "beta"))

        only_alpha = await repo.list_documents(partition="alpha")
        assert {d.file_id for d in only_alpha} == {"a1", "a2"}

    async def test_list_by_partition_list(self, postgres_store: PostgresStore):
        await _seed_partition(postgres_store, "alpha")
        await _seed_partition(postgres_store, "beta")
        repo = postgres_store.document_repo
        await repo.create_document(_doc("a1", "alpha"))
        await repo.create_document(_doc("b1", "beta"))
        both = await repo.list_documents(partition=["alpha", "beta"])
        assert {d.file_id for d in both} == {"a1", "b1"}

    async def test_count_documents(self, postgres_store: PostgresStore):
        partition = await _seed_partition(postgres_store)
        repo = postgres_store.document_repo
        assert await repo.count_documents(partition=partition) == 0
        await repo.create_document(_doc("c1", partition))
        await repo.create_document(_doc("c2", partition))
        assert await repo.count_documents(partition=partition) == 2

    async def test_file_exists_in_partition(self, postgres_store: PostgresStore):
        partition = await _seed_partition(postgres_store)
        repo = postgres_store.document_repo
        assert await repo.file_exists_in_partition("e1", partition) is False
        await repo.create_document(_doc("e1", partition))
        assert await repo.file_exists_in_partition("e1", partition) is True


class TestUpdate:
    async def test_update_chunk_count(self, postgres_store: PostgresStore):
        partition = await _seed_partition(postgres_store)
        repo = postgres_store.document_repo
        await repo.create_document(_doc("chunks", partition, chunk_count=2))

        updated = await repo.update_document("chunks", chunk_count=5)

        assert updated is not None
        assert updated.chunk_count == 5

    async def test_update_status_folds_into_metadata(
        self,
        postgres_store: PostgresStore,
    ):
        partition = await _seed_partition(postgres_store)
        repo = postgres_store.document_repo
        await repo.create_document(_doc("u1", partition))

        updated = await repo.update_document("u1", status=DocumentStatus.COMPLETED)
        assert updated is not None
        assert updated.status == DocumentStatus.COMPLETED

    async def test_update_metadata_merges(self, postgres_store: PostgresStore):
        partition = await _seed_partition(postgres_store)
        repo = postgres_store.document_repo
        await repo.create_document(
            _doc("u2", partition, metadata={"a": 1, "b": 2}),
        )
        updated = await repo.update_document("u2", metadata={"b": 99, "c": 3})
        assert updated is not None
        # filename / status / error_message live in their own DocumentRecord
        # fields after the row → domain conversion lifts them out of the JSON.
        assert updated.filename == "u2.pdf"
        assert updated.metadata == {"a": 1, "b": 99, "c": 3}

    async def test_update_missing_returns_none(self, postgres_store: PostgresStore):
        assert await postgres_store.document_repo.update_document("nope") is None

    async def test_metadata_patch_preserves_concurrently_written_degradation(
        self,
        postgres_store: PostgresStore,
    ):
        partition = await _seed_partition(postgres_store)
        repo = postgres_store.document_repo
        await repo.create_document(_doc("metadata-race", partition, metadata={"title": "old"}))
        stale_metadata = await repo.get_file_metadata("metadata-race", partition)
        assert stale_metadata is not None

        await repo.update_file_in_partition(
            "metadata-race",
            partition,
            file_metadata={**stale_metadata, "degraded_stages": ["caption"]},
        )
        await repo.update_file_metadata_in_db(
            "metadata-race",
            partition,
            {**stale_metadata, "title": "new", "degraded_stages": []},
        )

        metadata = await repo.get_file_metadata("metadata-race", partition)
        assert metadata is not None
        assert metadata["title"] == "new"
        assert metadata["degraded_stages"] == ["caption"]


class TestDeleteByPartition:
    async def test_returns_deletion_count(self, postgres_store: PostgresStore):
        partition = await _seed_partition(postgres_store, "trash")
        repo = postgres_store.document_repo
        await repo.create_document(_doc("d1", partition))
        await repo.create_document(_doc("d2", partition))
        deleted = await repo.delete_documents_by_partition(partition)
        assert deleted == 2
        assert await repo.count_documents(partition=partition) == 0


class TestContentClaims:
    async def test_recovers_orphaned_claim_after_registration_grace(
        self,
        postgres_store: PostgresStore,
    ):
        partition = await _seed_partition(postgres_store)
        repo = postgres_store.document_repo

        assert (
            await repo.claim_content_sha256(
                file_id="abandoned-file",
                partition=partition,
                content_sha256="a" * 64,
                claim_token="task:abandoned-task",
            )
            is None
        )
        assert (
            await repo.claim_content_sha256(
                file_id="early-retry",
                partition=partition,
                content_sha256="a" * 64,
                claim_token="task:early-retry-task",
            )
            == "abandoned-file"
        )
        await postgres_store.pool.execute(
            """
            UPDATE file_content_claims
            SET expires_at = NOW() + interval '23 hours 58 minutes'
            WHERE partition_name = $1 AND content_sha256 = $2
            """,
            partition,
            "a" * 64,
        )

        assert (
            await repo.claim_content_sha256(
                file_id="retry-file",
                partition=partition,
                content_sha256="a" * 64,
                claim_token="task:retry-task",
            )
            == "abandoned-file"
        )
        lease = await repo.get_recoverable_content_sha256_claim(
            partition=partition,
            content_sha256="a" * 64,
        )
        assert lease is not None
        assert await repo.release_recoverable_content_sha256_claim(lease) is True
        assert (
            await repo.claim_content_sha256(
                file_id="retry-file",
                partition=partition,
                content_sha256="a" * 64,
                claim_token="task:retry-task",
            )
            is None
        )

    async def test_preserves_claim_owned_by_active_task(
        self,
        postgres_store: PostgresStore,
    ):
        partition = await _seed_partition(postgres_store)
        repo = postgres_store.document_repo

        assert (
            await repo.claim_content_sha256(
                file_id="active-file",
                partition=partition,
                content_sha256="b" * 64,
                claim_token="task:active-task",
            )
            is None
        )
        await postgres_store.pool.execute(
            """
            UPDATE file_content_claims
            SET expires_at = NOW() + interval '23 hours 58 minutes'
            WHERE partition_name = $1 AND content_sha256 = $2
            """,
            partition,
            "b" * 64,
        )

        lease = await repo.get_recoverable_content_sha256_claim(
            partition=partition,
            content_sha256="b" * 64,
        )
        assert lease is not None
        assert (
            await repo.renew_content_sha256_claim(
                file_id="active-file",
                partition=partition,
                content_sha256="b" * 64,
                claim_token="task:active-task",
            )
            is True
        )
        assert await repo.release_recoverable_content_sha256_claim(lease) is False
        assert (
            await repo.claim_content_sha256(
                file_id="duplicate-file",
                partition=partition,
                content_sha256="b" * 64,
                claim_token="task:duplicate-task",
            )
            == "active-file"
        )

    async def test_preserves_legacy_non_task_claim(
        self,
        postgres_store: PostgresStore,
    ):
        partition = await _seed_partition(postgres_store)
        repo = postgres_store.document_repo

        assert (
            await repo.claim_content_sha256(
                file_id="copy-file",
                partition=partition,
                content_sha256="c" * 64,
                claim_token="legacy-copy-uuid",
            )
            is None
        )
        await postgres_store.pool.execute(
            """
            UPDATE file_content_claims
            SET expires_at = NOW() + interval '23 hours 58 minutes'
            WHERE partition_name = $1 AND content_sha256 = $2
            """,
            partition,
            "c" * 64,
        )

        assert (
            await repo.get_recoverable_content_sha256_claim(
                partition=partition,
                content_sha256="c" * 64,
            )
            is None
        )
        assert (
            await repo.claim_content_sha256(
                file_id="duplicate-file",
                partition=partition,
                content_sha256="c" * 64,
                claim_token="task:duplicate-task",
            )
            == "copy-file"
        )


async def test_get_indexation_config_reads_one_partitions_row(postgres_store):
    a = await _seed_partition(postgres_store, "a")
    b = await _seed_partition(postgres_store, "b")
    repo = postgres_store.document_repo
    await repo.add_file_to_partition(file_id="f1", partition=a, indexation_config={"embedder": "e5"})
    await repo.add_file_to_partition(file_id="f1", partition=b)

    assert await repo.get_indexation_config("f1", a) == {"embedder": "e5"}
    assert await repo.get_indexation_config("f1", b) is None
    assert await repo.get_indexation_config("missing", a) is None


async def test_a_write_with_no_connection_never_started():
    import asyncpg
    from core.utils.exceptions import CatalogWriteNotStartedError
    from services.persistence.document_repo import PgDocumentRepository

    # Nothing listens on port 1: the pool's first acquire is refused.
    pool = await asyncpg.create_pool("postgresql://openrag:x@127.0.0.1:1/openrag", min_size=0)
    try:
        repo = PgDocumentRepository(pool_getter=lambda: pool)
        with pytest.raises(CatalogWriteNotStartedError) as raised:
            await repo.add_file_to_partition(file_id="f1", partition="p", file_metadata={})
    finally:
        await pool.close()

    assert isinstance(raised.value.__cause__, OSError)


async def test_a_statement_the_catalog_refuses_is_raised_as_it_is_and_writes_nothing(postgres_store):
    import asyncpg

    partition = await _seed_partition(postgres_store)
    repo = postgres_store.document_repo

    # jsonb takes no NUL: Postgres refuses the INSERT, a data exception (22).
    with pytest.raises(asyncpg.PostgresError) as raised:
        await repo.add_file_to_partition(
            file_id="f1", partition=partition, file_metadata={}, indexation_config={"name": "a\u0000b"}
        )

    assert raised.value.sqlstate.startswith("22")
    assert await repo.get_indexation_config("f1", partition) is None
    assert await repo.add_file_to_partition(file_id="f1", partition=partition, file_metadata={})


async def test_a_file_id_committed_after_the_check_refuses_the_insert_and_leaves_the_quota_alone(postgres_store):
    import asyncio

    partition = await _seed_partition(postgres_store)
    repo = postgres_store.document_repo
    pool = repo.pool
    await pool.execute(
        "INSERT INTO users (id, display_name, is_admin, file_count, created_at) VALUES (7, 'x', FALSE, 0, NOW())"
    )
    await pool.execute("INSERT INTO file_quota_reservations (id, user_id) VALUES ('r1', 7)")
    # Another writer inserts the row and holds its transaction open: the check
    # below misses it, and the INSERT waits for that writer to commit.
    other = await pool.acquire()
    try:
        writing = other.transaction()
        await writing.start()
        await other.execute(
            "INSERT INTO files (file_id, partition_name, file_metadata) VALUES ('f1', $1, $2::json)",
            partition,
            {"title": "first"},
        )
        adding = asyncio.ensure_future(
            repo.add_file_to_partition(
                file_id="f1",
                partition=partition,
                file_metadata={"title": "second"},
                user_id=7,
                quota_reservation_id="r1",
                require_existing_partition=True,
            )
        )
        # Only the INSERT waits on the open row: the check reads past it.
        await _wait_until_blocked_by(postgres_store, other)
        await writing.commit()
    finally:
        await pool.release(other)

    assert await adding is False
    assert (await repo.get_file_metadata("f1", partition))["title"] == "first"
    assert await pool.fetchval("SELECT file_count FROM users WHERE id = 7") == 0
    assert await pool.fetchval("SELECT count(*) FROM file_quota_reservations WHERE id = 'r1'") == 1


async def test_a_content_hash_another_file_holds_still_raises(postgres_store):
    import asyncpg

    partition = await _seed_partition(postgres_store)
    repo = postgres_store.document_repo
    sha = "a" * 64
    assert await repo.add_file_to_partition(file_id="f1", partition=partition, file_metadata={}, content_sha256=sha)

    with pytest.raises(asyncpg.UniqueViolationError) as raised:
        await repo.add_file_to_partition(file_id="f2", partition=partition, file_metadata={}, content_sha256=sha)

    assert raised.value.constraint_name == "uix_files_partition_content_sha256"


async def test_a_commits_indexed_at_reads_back_exactly_as_written(postgres_store):
    """#1638: a Ray task whose catalog write raised tells a commit apart by reading the row's ``indexed_at`` back and
    comparing it with its own. That only works if the value comes back exactly, microseconds and time zone included,
    after an insert and after a replace."""
    partition = await _seed_partition(postgres_store, "stamps")
    repo = postgres_store.document_repo
    inserted = datetime(2026, 12, 16, 9, 30, 12, 345678, tzinfo=UTC)
    assert await repo.add_file_to_partition(file_id="f1", partition=partition, file_metadata={}, indexed_at=inserted)
    assert await repo.get_indexed_documents([(partition, "f1")]) == {(partition, "f1"): inserted}

    replaced = inserted + timedelta(microseconds=1)
    assert await repo.update_file_in_partition("f1", partition, file_metadata={}, indexed_at=replaced)
    assert await repo.get_indexed_documents([(partition, "f1")]) == {(partition, "f1"): replaced}
