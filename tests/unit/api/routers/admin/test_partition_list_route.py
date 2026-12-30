"""Authorization + shaping tests for ``GET /partition/`` (list_existant_partitions).

The list route was reworked to return per-partition stored config +
``document_count`` (via ``PartitionService.list_partition_summaries``). These
tests pin the security-relevant branch: a regular user must see summaries for
*only* their own partitions, while the super-admin ``"all"`` sentinel lists
every partition.
"""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from api.dependencies.auth import partitions_with_details, require_partition_viewer
from api.routers.admin import partitions
from core.utils.exceptions import NotFoundError
from di.providers import get_partition_service
from fastapi import FastAPI, HTTPException
from services.orchestrators.partition_service import PartitionService
from services.persistence.document_repo import PgDocumentRepository


def _summary(name: str, **overrides) -> dict:
    base = {
        "partition": name,
        "description": "",
        "embedder": "default",
        "indexation_preset": "default",
        "retrieval_preset": "default",
        "dimension": 1024,
        "chat_history_depth": 0,
        "chat_llm": None,
        "created_at": "2026-01-01T00:00:00+00:00",
        "document_count": 0,
    }
    base.update(overrides)
    return base


class _FakeService:
    """Minimal partition service exposing only what the list route calls."""

    def __init__(self, summaries: dict[str, dict]) -> None:
        """Seed the canned summaries and record per-file call sites."""
        self._summaries = summaries
        self.file_calls: list[dict] = []
        self.file_chunks: list[dict] = []
        self.file_chunk_calls: list[dict] = []
        self.topic_tags: list[str] = []
        self.topic_tag_calls: list[dict] = []
        self.files: list[dict] = []
        self.stored: dict = {}

    async def list_partition_summaries(self) -> dict[str, dict]:
        return self._summaries

    async def list_files(self, partition: str, limit: int | None = None, degraded_stage: str | None = None) -> list:
        self.file_calls.append({"partition": partition, "limit": limit, "degraded_stage": degraded_stage})
        return list(self.files)

    async def get_file_metadata(self, partition: str, file_id: str) -> dict:
        return {"filename": "catalog.pdf", "degraded_stages": ["caption"], **self.stored}

    async def file_exists(self, file_id: str, partition: str) -> bool:
        return True

    async def get_related_files(self, partition: str, relationship_id: str) -> list[dict]:
        return list(self.files)

    async def get_file_ancestors(self, partition: str, file_id: str, max_ancestor_depth=None) -> list[dict]:
        return list(self.files)

    async def get_file_topic_tags(self, partition: str, file_id: str) -> list[str]:
        """Record the lookup and replay the canned tags."""
        self.topic_tag_calls.append({"partition": partition, "file_id": file_id})
        return list(self.topic_tags)

    async def get_file_chunks(self, partition: str, file_id: str, limit: int = 2000) -> list:
        self.file_chunk_calls.append({"partition": partition, "file_id": file_id, "limit": limit})
        return self.file_chunks[:limit]


def _build_app(
    service: _FakeService | PartitionService,
    principal_partitions: list[dict],
    *,
    is_admin: bool = False,
) -> FastAPI:
    app = FastAPI()

    @app.get("/extract/{extract_id}", name="get_extract")
    async def _get_extract(extract_id: str):
        return {"extract_id": extract_id}

    @app.middleware("http")
    async def _set_user(request, call_next):
        request.state.user = {"id": 1, "is_admin": is_admin}
        return await call_next(request)

    app.include_router(partitions.router, prefix="/partition")
    app.dependency_overrides[partitions_with_details] = lambda: principal_partitions
    app.dependency_overrides[get_partition_service] = lambda: service
    app.dependency_overrides[require_partition_viewer] = lambda: {"partition": "legal", "role": "viewer"}
    return app


@pytest.mark.asyncio
async def test_list_returns_only_the_callers_partitions(async_client_factory):
    """A regular user gets summaries for only their partitions — never others."""
    summaries = {
        "legal": _summary("legal", document_count=3),
        "hr": _summary("hr", document_count=1),
        "secret": _summary("secret", document_count=9),  # NOT the caller's
    }
    principal = [
        {"partition": "legal", "role": "owner"},
        {"partition": "hr", "role": "viewer"},
    ]
    app = _build_app(_FakeService(summaries), principal)
    async with async_client_factory(app) as client:
        resp = await client.get("/partition/")

    assert resp.status_code == 200
    by_name = {r["partition"]: r for r in resp.json()["partitions"]}
    assert set(by_name) == {"legal", "hr"}  # no cross-partition leak
    assert "secret" not in by_name
    assert by_name["legal"]["role"] == "owner"  # caller's role surfaced
    assert by_name["hr"]["role"] == "viewer"
    assert by_name["legal"]["document_count"] == 3  # summary carried through


@pytest.mark.asyncio
async def test_super_admin_all_sentinel_lists_every_partition(async_client_factory):
    """The ``"all"`` sentinel returns every partition's summary — but only for an
    admin caller, since the all-expansion is gated on ``is_admin``."""
    summaries = {n: _summary(n) for n in ("legal", "hr", "secret")}
    principal = [{"partition": "all", "role": "owner"}]
    app = _build_app(_FakeService(summaries), principal, is_admin=True)
    async with async_client_factory(app) as client:
        resp = await client.get("/partition/")

    assert resp.status_code == 200
    assert {r["partition"] for r in resp.json()["partitions"]} == {"legal", "hr", "secret"}


@pytest.mark.asyncio
async def test_list_falls_back_when_summary_missing(async_client_factory):
    """A partition the caller holds but absent from summaries still appears with a
    zero ``document_count`` (the ``summaries.get(name) or {...}`` guard — no KeyError)."""
    app = _build_app(_FakeService({}), [{"partition": "ghost", "role": "editor"}])
    async with async_client_factory(app) as client:
        resp = await client.get("/partition/")

    assert resp.status_code == 200
    assert resp.json()["partitions"] == [
        {"partition": "ghost", "document_count": 0, "role": "editor"},
    ]


@pytest.mark.asyncio
async def test_file_list_accepts_a_bounded_degraded_stage_filter(async_client_factory) -> None:
    service = _FakeService({})
    app = _build_app(service, [])

    async with async_client_factory(app) as client:
        response = await client.get("/partition/legal", params={"limit": 20, "degraded_stage": "caption"})

    assert response.status_code == 200
    assert service.file_calls == [{"partition": "legal", "limit": 20, "degraded_stage": "caption"}]


@pytest.mark.asyncio
async def test_file_reads_do_not_show_where_a_file_is_stored(async_client_factory) -> None:
    service = _FakeService({})
    stored = {"object_key": "legacy/a.pdf", "source": "/d/a.pdf"}
    service.files = [{"partition": "legal", "file_id": "f1", **stored}]
    service.stored = stored
    app = _build_app(service, [])

    async with async_client_factory(app) as client:
        listed = (await client.get("/partition/legal")).json()["files"]
        detail = (await client.get("/partition/legal/file/f1")).json()["metadata"]
        related = (await client.get("/partition/legal/relationships/r1")).json()["files"]
        ancestors = (await client.get("/partition/legal/file/f1/ancestors")).json()["ancestors"]

    assert related and ancestors
    for metadata in (*listed, detail, *related, *ancestors):
        assert "object_key" not in metadata
        assert metadata["source"] == "/d/a.pdf"


@pytest.mark.asyncio
async def test_file_list_rejects_an_unbounded_degraded_stage(async_client_factory) -> None:
    service = _FakeService({})
    app = _build_app(service, [])

    async with async_client_factory(app) as client:
        response = await client.get("/partition/legal", params={"degraded_stage": "raw-provider-error"})

    assert response.status_code == 422
    assert service.file_calls == []


@pytest.mark.asyncio
async def test_file_detail_uses_authoritative_catalog_metadata(async_client_factory) -> None:
    """Chunk-stored stale columns are replaced by the catalog metadata and tags are read."""
    service = _FakeService({})
    service.file_chunks = [
        {
            "_id": "chunk-1",
            "filename": "stale-chunk-name.pdf",
            "page": 1,
            "vector": [0.1, 0.2],
            "text": "private chunk text",
        }
    ]
    app = _build_app(service, [])

    async with async_client_factory(app) as client:
        response = await client.get("/partition/legal/file/file-1")

    assert response.status_code == 200
    body = response.json()
    assert body["metadata"] == {
        "filename": "catalog.pdf",
        "page": 1,
        "degraded_stages": ["caption"],
    }
    assert body["documents"] == [
        {"link": "http://testserver/extract/chunk-1"},
    ]
    assert body["topic_tags"] == []
    assert service.topic_tag_calls == [{"partition": "legal", "file_id": "file-1"}]


@pytest.mark.asyncio
async def test_file_detail_with_zero_limit_skips_chunk_storage(async_client_factory) -> None:
    """A limit of 0 skips the vector-store round trip and still returns tags."""
    service = _FakeService({})
    service.file_chunks = [{"_id": "chunk-1", "filename": "stale.pdf"}]
    app = _build_app(service, [])

    async with async_client_factory(app) as client:
        response = await client.get("/partition/legal/file/file-1", params={"limit": 0})

    assert response.status_code == 200
    assert response.json() == {
        "metadata": {"filename": "catalog.pdf", "degraded_stages": ["caption"]},
        "documents": [],
        "topic_tags": [],
    }
    assert service.file_chunk_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [0, 2000])
@pytest.mark.parametrize("stale_metadata", [{}, {"partition": "old-partition", "indexed_at": "old-timestamp"}])
async def test_file_detail_preserves_catalog_columns(async_client_factory, limit, stale_metadata) -> None:
    """The real service stamps catalog columns onto metadata without merging chunk fields."""
    indexed_at = datetime(2026, 10, 1, tzinfo=UTC)
    file_metadata = {"filename": "catalog.pdf", **stale_metadata}
    pool = AsyncMock()
    pool.fetchval.return_value = True
    pool.fetchrow.return_value = {
        "file_metadata": file_metadata,
        "partition_name": "legal",
        "indexed_at": indexed_at,
    }
    vector_store = AsyncMock()
    vector_store.query_chunks_by_filter.return_value = [
        {"_id": "chunk-1", "page": 1, "partition": "stale-chunk-partition", "indexed_at": "stale-chunk-timestamp"}
    ]
    service = PartitionService(
        partition_repo=AsyncMock(),
        membership_repo=AsyncMock(),
        document_repo=PgDocumentRepository(lambda: pool),
        vector_store=vector_store,
        user_repo=AsyncMock(),
        collection="test",
    )
    app = _build_app(service, [])

    async with async_client_factory(app) as client:
        response = await client.get("/partition/legal/file/file-1", params={"limit": limit})

    assert response.status_code == 200
    assert response.json() == {
        "metadata": {
            "filename": "catalog.pdf",
            "partition": "legal",
            "indexed_at": indexed_at.isoformat(),
            **({"page": 1} if limit else {}),
        },
        "documents": [{"link": "http://testserver/extract/chunk-1"}] if limit else [],
        "topic_tags": [],
    }
    if not limit:
        vector_store.query_chunks_by_filter.assert_not_awaited()


@pytest.mark.asyncio
async def test_file_detail_includes_stored_topic_tags(async_client_factory) -> None:
    """Tags from the topic-tag repo are surfaced top-level on the detail response."""
    service = _FakeService({})
    service.topic_tags = ["finance", "risk"]
    app = _build_app(service, [])

    async with async_client_factory(app) as client:
        response = await client.get("/partition/legal/file/file-1")

    assert response.status_code == 200
    assert response.json()["topic_tags"] == ["finance", "risk"]
    assert service.topic_tag_calls == [{"partition": "legal", "file_id": "file-1"}]


@pytest.mark.asyncio
async def test_file_detail_still_requires_partition_viewer(async_client_factory) -> None:
    """Authorization is unchanged: a denied viewer gets 403 and no tags leak."""

    async def _deny() -> dict:
        """Deny the viewer dependency with a 403."""
        raise HTTPException(status_code=403, detail="Forbidden")

    service = _FakeService({})
    service.topic_tags = ["finance"]
    app = _build_app(service, [])
    app.dependency_overrides[require_partition_viewer] = _deny

    async with async_client_factory(app) as client:
        response = await client.get("/partition/legal/file/file-1")

    assert response.status_code == 403
    assert service.topic_tag_calls == []


@pytest.mark.asyncio
async def test_file_detail_does_not_mask_catalog_errors_with_empty_tags(async_client_factory) -> None:
    """A missing file still fails instead of returning 200 with empty tags."""

    class _MissingFileService(_FakeService):
        async def get_file_metadata(self, partition: str, file_id: str) -> dict:
            """Mimic the catalog raising for an unknown file."""
            raise NotFoundError("'file-1' not found in partition 'legal'", code="FILE_NOT_FOUND")

    app = _build_app(_MissingFileService({}), [])

    async with async_client_factory(app) as client:
        with pytest.raises(NotFoundError):
            await client.get("/partition/legal/file/file-1")


@pytest.mark.asyncio
async def test_admin_lists_non_member_partitions_only_when_asked(async_client_factory):
    """#287: an admin finds the partitions whose members they manage; the default list is unchanged."""
    summaries = {n: _summary(n) for n in ("legal", "hr")}
    principal = [{"partition": "legal", "role": "owner"}]
    app = _build_app(_FakeService(summaries), principal, is_admin=True)
    async with async_client_factory(app) as client:
        default = await client.get("/partition/")
        widened = await client.get("/partition/", params={"include_non_member": "true"})

    assert [r["partition"] for r in default.json()["partitions"]] == ["legal"]
    by_name = {r["partition"]: r for r in widened.json()["partitions"]}
    assert set(by_name) == {"legal", "hr"}
    assert by_name["legal"]["role"] == "owner"
    assert "role" not in by_name["hr"]


@pytest.mark.asyncio
async def test_include_non_member_is_ignored_for_a_regular_user(async_client_factory):
    summaries = {n: _summary(n) for n in ("legal", "secret")}
    principal = [{"partition": "legal", "role": "owner"}]
    app = _build_app(_FakeService(summaries), principal)
    async with async_client_factory(app) as client:
        resp = await client.get("/partition/", params={"include_non_member": "true"})

    assert [r["partition"] for r in resp.json()["partitions"]] == ["legal"]
