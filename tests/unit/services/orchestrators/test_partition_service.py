"""Unit tests for :class:`PartitionService` (Phase 8B.1)."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from core.models.preset import PartitionConfig
from core.utils.exceptions import (
    ConflictError,
    NotFoundError,
    PartitionNotFoundError,
    UserNotFoundError,
    ValidationError,
)
from prometheus_client import REGISTRY
from services.orchestrators.partition_service import PartitionService


def test_cached_config_lookup_returns_the_captured_configuration():
    config = PartitionConfig(name="support", indexation={}, retrieval={})
    cache = {"support": config}

    assert PartitionService.lookup_cached_config(cache, "support") is config
    assert PartitionService.require_cached_config(cache, "support") is config


def test_cached_config_lookup_reports_an_unknown_partition():
    config = PartitionConfig(name="support", indexation={}, retrieval={})
    cache = {"support": config}

    assert PartitionService.lookup_cached_config(cache, "suport") is None
    with pytest.raises(PartitionNotFoundError, match="Partition 'suport' does not exist"):
        PartitionService.require_cached_config(cache, "suport")


class FakePartitionRepo:
    def __init__(
        self,
        existing: set[str] | None = None,
        *,
        owned_count: int = 0,
        embedders: dict[str, str] | None = None,
    ):
        self._existing = existing if existing is not None else set()
        self._owned_count = owned_count
        self._embedders = embedders or {}
        self.created: list[tuple[str, int]] = []
        self.deleted: list[str] = []

    async def partition_exists(self, name: str) -> bool:
        return name in self._existing

    async def get_partition_row(self, name: str) -> dict | None:
        if name not in self._existing:
            return None
        return {"partition": name, "embedder": self._embedders.get(name, "default")}

    async def list_partitions(self) -> list[dict]:
        return [{"partition": p} for p in sorted(self._existing)]

    async def create_partition(self, name: str, user_id: int | None = None, *, max_owned: int | None = None) -> dict:
        if max_owned is not None and max_owned >= 0 and self._owned_count >= max_owned:
            raise ValidationError(
                f"Partition limit reached ({max_owned}). Contact an administrator.",
                status_code=403,
                code="PARTITION_LIMIT_EXCEEDED",
            )
        self._existing.add(name)
        self.created.append((name, user_id))
        return {"partition": name}

    async def delete_partition(self, name: str) -> bool:
        self.deleted.append(name)
        self._existing.discard(name)
        return True


class LockingPartitionRepo(FakePartitionRepo):
    def __init__(self, existing: set[str] | None = None, *, events: list[tuple[str, str]]):
        super().__init__(existing)
        self.events = events
        self.locked = False

    @asynccontextmanager
    async def partition_operation_lock(self, name: str):
        self.events.append(("lock_enter", name))
        self.locked = True
        try:
            yield
        finally:
            self.locked = False
            self.events.append(("lock_exit", name))

    async def delete_partition(self, name: str) -> bool:
        assert self.locked is True
        self.events.append(("repo_delete", name))
        return await super().delete_partition(name)


class _GuardedPartitionOperation:
    def __init__(self, repo: GuardedPartitionRepo, name: str) -> None:
        self._repo = repo
        self._name = name

    async def partition_exists(self, name: str) -> bool:
        assert name == self._name
        self._repo.events.append(("guard_exists", name))
        return name in self._repo._existing

    async def create_partition(self, name: str, user_id: int | None = None, *, max_owned: int | None = None) -> dict:
        assert name == self._name
        self._repo.events.append(("guard_create", name))
        return await FakePartitionRepo.create_partition(self._repo, name, user_id=user_id, max_owned=max_owned)

    async def delete_partition(self, name: str) -> bool:
        assert name == self._name
        self._repo.events.append(("guard_delete", name))
        return await FakePartitionRepo.delete_partition(self._repo, name)

    async def update_partition(self, name: str, **fields: object) -> dict:
        assert name == self._name
        self._repo.events.append(("guard_update", name))
        self._repo.updated.append((name, fields))
        return {"partition": name, **fields}

    async def list_partition_rows(self) -> list[dict]:
        self._repo.events.append(("guard_list", self._name))
        return [{"partition": name} for name in sorted(self._repo._existing)]


class GuardedPartitionRepo(FakePartitionRepo):
    def __init__(self, existing: set[str] | None = None, *, events: list[tuple[str, str]]):
        super().__init__(existing)
        self.events = events
        self.updated: list[tuple[str, dict[str, object]]] = []

    @asynccontextmanager
    async def partition_operation_lock(self, name: str):
        self.events.append(("lock_enter", name))
        try:
            yield _GuardedPartitionOperation(self, name)
        finally:
            self.events.append(("lock_exit", name))

    async def partition_exists(self, name: str) -> bool:
        raise AssertionError("locked operations must use the operation guard")

    async def create_partition(self, name: str, user_id: int | None = None, *, max_owned: int | None = None) -> dict:
        raise AssertionError("locked operations must create through the operation guard")

    async def delete_partition(self, name: str) -> bool:
        raise AssertionError("locked operations must delete through the operation guard")

    async def update_partition(self, name: str, **fields: object) -> dict | None:
        raise AssertionError("locked operations must update through the operation guard")

    async def list_partition_rows(self) -> list[dict]:
        raise AssertionError("locked operations must list through the operation guard")


class FakeMembershipRepo:
    def __init__(
        self,
        members: set[tuple[int, str]] | None = None,
        owned: dict[int, int] | None = None,
        candidate_rows: list[dict] | None = None,
        add_result: bool = True,
        owners: set[tuple[int, str]] | None = None,
    ):
        self._members = members or set()
        self._owners = owners or set()
        self._owned = owned or {}  # user_id -> number of partitions owned
        self._candidate_rows = candidate_rows or []
        self._add_result = add_result
        self.added: list[tuple[str, int, str]] = []
        self.removed: list[tuple[str, int]] = []
        self.role_updates: list[tuple[str, int, str]] = []
        self.candidate_calls: list[dict] = []

    async def list_user_partitions(self, user_id: int):
        from core.models.user import PartitionRole, UserPartition

        return [
            UserPartition(user_id=user_id, partition=f"owned-{i}", role=PartitionRole.OWNER)
            for i in range(self._owned.get(user_id, 0))
        ]

    async def user_is_partition_member(self, user_id: int, partition: str) -> bool:
        return (user_id, partition) in self._members

    async def list_partition_members(self, partition: str) -> list[dict]:
        return [{"user_id": u, "role": "viewer"} for (u, p) in self._members if p == partition]

    async def list_partition_member_candidates(
        self,
        partition: str,
        *,
        search_prefix: str | None,
        search_user_id: int | None,
        after_id: int | None,
        limit: int,
    ) -> list[dict]:
        self.candidate_calls.append(
            {
                "partition": partition,
                "search_prefix": search_prefix,
                "search_user_id": search_user_id,
                "after_id": after_id,
                "limit": limit,
            }
        )
        rows = [
            row
            for row in self._candidate_rows
            if (row["user_id"], partition) not in self._members
            and (
                row["user_id"] == search_user_id
                or (search_prefix is not None and (row["display_name"] or "").lower().startswith(search_prefix.lower()))
            )
            and (after_id is None or row["user_id"] > after_id)
        ]
        return rows[:limit]

    async def add_partition_member(self, partition: str, user_id: int, role: str) -> bool:
        self.added.append((partition, user_id, role))
        return self._add_result

    def _is_last_owner(self, partition: str, user_id: int) -> bool:
        return {u for (u, p) in self._owners if p == partition} == {user_id}

    async def remove_partition_member(self, partition: str, user_id: int) -> str:
        if self._is_last_owner(partition, user_id):
            return "last_owner"
        self.removed.append((partition, user_id))
        return "ok"

    async def update_partition_member_role(self, partition: str, user_id: int, new_role: str) -> str:
        if new_role != "owner" and self._is_last_owner(partition, user_id):
            return "last_owner"
        self.role_updates.append((partition, user_id, new_role))
        return "ok"


class FakeDocumentRepo:
    def __init__(
        self,
        files: set[tuple[str, str]] | None = None,
        listing: dict | None = None,
        metadata: dict | None = None,
        indexed: dict | None = None,
        chunk_counts: dict | None = None,
    ):
        self._files = files or set()
        self._listing = listing if listing is not None else {}
        self._metadata = metadata
        #: ``indexed_at`` of the catalog row by ``(partition, file_id)``, as ``get_indexed_documents`` returns it.
        self._indexed = indexed or {}
        self._chunk_counts = chunk_counts or {}
        self.list_calls: list[dict] = []

    async def get_indexed_documents(self, keys) -> dict:
        return {key: self._indexed[key] for key in keys if key in self._indexed}

    async def get_indexed_versions(self, keys) -> dict:
        return {key: (self._indexed[key], self._chunk_counts.get(key)) for key in keys if key in self._indexed}

    async def file_exists_in_partition(self, file_id: str, partition: str) -> bool:
        return (file_id, partition) in self._files

    async def list_partition_files(self, partition: str, limit=None, degraded_stage=None) -> dict:
        self.list_calls.append({"partition": partition, "limit": limit, "degraded_stage": degraded_stage})
        return self._listing

    async def get_file_metadata(self, file_id: str, partition: str) -> dict | None:
        return self._metadata

    async def get_files_by_relationship(self, partition: str, relationship_id: str) -> list[dict]:
        return [{"file_id": "a", "relationship_id": relationship_id}]

    async def get_file_ancestors(self, partition: str, file_id: str, max_ancestor_depth=None) -> list[dict]:
        return [{"file_id": "root"}, {"file_id": file_id}]


class FakeVectorStore:
    def __init__(self, ids=None, rows=None, exists=True):
        self._ids = ids or []
        self._rows = rows or []
        self._exists = exists
        self.deleted_ids: list[str] = []
        self.deleted_filters: list[dict] = []
        self.last_chunk_filters: dict | None = None
        self.last_output_fields: list[str] | None = None

    async def collection_exists(self, name) -> bool:
        return self._exists

    async def query_ids_by_filter(self, collection, filters):
        return list(self._ids)

    async def delete(self, ids, collection="default") -> int:
        self.deleted_ids.extend(ids)
        return len(ids)

    async def delete_by_filter(self, filters) -> int:
        self.deleted_filters.append(dict(filters))
        before = len(self._rows)
        self._rows = [row for row in self._rows if not all(row.get(key) == value for key, value in filters.items())]
        return len(self._ids) or before - len(self._rows)

    async def query_chunks_by_filter(self, collection, filters, output_fields=None):
        self.last_chunk_filters = dict(filters)
        self.last_output_fields = output_fields

        def matches(row: dict) -> bool:
            return all(row.get(k) in v if isinstance(v, list) else row.get(k) == v for k, v in filters.items())

        # Only the fields asked for, as Milvus answers: a field a caller needs and doesn't ask for is missing.
        every_field = not output_fields or "*" in output_fields
        return [
            {key: value for key, value in row.items() if every_field or key in output_fields}
            for row in self._rows
            if matches(row)
        ]


class FakeTopicTagRepo:
    def __init__(self, rows: list[dict] | None = None, error: Exception | None = None):
        """Seed canned tag rows, an optional error to raise, and record calls."""
        self._rows = rows if rows is not None else []
        self._error = error
        self.calls: list[tuple[str, str]] = []

    async def get_by_document(self, document_id: str, partition: str) -> list[dict]:
        """Record the lookup, then replay the canned rows or raise."""
        self.calls.append((document_id, partition))
        if self._error is not None:
            raise self._error
        return list(self._rows)


class FakeUserRepo:
    def __init__(
        self,
        existing: set[int] | None = None,
        display_names: dict[int, str] | None = None,
        emails: dict[int, str] | None = None,
    ):
        self._existing = existing if existing is not None else set()
        self._display_names = display_names or {}
        self._emails = emails or {}
        self.requested_user_id_batches: list[list[int]] = []

    async def user_exists(self, user_id: int) -> bool:
        return user_id in self._existing

    async def get_user(self, user_id: int):
        if user_id not in self._existing:
            return None
        return SimpleNamespace(
            id=user_id,
            display_name=self._display_names.get(user_id),
            email=self._emails.get(user_id),
        )

    async def get_users_by_ids(self, user_ids: list[int]):
        self.requested_user_id_batches.append(list(user_ids))
        return [
            SimpleNamespace(
                id=user_id,
                display_name=self._display_names.get(user_id),
                email=self._emails.get(user_id),
            )
            for user_id in user_ids
            if user_id in self._existing
        ]


def _svc(
    *,
    prepo=None,
    mrepo=None,
    drepo=None,
    vstore=None,
    urepo=None,
    collection="vdb",
    tsm=None,
    task_cancel_timeout=60.0,
    config=None,
    trepo=None,
    cleaner=None,
    job_repo=None,
) -> PartitionService:
    """Build a service over fake repos with an optional topic-tag repo."""
    return PartitionService(
        partition_repo=prepo or FakePartitionRepo(),
        membership_repo=mrepo or FakeMembershipRepo(),
        document_repo=drepo or FakeDocumentRepo(),
        vector_store=vstore or FakeVectorStore(),
        user_repo=urepo or FakeUserRepo(),
        collection=collection,
        task_state_manager=tsm,
        task_cancel_timeout=task_cancel_timeout,
        config=config,
        topic_tag_repo=trepo,
        originals_cleaner=cleaner,
        job_repo=job_repo,
    )


# --------------------------------------------------------------------------- #
# CRUD
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_create_partition_conflict_raises_409():
    prepo = FakePartitionRepo(existing={"p1"})
    with pytest.raises(ValidationError) as ei:
        await _svc(prepo=prepo).create_partition("p1", 1)
    assert ei.value.status_code == 409


@pytest.mark.asyncio
async def test_create_partition_enforces_owned_cap():
    prepo = FakePartitionRepo(existing=set(), owned_count=2)
    mrepo = FakeMembershipRepo(owned={7: 2})
    with pytest.raises(ValidationError) as exc:
        await _svc(prepo=prepo, mrepo=mrepo).create_partition("new", 7, max_owned=2)
    assert exc.value.status_code == 403
    assert exc.value.code == "PARTITION_LIMIT_EXCEEDED"


@pytest.mark.asyncio
async def test_create_partition_zero_cap_blocks_regular_user():
    prepo = FakePartitionRepo(existing=set(), owned_count=0)
    mrepo = FakeMembershipRepo(owned={7: 0})
    with pytest.raises(ValidationError) as exc:
        await _svc(prepo=prepo, mrepo=mrepo).create_partition("new", 7, max_owned=0)
    assert exc.value.status_code == 403
    assert prepo.created == []


@pytest.mark.asyncio
async def test_create_partition_negative_cap_disables_limit():
    prepo = FakePartitionRepo(existing=set(), owned_count=999)
    mrepo = FakeMembershipRepo(owned={7: 999})
    await _svc(prepo=prepo, mrepo=mrepo).create_partition("new", 7, max_owned=-1)
    assert prepo.created == [("new", 7)]


@pytest.mark.asyncio
async def test_create_partition_under_cap_succeeds():
    prepo = FakePartitionRepo(existing=set(), owned_count=1)
    mrepo = FakeMembershipRepo(owned={7: 1})
    await _svc(prepo=prepo, mrepo=mrepo).create_partition("new", 7, max_owned=5)
    assert "new" in prepo._existing


@pytest.mark.asyncio
async def test_create_partition_admin_bypass_cap_when_max_owned_none():
    prepo = FakePartitionRepo(existing=set(), owned_count=999)
    mrepo = FakeMembershipRepo(owned={7: 999})
    # max_owned=None (admin) → cap skipped even with many owned partitions.
    await _svc(prepo=prepo, mrepo=mrepo).create_partition("new", 7, max_owned=None)
    assert "new" in prepo._existing


@pytest.mark.asyncio
async def test_create_partition_success():
    prepo = FakePartitionRepo()
    await _svc(prepo=prepo).create_partition("new", 7)
    assert prepo.created == [("new", 7)]


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["all", "ALL", "All", "  all  "])
async def test_create_partition_rejects_reserved_name(name):
    # ``all`` is the cross-partition sentinel — a real partition with that name
    # would leak every partition to its owner. Rejected (400) before the row is
    # written, case-insensitively and after trimming, even when it doesn't exist.
    prepo = FakePartitionRepo()
    with pytest.raises(ValidationError) as ei:
        await _svc(prepo=prepo).create_partition(name, 1)
    assert ei.value.status_code == 400
    assert ei.value.code == "RESERVED_PARTITION_NAME"
    assert prepo.created == []


@pytest.mark.asyncio
async def test_delete_partition_missing_raises_404():
    with pytest.raises(PartitionNotFoundError):
        await _svc(prepo=FakePartitionRepo(existing=set())).delete_partition("ghost")


@pytest.mark.asyncio
async def test_delete_default_partition_is_refused_before_any_cleanup():
    # Deleting the seeded "default" partition could leave a deployment with no
    # partition at all, an empty partition cache startup never produces.
    # Refused before any vector or row is touched.
    prepo = FakePartitionRepo(existing={"default", "p1"})
    vstore = FakeVectorStore(ids=["c1"])
    config = SimpleNamespace(partitions={"default": "cfg-default", "p1": "cfg-p1"})

    with pytest.raises(ConflictError) as ei:
        await _svc(prepo=prepo, vstore=vstore, config=config).delete_partition("default")

    assert ei.value.status_code == 409
    assert ei.value.code == "DEFAULT_PARTITION_PROTECTED"
    assert prepo.deleted == []
    assert vstore.deleted_filters == []
    assert config.partitions == {"default": "cfg-default", "p1": "cfg-p1"}


@pytest.mark.asyncio
async def test_delete_other_partition_still_works_and_keeps_default_cached():
    prepo = FakePartitionRepo(existing={"default", "p1"})
    config = SimpleNamespace(partitions={"default": "cfg-default", "p1": "cfg-p1"})

    await _svc(prepo=prepo, config=config).delete_partition("p1")

    assert prepo.deleted == ["p1"]
    assert config.partitions == {"default": "cfg-default"}


@pytest.mark.asyncio
async def test_delete_partition_deletes_vectors_before_rows():
    prepo = FakePartitionRepo(existing={"p1"})
    vstore = FakeVectorStore(ids=["c1", "c2"])
    call_order = []

    prepo_delete_orig = prepo.delete_partition

    async def tracked_prepo_delete(*args, **kwargs):
        call_order.append("prepo_delete")
        return await prepo_delete_orig(*args, **kwargs)

    prepo.delete_partition = tracked_prepo_delete
    vstore_delete_orig = vstore.delete_by_filter

    async def tracked_vstore_delete(*args, **kwargs):
        call_order.append("vstore_delete_by_filter")
        return await vstore_delete_orig(*args, **kwargs)

    vstore.delete_by_filter = tracked_vstore_delete

    await _svc(prepo=prepo, vstore=vstore).delete_partition("p1")

    assert call_order == ["vstore_delete_by_filter", "prepo_delete", "vstore_delete_by_filter"]
    assert vstore.deleted_filters == [{"partition": "p1"}, {"partition": "p1"}]
    assert vstore.deleted_ids == []
    assert prepo.deleted == ["p1"]


@pytest.mark.asyncio
async def test_indexing_admission_reports_existing_partition_under_operation_lock():
    events: list[tuple[str, str]] = []
    prepo = LockingPartitionRepo(existing={"p1"}, events=events)
    svc = _svc(prepo=prepo)

    async with svc.indexing_admission("p1") as existed:
        assert existed is True
        assert prepo.locked is True

    assert prepo.locked is False
    assert events == [("lock_enter", "p1"), ("lock_exit", "p1")]


@pytest.mark.asyncio
async def test_indexing_admission_uses_operation_guard_for_existence_check():
    events: list[tuple[str, str]] = []
    prepo = GuardedPartitionRepo(existing={"p1"}, events=events)
    svc = _svc(prepo=prepo)

    async with svc.indexing_admission("p1") as existed:
        assert existed is True

    assert events == [("lock_enter", "p1"), ("guard_exists", "p1"), ("lock_exit", "p1")]


@pytest.mark.asyncio
async def test_partition_exists_inside_indexing_admission_uses_operation_guard():
    events: list[tuple[str, str]] = []
    prepo = GuardedPartitionRepo(existing={"p1"}, events=events)
    svc = _svc(prepo=prepo)

    async with svc.indexing_admission("p1"):
        assert await svc.partition_exists("p1") is True

    assert events == [
        ("lock_enter", "p1"),
        ("guard_exists", "p1"),
        ("guard_exists", "p1"),
        ("lock_exit", "p1"),
    ]


@pytest.mark.asyncio
async def test_create_partition_inside_indexing_admission_uses_operation_guard():
    events: list[tuple[str, str]] = []
    prepo = GuardedPartitionRepo(existing=set(), events=events)
    svc = _svc(prepo=prepo)

    async with svc.indexing_admission("p1") as existed:
        assert existed is False
        await svc.create_partition("p1", user_id=7)

    assert prepo.created == [("p1", 7)]
    assert events == [
        ("lock_enter", "p1"),
        ("guard_exists", "p1"),
        ("guard_exists", "p1"),
        ("guard_create", "p1"),
        ("lock_exit", "p1"),
    ]


@pytest.mark.asyncio
async def test_create_partition_with_config_inside_indexing_admission_keeps_db_work_on_operation_guard():
    events: list[tuple[str, str]] = []
    prepo = GuardedPartitionRepo(existing=set(), events=events)
    config = SimpleNamespace(partitions={})
    svc = _svc(prepo=prepo, config=config)
    svc._validate_preset_refs = lambda row: None
    svc._validate_embedder_ref = lambda name: None
    svc.resolve_partition_row = lambda row: f"resolved-{row['partition']}"

    async with svc.indexing_admission("p1") as existed:
        assert existed is False
        await svc.create_partition("p1", user_id=7)

    assert prepo.created == [("p1", 7)]
    assert prepo.updated == [
        (
            "p1",
            {
                "description": "",
                "embedder": "default",
                "indexation_preset": "default",
                "retrieval_preset": "default",
                "chat_history_depth": 4,
                "chat_llm": None,
            },
        )
    ]
    assert config.partitions == {"p1": "resolved-p1"}
    assert events == [
        ("lock_enter", "p1"),
        ("guard_exists", "p1"),
        ("guard_exists", "p1"),
        ("guard_create", "p1"),
        ("guard_update", "p1"),
        ("guard_list", "p1"),
        ("lock_exit", "p1"),
    ]


@pytest.mark.asyncio
async def test_delete_partition_holds_operation_lock_through_vector_and_row_cleanup():
    events: list[tuple[str, str]] = []
    prepo = LockingPartitionRepo(existing={"p1"}, events=events)

    class LockAssertingVectorStore(FakeVectorStore):
        async def delete_by_filter(self, filters) -> int:
            assert prepo.locked is True
            events.append(("vector_delete", filters["partition"]))
            return await super().delete_by_filter(filters)

    await _svc(prepo=prepo, vstore=LockAssertingVectorStore()).delete_partition("p1")

    assert events == [
        ("lock_enter", "p1"),
        ("vector_delete", "p1"),
        ("repo_delete", "p1"),
        ("vector_delete", "p1"),
        ("lock_exit", "p1"),
    ]


@pytest.mark.asyncio
async def test_delete_partition_uses_operation_guard_for_existence_and_row_delete():
    events: list[tuple[str, str]] = []
    prepo = GuardedPartitionRepo(existing={"p1"}, events=events)

    await _svc(prepo=prepo).delete_partition("p1")

    assert prepo.deleted == ["p1"]
    assert events == [
        ("lock_enter", "p1"),
        ("guard_exists", "p1"),
        ("guard_delete", "p1"),
        ("lock_exit", "p1"),
    ]


@pytest.mark.asyncio
async def test_delete_partition_no_vectors_still_deletes_rows():
    prepo = FakePartitionRepo(existing={"p1"})
    vstore = FakeVectorStore(ids=[])
    await _svc(prepo=prepo, vstore=vstore).delete_partition("p1")
    assert vstore.deleted_filters == [{"partition": "p1"}, {"partition": "p1"}]
    assert vstore.deleted_ids == []
    assert prepo.deleted == ["p1"]


@pytest.mark.asyncio
async def test_delete_partition_cleans_vectors_before_partition_name_reuse():
    prepo = FakePartitionRepo(existing={"p1"})
    vstore = FakeVectorStore(
        rows=[
            {"partition": "p1", "file_id": "old-file", "text": "old tenant data"},
            {"partition": "other", "file_id": "keep-file", "text": "other data"},
        ]
    )

    await _svc(prepo=prepo, vstore=vstore).delete_partition("p1")
    await _svc(prepo=prepo, vstore=vstore).create_partition("p1", user_id=42)

    assert await vstore.query_chunks_by_filter("vdb", {"partition": "p1"}) == []
    assert await vstore.query_chunks_by_filter("vdb", {"partition": "other"}) == [
        {"partition": "other", "file_id": "keep-file", "text": "other data"}
    ]


@pytest.mark.asyncio
async def test_delete_partition_skips_vectors_when_collection_absent():
    """Regression for #505: on a fresh stack nothing has ever been indexed, so
    the shared Milvus collection doesn't exist. Deleting a partition must still
    drop the relational rows without querying (and 500-ing on) the missing
    collection."""
    prepo = FakePartitionRepo(existing={"p1"})

    class ExplodingVectorStore(FakeVectorStore):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self.delete_called = False

        async def query_ids_by_filter(self, collection, filters):
            raise AssertionError("must not query a collection that doesn't exist")

        async def delete(self, ids, collection="default") -> int:
            self.delete_called = True
            raise AssertionError("must not delete vectors when collection doesn't exist")

        async def delete_by_filter(self, filters) -> int:
            self.delete_called = True
            raise AssertionError("must not delete vectors when collection doesn't exist")

    vstore = ExplodingVectorStore(exists=False)
    await _svc(prepo=prepo, vstore=vstore).delete_partition("p1")
    assert prepo.deleted == ["p1"]
    assert vstore.deleted_ids == []
    assert vstore.delete_called is False


@pytest.mark.asyncio
async def test_delete_partition_cancels_active_indexing_tasks_before_cleanup():
    from unittest.mock import AsyncMock, MagicMock, patch

    prepo = FakePartitionRepo(existing={"p1"})
    ref = asyncio.get_running_loop().create_future()
    ref.set_result(None)
    tsm = MagicMock()
    tsm.get_matching_active_task_refs_v2 = MagicMock()
    tsm.get_matching_active_task_refs_v2.remote = AsyncMock(return_value={"task-1": {"ref": ref}})
    tsm.set_state = MagicMock()
    tsm.set_state.remote = AsyncMock(return_value=None)
    tsm.set_cancelled_if_active = MagicMock()
    tsm.set_cancelled_if_active.remote = AsyncMock(return_value=True)
    tsm.finish_cancellation = MagicMock()
    tsm.finish_cancellation.remote = AsyncMock(return_value=True)

    with patch("ray.cancel") as cancel:
        await _svc(prepo=prepo, tsm=tsm).delete_partition("p1")

    tsm.get_matching_active_task_refs_v2.remote.assert_called_once_with(partition="p1", file_id=None)
    cancel.assert_called_once_with(ref, recursive=True)
    tsm.set_cancelled_if_active.remote.assert_any_call("task-1")
    tsm.finish_cancellation.remote.assert_awaited_once_with("task-1")


class _CallbackJobs:
    """Records each pool-side drop of a partition's kept callbacks, in the order of the delete's steps."""

    def __init__(self, events: list, *, raises: bool = False) -> None:
        self.events = events
        self.calls: list[tuple] = []
        self._raises = raises

    async def drop_ray_callbacks_for(self, partition, file_id=None):
        self.calls.append((partition, file_id))
        self.events.append(("drop", partition))
        if self._raises:
            raise RuntimeError("postgres is down")
        return 1


class _DroppingGuardedOperation(_GuardedPartitionOperation):
    """A guard that drops the callbacks on the lock's own connection, as the Postgres one does."""

    def __init__(self, repo: GuardedPartitionRepo, name: str, *, raises: bool = False) -> None:
        super().__init__(repo, name)
        self._raises = raises

    async def drop_ray_callbacks(self, name: str) -> int:
        assert name == self._name
        self._repo.events.append(("guard_drop", name))
        if self._raises:
            raise RuntimeError("postgres is down")
        return 1


class _DroppingGuardedRepo(GuardedPartitionRepo):
    def __init__(self, existing: set[str] | None = None, *, events: list, raises: bool = False):
        super().__init__(existing, events=events)
        self._raises = raises

    @asynccontextmanager
    async def partition_operation_lock(self, name: str):
        self.events.append(("lock_enter", name))
        try:
            yield _DroppingGuardedOperation(self, name, raises=self._raises)
        finally:
            self.events.append(("lock_exit", name))


def _recording_cancel(monkeypatch, events: list) -> None:
    import services.orchestrators.partition_service as module

    async def cancel(_tsm, *, partition, timeout):
        events.append(("cancel", partition))
        return 0

    monkeypatch.setattr(module, "cancel_active_indexing_tasks", cancel)


@pytest.mark.asyncio
async def test_delete_partition_drops_its_kept_callbacks_around_the_cancel_inside_the_lock(monkeypatch):
    """A partition's delete sends no callback for its tasks (#1535), whatever the cancel did to them."""
    events: list[tuple[str, str]] = []
    _recording_cancel(monkeypatch, events)
    jobs = _CallbackJobs(events)
    prepo = LockingPartitionRepo(existing={"p1"}, events=events)

    await _svc(prepo=prepo, tsm=object(), job_repo=jobs).delete_partition("p1")

    assert events == [
        ("lock_enter", "p1"),
        ("drop", "p1"),
        ("cancel", "p1"),
        ("drop", "p1"),
        ("repo_delete", "p1"),
        ("lock_exit", "p1"),
    ]
    assert jobs.calls == [("p1", None), ("p1", None)]


@pytest.mark.asyncio
async def test_delete_partition_drops_its_callbacks_on_the_lock_connection(monkeypatch):
    """Not from the pool: with the lock's connection held, another could wait for ever."""
    events: list[tuple[str, str]] = []
    _recording_cancel(monkeypatch, events)
    jobs = _CallbackJobs(events)
    prepo = _DroppingGuardedRepo(existing={"p1"}, events=events)

    await _svc(prepo=prepo, tsm=object(), job_repo=jobs).delete_partition("p1")

    assert events == [
        ("lock_enter", "p1"),
        ("guard_exists", "p1"),
        ("guard_drop", "p1"),
        ("cancel", "p1"),
        ("guard_drop", "p1"),
        ("guard_delete", "p1"),
        ("lock_exit", "p1"),
    ]
    assert jobs.calls == []


@pytest.mark.asyncio
async def test_delete_partition_with_an_operation_that_cannot_drop_drops_none_from_the_pool(monkeypatch):
    events: list[tuple[str, str]] = []
    _recording_cancel(monkeypatch, events)
    jobs = _CallbackJobs(events)
    prepo = GuardedPartitionRepo(existing={"p1"}, events=events)

    await _svc(prepo=prepo, tsm=object(), job_repo=jobs).delete_partition("p1")

    assert jobs.calls == []
    assert prepo.deleted == ["p1"]


@pytest.mark.asyncio
@pytest.mark.parametrize("guarded", [False, True])
async def test_delete_partition_still_deletes_when_dropping_its_callbacks_fails(monkeypatch, guarded):
    """Best effort, like every job-history write: the delete must not fail on it."""
    events: list[tuple[str, str]] = []
    _recording_cancel(monkeypatch, events)
    if guarded:
        prepo = _DroppingGuardedRepo(existing={"p1"}, events=events, raises=True)
    else:
        prepo = LockingPartitionRepo(existing={"p1"}, events=events)

    await _svc(prepo=prepo, tsm=object(), job_repo=_CallbackJobs(events, raises=True)).delete_partition("p1")

    assert prepo.deleted == ["p1"]
    assert sum(name in {"drop", "guard_drop"} for name, _ in events) == 2


@pytest.mark.asyncio
async def test_delete_partition_without_ray_drops_no_callbacks():
    """The queue backend has no task-state actor, and its cancel sends nothing already."""
    jobs = _CallbackJobs([])
    prepo = FakePartitionRepo(existing={"p1"})

    await _svc(prepo=prepo, job_repo=jobs).delete_partition("p1")

    assert jobs.calls == []
    assert prepo.deleted == ["p1"]


@pytest.mark.asyncio
async def test_delete_partition_uses_legacy_task_state_lookup_when_matching_api_missing():
    from unittest.mock import AsyncMock, MagicMock, patch

    prepo = FakePartitionRepo(existing={"p1"})
    vstore = FakeVectorStore()
    ref = asyncio.get_running_loop().create_future()
    ref.set_result(None)
    tsm = MagicMock()
    del tsm.get_matching_active_task_refs_v2
    tsm.get_all_info = MagicMock()
    tsm.get_all_info.remote = AsyncMock(
        return_value={
            "task-1": {
                "state": "SERIALIZING",
                "details": {"partition": "p1", "file_id": "f1"},
            },
            "other": {
                "state": "SERIALIZING",
                "details": {"partition": "p2", "file_id": "f2"},
            },
        }
    )
    tsm.get_object_ref = MagicMock()
    tsm.get_object_ref.remote = AsyncMock(return_value={"ref": ref})
    tsm.set_state = MagicMock()
    tsm.set_state.remote = AsyncMock(return_value=None)
    tsm.set_cancelled_if_active = MagicMock()
    tsm.set_cancelled_if_active.remote = AsyncMock(return_value=True)
    tsm.finish_cancellation = MagicMock()
    tsm.finish_cancellation.remote = AsyncMock(return_value=True)

    with patch("ray.cancel") as cancel:
        await _svc(prepo=prepo, vstore=vstore, tsm=tsm).delete_partition("p1")

    tsm.get_all_info.remote.assert_called_once_with()
    tsm.get_object_ref.remote.assert_called_once_with("task-1")
    cancel.assert_called_once_with(ref, recursive=True)
    tsm.set_cancelled_if_active.remote.assert_any_call("task-1")
    tsm.finish_cancellation.remote.assert_awaited_once_with("task-1")
    assert vstore.deleted_filters == [{"partition": "p1"}, {"partition": "p1"}]
    assert prepo.deleted == ["p1"]


@pytest.mark.asyncio
async def test_delete_partition_does_not_cleanup_when_cancelled_task_does_not_settle():
    from unittest.mock import AsyncMock, MagicMock, patch

    prepo = FakePartitionRepo(existing={"p1"})
    vstore = FakeVectorStore()
    ref = asyncio.get_running_loop().create_future()
    tsm = MagicMock()
    tsm.get_matching_active_task_refs_v2 = MagicMock()
    tsm.get_matching_active_task_refs_v2.remote = AsyncMock(return_value={"task-1": {"ref": ref}})
    tsm.set_state = MagicMock()
    tsm.set_state.remote = AsyncMock(return_value=None)

    with pytest.raises(TimeoutError, match="settle after cancellation request"), patch("ray.cancel") as cancel:
        await _svc(prepo=prepo, vstore=vstore, tsm=tsm, task_cancel_timeout=0.01).delete_partition("p1")

    assert cancel.call_count >= 1
    tsm.set_state.remote.assert_not_called()
    assert vstore.deleted_filters == []
    assert prepo.deleted == []


@pytest.mark.asyncio
async def test_delete_partition_marks_stale_ref_less_task_failed_before_cleanup():
    from unittest.mock import AsyncMock, MagicMock, patch

    prepo = FakePartitionRepo(existing={"p1"})
    vstore = FakeVectorStore()
    tsm = MagicMock()
    tsm.get_matching_active_task_refs_v2 = MagicMock()
    tsm.get_matching_active_task_refs_v2.remote = AsyncMock(return_value={"task-1": {"ref": None}})
    tsm.set_failed_if_not_cancelled = MagicMock()
    tsm.set_failed_if_not_cancelled.remote = AsyncMock(return_value=True)
    tsm.set_state = MagicMock()
    tsm.set_state.remote = AsyncMock(return_value=None)

    with patch("ray.cancel") as cancel:
        await _svc(prepo=prepo, vstore=vstore, tsm=tsm, task_cancel_timeout=0.01).delete_partition("p1")

    cancel.assert_not_called()
    tsm.set_failed_if_not_cancelled.remote.assert_called_once()
    tsm.set_state.remote.assert_not_called()
    assert vstore.deleted_filters == [{"partition": "p1"}, {"partition": "p1"}]
    assert prepo.deleted == ["p1"]


@pytest.mark.asyncio
async def test_delete_partition_keeps_rows_if_vector_store_delete_fails():
    prepo = FakePartitionRepo(existing={"p1"})

    class FailingVectorStore(FakeVectorStore):
        async def delete_by_filter(self, filters) -> int:
            raise Exception("Milvus connection failed")

    vstore = FailingVectorStore(ids=["c1", "c2"])

    with pytest.raises(Exception, match="Milvus connection failed"):
        await _svc(prepo=prepo, vstore=vstore).delete_partition("p1")

    assert prepo.deleted == []


@pytest.mark.asyncio
async def test_delete_partition_reports_failure_when_post_delete_cleanup_fails():
    prepo = FakePartitionRepo(existing={"p1"})

    class FailingSecondSweepVectorStore(FakeVectorStore):
        async def delete_by_filter(self, filters) -> int:
            self.deleted_filters.append(dict(filters))
            if len(self.deleted_filters) == 2:
                raise Exception("Milvus connection failed")
            return 1

    vstore = FailingSecondSweepVectorStore()

    with pytest.raises(Exception, match="Milvus connection failed"):
        await _svc(prepo=prepo, vstore=vstore).delete_partition("p1")

    assert prepo.deleted == ["p1"]
    assert vstore.deleted_filters == [{"partition": "p1"}, {"partition": "p1"}]


# --------------------------------------------------------------------------- #
# delete_partition: uploaded originals
# --------------------------------------------------------------------------- #


class RecordingCleaner:
    """Stands in for OriginalsCleaner: lists a partition's sources, records the deletes."""

    def __init__(self, sources=("/data/1_a.pdf", "/data/2_b.pdf"), *, events=None, release=None):
        self.sources = list(sources)
        self.events = events if events is not None else []
        self.release = release
        self.deleted: list[list[str]] = []

    async def originals_in_partition(self, partition, list_originals=None):
        self.events.append("sources")
        if list_originals is not None:
            return await list_originals(partition)
        return list(self.sources)

    async def delete_unreferenced(self, sources):
        if self.release is not None:
            await self.release.wait()
        self.deleted.append(list(sources))
        self.events.append("originals")
        return len(sources)


class RecordingPartitionRepo(FakePartitionRepo):
    def __init__(self, existing, events, *, fail=False):
        super().__init__(existing)
        self.events = events
        self.fail = fail

    async def delete_partition(self, name: str) -> bool:
        if self.fail:
            raise ConnectionError("catalog down")
        self.events.append("rows")
        return await super().delete_partition(name)


async def _cleanups_settle(svc: PartitionService) -> None:
    await asyncio.gather(*list(svc._original_cleanups))


@pytest.mark.asyncio
async def test_delete_partition_reads_its_originals_before_the_rows_and_deletes_them_after():
    events: list[str] = []
    cleaner = RecordingCleaner(events=events)
    svc = _svc(prepo=RecordingPartitionRepo({"p1"}, events), cleaner=cleaner)

    await svc.delete_partition("p1")
    await _cleanups_settle(svc)

    assert events == ["sources", "rows", "originals"]
    assert cleaner.deleted == [["/data/1_a.pdf", "/data/2_b.pdf"]]
    assert svc._original_cleanups == set()


@pytest.mark.asyncio
async def test_delete_partition_reads_its_originals_on_the_lock_connection():
    class Guard:
        """The operation lock's connection: a read on the pool could wait for ever while it's held."""

        def __init__(self):
            self.listed: list[str] = []

        async def list_partition_originals(self, name):
            self.listed.append(name)
            return ["/data/held.pdf"]

    guard = Guard()

    class LockingRepo(FakePartitionRepo):
        @asynccontextmanager
        async def partition_operation_lock(self, name):
            yield guard

    cleaner = RecordingCleaner()
    svc = _svc(prepo=LockingRepo({"p1"}), cleaner=cleaner)

    await svc.delete_partition("p1")
    await _cleanups_settle(svc)

    assert guard.listed == ["p1"]
    assert cleaner.deleted == [["/data/held.pdf"]]


@pytest.mark.asyncio
async def test_delete_partition_does_not_wait_for_its_originals():
    release = asyncio.Event()
    cleaner = RecordingCleaner(release=release)
    svc = _svc(prepo=FakePartitionRepo({"p1"}), cleaner=cleaner)

    # Times out, rather than hangs, if the delete waits for the cleanup.
    await asyncio.wait_for(svc.delete_partition("p1"), timeout=5)

    assert cleaner.deleted == [] and len(svc._original_cleanups) == 1
    release.set()
    await _cleanups_settle(svc)
    assert cleaner.deleted == [["/data/1_a.pdf", "/data/2_b.pdf"]]


@pytest.mark.asyncio
async def test_a_failed_row_delete_keeps_the_originals():
    events: list[str] = []
    cleaner = RecordingCleaner(events=events)
    svc = _svc(prepo=RecordingPartitionRepo({"p1"}, events, fail=True), cleaner=cleaner)

    with pytest.raises(ConnectionError):
        await svc.delete_partition("p1")

    assert svc._original_cleanups == set()
    assert cleaner.deleted == []


@pytest.mark.asyncio
async def test_the_originals_go_even_when_the_leftover_vector_cleanup_fails():
    class FailingSecondSweepVectorStore(FakeVectorStore):
        async def delete_by_filter(self, filters) -> int:
            self.deleted_filters.append(dict(filters))
            if len(self.deleted_filters) == 2:
                raise Exception("Milvus connection failed")
            return 1

    cleaner = RecordingCleaner()
    svc = _svc(prepo=FakePartitionRepo({"p1"}), vstore=FailingSecondSweepVectorStore(), cleaner=cleaner)

    with pytest.raises(Exception, match="Milvus connection failed"):
        await svc.delete_partition("p1")
    await _cleanups_settle(svc)

    assert cleaner.deleted == [["/data/1_a.pdf", "/data/2_b.pdf"]]


@pytest.mark.asyncio
async def test_a_partition_without_originals_starts_no_cleanup():
    cleaner = RecordingCleaner(sources=())
    svc = _svc(prepo=FakePartitionRepo({"p1"}), cleaner=cleaner)

    await svc.delete_partition("p1")

    assert svc._original_cleanups == set()
    assert cleaner.deleted == []


@pytest.mark.asyncio
async def test_the_refused_default_partition_reads_no_originals():
    cleaner = RecordingCleaner()
    with pytest.raises(ConflictError):
        await _svc(prepo=FakePartitionRepo({"default"}), cleaner=cleaner).delete_partition("default")
    assert cleaner.events == []


# --------------------------------------------------------------------------- #
# file / chunk reads
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_list_files_missing_partition_404():
    with pytest.raises(PartitionNotFoundError):
        await _svc(prepo=FakePartitionRepo(set())).list_files("nope")


@pytest.mark.asyncio
async def test_list_files_empty_listing_returns_empty_list():
    svc = _svc(prepo=FakePartitionRepo({"p"}), drepo=FakeDocumentRepo(listing={}))
    assert await svc.list_files("p") == []


@pytest.mark.asyncio
async def test_list_files_pushes_degraded_stage_filter_to_catalog() -> None:
    repo = FakeDocumentRepo(listing={"files": [{"file_id": "f1", "degraded_stages": ["caption"]}]})
    svc = _svc(prepo=FakePartitionRepo({"p"}), drepo=repo)

    files = await svc.list_files("p", limit=20, degraded_stage="caption")

    assert files == [{"file_id": "f1", "degraded_stages": ["caption"]}]
    assert repo.list_calls == [{"partition": "p", "limit": 20, "degraded_stage": "caption"}]


@pytest.mark.asyncio
async def test_get_file_metadata_reads_the_authoritative_catalog_row() -> None:
    metadata = {"filename": "catalog.pdf", "degraded_stages": ["caption"]}
    svc = _svc(drepo=FakeDocumentRepo(files={("f", "p")}, metadata=metadata))

    assert await svc.get_file_metadata("p", "f") == metadata


@pytest.mark.asyncio
async def test_get_file_metadata_rejects_a_missing_catalog_row() -> None:
    svc = _svc(drepo=FakeDocumentRepo(metadata=None))

    with pytest.raises(NotFoundError) as exc_info:
        await svc.get_file_metadata("p", "missing")

    assert exc_info.value.status_code == 404


@pytest.mark.asyncio
async def test_get_file_topic_tags_returns_stored_tags_in_order() -> None:
    """Stored tag rows survive the read path in their stored order."""
    trepo = FakeTopicTagRepo(
        rows=[
            {"document_id": "f", "partition": "p", "tag": "finance"},
            {"document_id": "f", "partition": "p", "tag": "risk"},
        ]
    )
    svc = _svc(trepo=trepo)

    assert await svc.get_file_topic_tags("p", "f") == ["finance", "risk"]
    assert trepo.calls == [("f", "p")]


@pytest.mark.asyncio
async def test_get_file_topic_tags_returns_empty_when_untagged() -> None:
    """A file with no stored tags reads back as an empty list."""
    svc = _svc(trepo=FakeTopicTagRepo(rows=[]))

    assert await svc.get_file_topic_tags("p", "f") == []


@pytest.mark.asyncio
async def test_get_file_topic_tags_returns_empty_without_a_repo() -> None:
    """A service built without a topic-tag repo answers [] instead of failing."""
    assert await _svc(trepo=None).get_file_topic_tags("p", "f") == []


@pytest.mark.asyncio
async def test_get_file_topic_tags_propagates_repository_errors() -> None:
    """Repository failures surface as-is, never masked as 'no tags'."""
    svc = _svc(trepo=FakeTopicTagRepo(error=RuntimeError("db down")))

    with pytest.raises(RuntimeError, match="db down"):
        await svc.get_file_topic_tags("p", "f")


@pytest.mark.asyncio
async def test_get_file_chunks_missing_file_404():
    svc = _svc(drepo=FakeDocumentRepo(files=set()))
    with pytest.raises(NotFoundError) as ei:
        await svc.get_file_chunks("p", "f")
    assert ei.value.status_code == 404


@pytest.mark.asyncio
async def test_get_file_chunks_strips_text_keeps_id_and_caps_limit():
    rows = [
        {
            "_id": str(i),
            "text": "body",
            "page": i,
            "partition": "p",
            "file_id": "f",
            "vector": [0.1, 0.2],
            "_openrag_indexing_task_id": "task-1",
        }
        for i in range(5)
    ]
    vstore = FakeVectorStore(rows=rows)
    svc = _svc(
        drepo=FakeDocumentRepo(files={("f", "p")}),
        vstore=vstore,
    )
    out = await svc.get_file_chunks("p", "f", limit=3)
    assert len(out) == 3
    assert all("text" not in r for r in out)
    assert all("vector" not in r for r in out)
    assert all("_id" in r for r in out)
    assert all("_openrag_indexing_task_id" not in r for r in out)
    assert vstore.last_output_fields == ["_id", "page", "indexed_at", "_openrag_indexing_task_id"]


@pytest.mark.asyncio
async def test_list_all_chunks_excludes_vector_when_no_embedding():
    rows = [
        {
            "text": "t",
            "_id": "1",
            "partition": "p",
            "vector": [0.1, 0.2],
            "_openrag_indexing_task_id": "task-1",
        }
    ]
    svc = _svc(prepo=FakePartitionRepo({"p"}), vstore=FakeVectorStore(rows=rows))
    out = await svc.list_all_chunks("p", include_embedding=False)
    assert out[0]["content"] == "t"
    assert "vector" not in out[0]["metadata"]
    assert "text" not in out[0]["metadata"]
    assert "_openrag_indexing_task_id" not in out[0]["metadata"]


def _embedder_config(**fields: str | None):
    """A config whose embedder endpoints own the given dense fields."""
    return SimpleNamespace(
        models=SimpleNamespace(embedder={name: SimpleNamespace(vector_field=field) for name, field in fields.items()})
    )


@pytest.mark.asyncio
async def test_list_all_chunks_stringifies_vector_when_included():
    rows = [{"text": "t", "_id": "1", "partition": "p", "vector_e5": [0.1, 0.2]}]
    svc = _svc(
        prepo=FakePartitionRepo({"p"}, embedders={"p": "e5"}),
        vstore=FakeVectorStore(rows=rows),
        config=_embedder_config(e5="vector_e5"),
    )
    out = await svc.list_all_chunks("p", include_embedding=True)
    assert isinstance(out[0]["metadata"]["vector"], str)


@pytest.mark.asyncio
async def test_list_all_chunks_exports_the_partitions_own_vector_not_a_leftover():
    """A swap leaves the old embedder's vector in place, so rows carry two."""
    rows = [{"text": "t", "_id": "1", "partition": "p", "vector_old": [9.0], "vector_e5": [0.1, 0.2]}]
    svc = _svc(
        prepo=FakePartitionRepo({"p"}, embedders={"p": "e5"}),
        vstore=FakeVectorStore(rows=rows),
        config=_embedder_config(e5="vector_e5", old="vector_old"),
    )

    out = await svc.list_all_chunks("p", include_embedding=True)

    assert out[0]["metadata"]["vector"] == str([0.1, 0.2])


@pytest.mark.asyncio
async def test_list_all_chunks_omits_the_vector_when_the_field_is_unresolvable():
    """Better no embedding than one from a field nothing searches."""
    rows = [{"text": "t", "_id": "1", "partition": "p", "vector_e5": [0.1, 0.2]}]
    svc = _svc(
        prepo=FakePartitionRepo({"p"}, embedders={"p": "gone"}),
        vstore=FakeVectorStore(rows=rows),
        config=_embedder_config(e5="vector_e5"),
    )

    out = await svc.list_all_chunks("p", include_embedding=True)

    assert "vector" not in out[0]["metadata"]


async def test_list_all_chunks_without_file_id_filters_partition_only():
    vstore = FakeVectorStore(rows=[{"text": "t", "_id": "1", "partition": "p"}])
    svc = _svc(prepo=FakePartitionRepo({"p"}), vstore=vstore)
    await svc.list_all_chunks("p", include_embedding=False)
    assert vstore.last_chunk_filters == {"partition": "p"}


@pytest.mark.asyncio
async def test_list_all_chunks_scopes_to_file_id_when_given():
    """file_id is pushed down to the vector store so the detail view is O(file)."""
    vstore = FakeVectorStore(rows=[{"text": "t", "_id": "1", "partition": "p", "file_id": "f-123"}])
    svc = _svc(prepo=FakePartitionRepo({"p"}), vstore=vstore)
    await svc.list_all_chunks("p", include_embedding=False, file_id="f-123")
    assert vstore.last_chunk_filters == {"partition": "p", "file_id": "f-123"}


async def test_list_all_chunks_applies_limit():
    rows = [{"text": str(i), "_id": str(i), "partition": "p"} for i in range(5)]
    svc = _svc(prepo=FakePartitionRepo({"p"}), vstore=FakeVectorStore(rows=rows))
    out = await svc.list_all_chunks("p", include_embedding=False, limit=2)
    assert len(out) == 2


async def test_list_all_chunks_rejects_negative_limit():
    rows = [{"text": str(i), "_id": str(i), "partition": "p"} for i in range(5)]
    svc = _svc(prepo=FakePartitionRepo({"p"}), vstore=FakeVectorStore(rows=rows))
    with pytest.raises(ValidationError) as ei:
        await svc.list_all_chunks("p", include_embedding=False, limit=-1)
    assert ei.value.status_code == 422


@pytest.mark.asyncio
async def test_get_file_chunks_rejects_negative_limit():
    rows = [{"_id": str(i), "text": "body", "partition": "p", "file_id": "f"} for i in range(5)]
    svc = _svc(
        drepo=FakeDocumentRepo(files={("f", "p")}),
        vstore=FakeVectorStore(rows=rows),
    )
    with pytest.raises(ValidationError) as ei:
        await svc.get_file_chunks("p", "f", limit=-1)
    assert ei.value.status_code == 422


# --------------------------------------------------------------------------- #
# membership
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_list_members_missing_partition_404():
    with pytest.raises(PartitionNotFoundError):
        await _svc(prepo=FakePartitionRepo(set())).list_members("x")


@pytest.mark.asyncio
async def test_list_member_candidates_excludes_existing_members():
    candidate_rows = [
        {"user_id": 1, "display_name": "Partition owner"},
        {"user_id": 2, "display_name": "Sam"},
        {"user_id": 3, "display_name": "Sam"},
    ]
    mrepo = FakeMembershipRepo(
        {(1, "p"), (3, "p")},
        candidate_rows=candidate_rows,
    )
    svc = _svc(
        prepo=FakePartitionRepo({"p"}),
        mrepo=mrepo,
    )

    assert await svc.list_member_candidates("p", search="  sam  ") == {
        "candidates": [{"user_id": 2, "display_name": "Sam"}],
        "limit": 25,
        "has_more": False,
        "next_cursor": None,
    }
    assert mrepo.candidate_calls == [
        {
            "partition": "p",
            "search_prefix": "sam",
            "search_user_id": None,
            "after_id": None,
            "limit": 26,
        }
    ]


@pytest.mark.asyncio
async def test_list_member_candidates_returns_bounded_page_with_continuation():
    candidate_rows = [{"user_id": user_id, "display_name": f"User {user_id}"} for user_id in range(1, 102)]
    mrepo = FakeMembershipRepo(candidate_rows=candidate_rows)
    svc = _svc(
        prepo=FakePartitionRepo({"p"}),
        mrepo=mrepo,
    )

    page = await svc.list_member_candidates("p", search="User", cursor=10, limit=20)

    assert [candidate["user_id"] for candidate in page["candidates"]] == list(range(11, 31))
    assert page == {
        "candidates": candidate_rows[10:30],
        "limit": 20,
        "has_more": True,
        "next_cursor": 30,
    }
    assert mrepo.candidate_calls == [
        {
            "partition": "p",
            "search_prefix": "User",
            "search_user_id": None,
            "after_id": 10,
            "limit": 21,
        }
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("search", [None, "", "  ", "sa"])
async def test_list_member_candidates_requires_a_targeted_search(search):
    svc = _svc(prepo=FakePartitionRepo({"p"}))

    with pytest.raises(ValidationError):
        await svc.list_member_candidates("p", search=search)


@pytest.mark.asyncio
async def test_list_member_candidates_searches_numeric_id_and_name_prefix():
    candidate = {"user_id": 42, "display_name": "Unrelated name"}
    mrepo = FakeMembershipRepo(candidate_rows=[candidate])
    svc = _svc(prepo=FakePartitionRepo({"p"}), mrepo=mrepo)

    assert await svc.list_member_candidates("p", search="0042") == {
        "candidates": [candidate],
        "limit": 25,
        "has_more": False,
        "next_cursor": None,
    }
    assert mrepo.candidate_calls[0]["search_user_id"] == 42
    assert mrepo.candidate_calls[0]["search_prefix"] == "0042"


@pytest.mark.asyncio
async def test_list_member_candidates_keeps_short_numeric_search_id_only():
    mrepo = FakeMembershipRepo()
    svc = _svc(prepo=FakePartitionRepo({"p"}), mrepo=mrepo)

    await svc.list_member_candidates("p", search="42")

    assert mrepo.candidate_calls[0]["search_user_id"] == 42
    assert mrepo.candidate_calls[0]["search_prefix"] is None


@pytest.mark.asyncio
async def test_list_member_candidates_uses_name_prefix_for_numeric_values_outside_id_range():
    mrepo = FakeMembershipRepo()
    svc = _svc(prepo=FakePartitionRepo({"p"}), mrepo=mrepo)

    await svc.list_member_candidates("p", search="2147483648")

    assert mrepo.candidate_calls[0]["search_user_id"] is None
    assert mrepo.candidate_calls[0]["search_prefix"] == "2147483648"


@pytest.mark.asyncio
async def test_list_member_candidates_treats_non_ascii_digits_as_a_name_prefix():
    mrepo = FakeMembershipRepo()
    svc = _svc(prepo=FakePartitionRepo({"p"}), mrepo=mrepo)

    await svc.list_member_candidates("p", search="١٢٣")

    assert mrepo.candidate_calls[0]["search_user_id"] is None
    assert mrepo.candidate_calls[0]["search_prefix"] == "١٢٣"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("search", "cursor"),
    [
        ("User", 2_147_483_648),
        ("User", -1),
    ],
)
async def test_list_member_candidates_rejects_ids_outside_postgres_range(search, cursor):
    svc = _svc(prepo=FakePartitionRepo({"p"}))

    with pytest.raises(ValidationError):
        await svc.list_member_candidates("p", search=search, cursor=cursor)


@pytest.mark.asyncio
async def test_list_members_does_not_lookup_user_identities():
    mrepo = FakeMembershipRepo(members={(9, "p")})
    urepo = FakeUserRepo({9})
    svc = _svc(prepo=FakePartitionRepo({"p"}), mrepo=mrepo, urepo=urepo)

    members = await svc.list_members("p")

    assert members == [{"user_id": 9, "role": "viewer"}]
    assert urepo.requested_user_id_batches == []


@pytest.mark.asyncio
async def test_list_members_with_identities_uses_one_lookup():
    mrepo = FakeMembershipRepo(members={(9, "p"), (10, "p")})
    urepo = FakeUserRepo(
        {9, 10},
        display_names={9: "Alice", 10: "Bob"},
        emails={9: "alice@example.com", 10: "bob@example.com"},
    )
    svc = _svc(prepo=FakePartitionRepo({"p"}), mrepo=mrepo, urepo=urepo)
    members = await svc.list_members_with_identities("p")
    assert {member["user_id"]: member for member in members} == {
        9: {
            "user_id": 9,
            "role": "viewer",
            "display_name": "Alice",
            "email": "alice@example.com",
        },
        10: {
            "user_id": 10,
            "role": "viewer",
            "display_name": "Bob",
            "email": "bob@example.com",
        },
    }
    assert len(urepo.requested_user_id_batches) == 1
    assert set(urepo.requested_user_id_batches[0]) == {9, 10}


@pytest.mark.asyncio
async def test_list_members_missing_user_display_name_is_none():
    mrepo = FakeMembershipRepo(members={(9, "p")})
    urepo = FakeUserRepo(set())  # user_id 9 no longer exists
    svc = _svc(prepo=FakePartitionRepo({"p"}), mrepo=mrepo, urepo=urepo)
    members = await svc.list_members_with_identities("p")
    assert members[0]["display_name"] is None
    assert members[0]["email"] is None


@pytest.mark.asyncio
async def test_add_member_checks_partition_and_user():
    mrepo = FakeMembershipRepo()
    svc = _svc(
        prepo=FakePartitionRepo({"p"}),
        mrepo=mrepo,
        urepo=FakeUserRepo({9}),
    )
    await svc.add_member("p", 9, "editor")
    assert mrepo.added == [("p", 9, "editor")]


@pytest.mark.asyncio
async def test_add_member_rejects_existing_membership_without_changing_role():
    mrepo = FakeMembershipRepo(add_result=False)
    svc = _svc(
        prepo=FakePartitionRepo({"p"}),
        mrepo=mrepo,
        urepo=FakeUserRepo({9}),
    )

    with pytest.raises(ConflictError) as error:
        await svc.add_member("p", 9, "editor")

    assert error.value.code == "PARTITION_MEMBER_EXISTS"
    assert "PATCH /partition/p/users/9" in error.value.message


@pytest.mark.asyncio
async def test_add_member_unknown_user_404():
    svc = _svc(prepo=FakePartitionRepo({"p"}), urepo=FakeUserRepo(set()))
    with pytest.raises(UserNotFoundError):
        await svc.add_member("p", 123, "viewer")


@pytest.mark.asyncio
async def test_remove_member_requires_existing_membership():
    svc = _svc(
        prepo=FakePartitionRepo({"p"}),
        mrepo=FakeMembershipRepo(members=set()),
        urepo=FakeUserRepo({9}),
    )
    with pytest.raises(NotFoundError) as ei:
        await svc.remove_member("p", 9)
    assert ei.value.code == "MEMBERSHIP_NOT_FOUND"


@pytest.mark.asyncio
async def test_update_role_success():
    mrepo = FakeMembershipRepo(members={(9, "p")})
    svc = _svc(prepo=FakePartitionRepo({"p"}), mrepo=mrepo, urepo=FakeUserRepo({9}))
    await svc.update_role("p", 9, "owner")
    assert mrepo.role_updates == [("p", 9, "owner")]


@pytest.mark.asyncio
async def test_remove_last_owner_is_refused_with_409():
    # Without an owner nobody can manage the partition's members any more
    # (short of SUPER_ADMIN_MODE), so the last owner cannot leave.
    mrepo = FakeMembershipRepo(members={(1, "default"), (9, "default")}, owners={(1, "default")})
    svc = _svc(prepo=FakePartitionRepo({"default"}), mrepo=mrepo, urepo=FakeUserRepo({1, 9}))

    with pytest.raises(ConflictError) as ei:
        await svc.remove_member("default", 1)

    assert ei.value.status_code == 409
    assert ei.value.code == "LAST_PARTITION_OWNER"
    assert mrepo.removed == []


@pytest.mark.asyncio
async def test_remove_owner_when_another_owner_remains():
    mrepo = FakeMembershipRepo(members={(1, "p"), (9, "p")}, owners={(1, "p"), (9, "p")})
    svc = _svc(prepo=FakePartitionRepo({"p"}), mrepo=mrepo, urepo=FakeUserRepo({1, 9}))

    await svc.remove_member("p", 1)

    assert mrepo.removed == [("p", 1)]


@pytest.mark.asyncio
async def test_demote_last_owner_is_refused_with_409():
    mrepo = FakeMembershipRepo(members={(1, "p")}, owners={(1, "p")})
    svc = _svc(prepo=FakePartitionRepo({"p"}), mrepo=mrepo, urepo=FakeUserRepo({1}))

    with pytest.raises(ConflictError) as ei:
        await svc.update_role("p", 1, "editor")

    assert ei.value.code == "LAST_PARTITION_OWNER"
    assert mrepo.role_updates == []


@pytest.mark.asyncio
async def test_demote_owner_when_another_owner_remains():
    mrepo = FakeMembershipRepo(members={(1, "p"), (9, "p")}, owners={(1, "p"), (9, "p")})
    svc = _svc(prepo=FakePartitionRepo({"p"}), mrepo=mrepo, urepo=FakeUserRepo({1, 9}))

    await svc.update_role("p", 1, "viewer")

    assert mrepo.role_updates == [("p", 1, "viewer")]


# --------------------------------------------------------------------------- #
# relationships
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_get_related_files_delegates():
    out = await _svc().get_related_files("p", "rel-1")
    assert out == [{"file_id": "a", "relationship_id": "rel-1"}]


@pytest.mark.asyncio
async def test_get_file_ancestors_missing_file_404():
    svc = _svc(drepo=FakeDocumentRepo(files=set()))
    with pytest.raises(NotFoundError):
        await svc.get_file_ancestors("p", "f")


@pytest.mark.asyncio
async def test_get_file_ancestors_success():
    svc = _svc(drepo=FakeDocumentRepo(files={("f", "p")}))
    out = await svc.get_file_ancestors("p", "f")
    assert out[-1]["file_id"] == "f"


_OLD = datetime(2026, 12, 1, tzinfo=UTC)
_COMMITTED = datetime(2026, 12, 2, tzinfo=UTC)


def _version_rows(file_id: str, *, stale: int, current: int, legacy: int = 0) -> list[dict]:
    """Rows of one file: ``stale`` of an older version, ``current`` of the committed one, ``legacy`` unmarked."""

    def row(index: int, stamp: datetime | None) -> dict:
        marked = {"_openrag_indexing_task_id": "task", "indexed_at": stamp.isoformat()} if stamp else {}
        return {"_id": f"{file_id}-{index}", "text": "t", "page": index, "partition": "p", "file_id": file_id, **marked}

    rows = [row(i, _OLD) for i in range(stale)]
    rows += [row(stale + i, _COMMITTED) for i in range(current)]
    rows += [row(stale + current + i, None) for i in range(legacy)]
    return rows


async def test_get_file_chunks_lists_only_the_committed_version_and_limits_what_is_shown():
    vstore = FakeVectorStore(rows=_version_rows("f", stale=3, current=3, legacy=1))
    svc = _svc(drepo=FakeDocumentRepo(files={("f", "p")}, indexed={("p", "f"): _COMMITTED}), vstore=vstore)

    out = await svc.get_file_chunks("p", "f", limit=4)

    # The three older chunks are gone and don't use up the limit; the unmarked (legacy) chunk stays.
    assert [r["_id"] for r in out] == ["f-3", "f-4", "f-5", "f-6"]


async def test_get_file_chunks_keeps_everything_when_no_chunk_is_marked():
    rows = _version_rows("f", stale=0, current=0, legacy=3)
    repo = FakeDocumentRepo(files={("f", "p")}, indexed={("p", "f"): _COMMITTED})
    repo.get_indexed_documents = AsyncMock(side_effect=AssertionError("no marked chunk, no catalog read"))
    svc = _svc(drepo=repo, vstore=FakeVectorStore(rows=rows))

    assert len(await svc.get_file_chunks("p", "f")) == 3


async def test_list_all_chunks_judges_each_file_against_its_own_catalog_version():
    other = datetime(2026, 11, 1, tzinfo=UTC)
    rows = _version_rows("a", stale=2, current=1)
    # File b was committed at another time: chunks of the version a would call committed are stale for b.
    rows += [{**r, "file_id": "b", "_id": f"b-{i}"} for i, r in enumerate(_version_rows("a", stale=1, current=1))]
    repo = FakeDocumentRepo(files={("a", "p"), ("b", "p")}, indexed={("p", "a"): _COMMITTED, ("p", "b"): other})
    svc = _svc(prepo=FakePartitionRepo({"p"}), drepo=repo, vstore=FakeVectorStore(rows=rows))

    out = await svc.list_all_chunks("p", include_embedding=False)

    assert sorted(c["metadata"]["_id"] for c in out) == ["a-2"]


async def test_list_all_chunks_limit_counts_only_the_committed_version():
    vstore = FakeVectorStore(rows=_version_rows("f", stale=4, current=3))
    svc = _svc(
        prepo=FakePartitionRepo({"p"}),
        drepo=FakeDocumentRepo(files={("f", "p")}, indexed={("p", "f"): _COMMITTED}),
        vstore=vstore,
    )

    out = await svc.list_all_chunks("p", include_embedding=False, file_id="f", limit=2)

    assert [c["metadata"]["_id"] for c in out] == ["f-4", "f-5"]


def _replaced_during_the_first_read(vstore: FakeVectorStore, rows_after: list[dict]) -> list[dict]:
    """Make ``vstore`` hold ``rows_after`` once its first chunk read is answered; return the filters asked."""
    asked: list[dict] = []
    query = vstore.query_chunks_by_filter

    async def read(collection, filters, output_fields=None):
        asked.append(dict(filters))
        rows = await query(collection, filters, output_fields)
        vstore._rows = rows_after
        return rows

    vstore.query_chunks_by_filter = read
    return asked


async def test_list_all_chunks_reads_again_a_file_replaced_while_the_partition_was_read():
    """Its old chunks are stale by the time the catalog answers: without the second read the export omits it."""
    untouched = _version_rows("a", stale=0, current=2)
    vstore = FakeVectorStore(rows=untouched + _version_rows("b", stale=2, current=0))
    asked = _replaced_during_the_first_read(vstore, untouched + _version_rows("b", stale=0, current=3))
    repo = FakeDocumentRepo(indexed={("p", "a"): _COMMITTED, ("p", "b"): _COMMITTED})
    svc = _svc(prepo=FakePartitionRepo({"p"}), drepo=repo, vstore=vstore)

    out = await svc.list_all_chunks("p", include_embedding=False)

    assert [c["metadata"]["_id"] for c in out] == ["a-0", "a-1", "b-0", "b-1", "b-2"]
    # File a had nothing dropped, so only b is read again.
    assert asked == [{"partition": "p"}, {"partition": "p", "file_id": ["b"]}]


async def test_list_all_chunks_returns_the_whole_file_when_the_first_read_caught_part_of_its_replacement():
    """A large file is inserted in batches: the first one, already current, must not stand for the whole file."""
    vstore = FakeVectorStore(rows=_version_rows("f", stale=2, current=1))
    asked = _replaced_during_the_first_read(vstore, _version_rows("f", stale=2, current=3))
    svc = _svc(prepo=FakePartitionRepo({"p"}), drepo=FakeDocumentRepo(indexed={("p", "f"): _COMMITTED}), vstore=vstore)

    out = await svc.list_all_chunks("p", include_embedding=False)

    # Each chunk once: the second read replaces the first one's row, it isn't added to it.
    assert [c["metadata"]["_id"] for c in out] == ["f-2", "f-3", "f-4"]
    assert len(asked) == 2


async def test_list_all_chunks_reads_a_file_with_only_older_chunks_twice_and_no_more():
    vstore = FakeVectorStore(rows=_version_rows("f", stale=2, current=0))
    asked = _replaced_during_the_first_read(vstore, vstore._rows)
    svc = _svc(prepo=FakePartitionRepo({"p"}), drepo=FakeDocumentRepo(indexed={("p", "f"): _COMMITTED}), vstore=vstore)
    metric = "openrag_retrieval_stale_chunks_dropped_total"
    before = REGISTRY.get_sample_value(metric)

    assert await svc.list_all_chunks("p", include_embedding=False) == []

    assert len(asked) == 2
    assert REGISTRY.get_sample_value(metric) - before == 2, "the two chunks are counted once, not once per read"


def _counted_repo(**counts: int | None) -> FakeDocumentRepo:
    """A catalog of partition ``p`` listing each file at the committed version with its ``chunk_count``."""
    keys = {("p", file_id): count for file_id, count in counts.items()}
    return FakeDocumentRepo(indexed=dict.fromkeys(keys, _COMMITTED), chunk_counts=keys)


async def test_list_all_chunks_returns_the_whole_file_when_the_first_read_caught_part_of_its_first_upload():
    """No row is stale then: only the catalog's chunk count shows that the file is cut short."""
    vstore = FakeVectorStore(rows=_version_rows("f", stale=0, current=1))
    asked = _replaced_during_the_first_read(vstore, _version_rows("f", stale=0, current=3))
    svc = _svc(prepo=FakePartitionRepo({"p"}), drepo=_counted_repo(f=3), vstore=vstore)

    out = await svc.list_all_chunks("p", include_embedding=False)

    assert [c["metadata"]["_id"] for c in out] == ["f-0", "f-1", "f-2"]
    assert asked == [{"partition": "p"}, {"partition": "p", "file_id": ["f"]}]


@pytest.mark.parametrize("count", [3, None])
async def test_list_all_chunks_reads_once_a_complete_file_or_one_with_no_chunk_count(count):
    vstore = FakeVectorStore(rows=_version_rows("f", stale=0, current=3))
    asked = _replaced_during_the_first_read(vstore, vstore._rows)
    svc = _svc(prepo=FakePartitionRepo({"p"}), drepo=_counted_repo(f=count), vstore=vstore)

    assert len(await svc.list_all_chunks("p", include_embedding=False)) == 3

    assert len(asked) == 1


async def test_list_all_chunks_reads_stale_and_short_files_again_together():
    complete = _version_rows("a", stale=0, current=2)
    vstore = FakeVectorStore(
        rows=complete + _version_rows("b", stale=2, current=0) + _version_rows("c", stale=0, current=1)
    )
    asked = _replaced_during_the_first_read(
        vstore, complete + _version_rows("b", stale=0, current=2) + _version_rows("c", stale=0, current=2)
    )
    svc = _svc(prepo=FakePartitionRepo({"p"}), drepo=_counted_repo(a=2, b=2, c=2), vstore=vstore)

    out = await svc.list_all_chunks("p", include_embedding=False)

    assert [c["metadata"]["_id"] for c in out] == ["a-0", "a-1", "b-0", "b-1", "c-0", "c-1"]
    assert asked == [{"partition": "p"}, {"partition": "p", "file_id": ["b", "c"]}]


async def test_list_all_chunks_returns_a_file_still_short_after_one_more_read():
    """Chunks lost from the store must not be read for again and again, nor hide the ones left."""
    vstore = FakeVectorStore(rows=_version_rows("f", stale=0, current=2))
    asked = _replaced_during_the_first_read(vstore, vstore._rows)
    svc = _svc(prepo=FakePartitionRepo({"p"}), drepo=_counted_repo(f=3), vstore=vstore)

    out = await svc.list_all_chunks("p", include_embedding=False)

    assert [c["metadata"]["_id"] for c in out] == ["f-0", "f-1"]
    assert len(asked) == 2


async def test_drop_stale_chunk_rows_is_what_the_mcp_tools_use():
    rows = _version_rows("f", stale=2, current=2)
    svc = _svc(drepo=FakeDocumentRepo(indexed={("p", "f"): _COMMITTED}))

    kept = await svc.drop_stale_chunk_rows(rows, partition="p", file_id="f")

    assert [r["_id"] for r in kept] == ["f-2", "f-3"]
