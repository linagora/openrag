"""Unit tests for :class:`MCPService` — the MCP application orchestrator.

The orchestrators it composes are replaced by small fakes so these tests
exercise the ACL scope/role enforcement, response shaping, pagination,
fuzzy ranking, task assembly and URL-indexation guards in isolation.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from core.utils import object_keys
from core.utils.exceptions import ValidationError, mark_indexing_worker_may_be_running
from services.orchestrators.mcp_service import MCPService
from services.storage.committed_chunks import drop_stale_rows
from services.storage.fs_object_store import FsObjectStore

#: index_url verifies downloaded bytes against the URL extension; these
#: fixtures use .pdf URLs, so their payloads must carry a PDF signature.
_PDF_HEADER = b"%PDF-1.7\n"

#: The data_dir of the store ``_service()`` hands the service; set per test by ``data_dir``.
_DATA_DIR: Path | None = None


@pytest.fixture(autouse=True)
def data_dir(tmp_path, monkeypatch) -> Path:
    """Where ``index_url`` stores its downloads in each test: a data_dir of the test's own."""
    path = tmp_path / "data"
    monkeypatch.setitem(globals(), "_DATA_DIR", path)
    return path


def _stored_files(root: Path) -> list[str]:
    """Objects under a filesystem store's root, its hidden metadata files left out."""
    if not root.exists():
        return []
    return sorted(
        str(p.relative_to(root))
        for p in root.rglob("*")
        if p.is_file() and not any(part.startswith(".") for part in p.relative_to(root).parts)
    )


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class FakeChunk:
    def __init__(self, *, _id, text, metadata=None):
        self.id = str(_id)
        self.text = text
        self._meta = {"_id": _id, **(metadata or {})}

    def to_langchain(self, *, with_id: bool = True):
        return SimpleNamespace(metadata=dict(self._meta))


class FakeRetrieval:
    def __init__(self, *, chunks=None):
        self._chunks = chunks if chunks is not None else []
        self.calls: list[dict] = []

    async def search(self, **kwargs):
        self.calls.append(kwargs)
        return list(self._chunks)


class FakePartitions:
    def __init__(
        self,
        *,
        partitions=None,
        files=None,
        exists=True,
        chunks=None,
        members=None,
        partition_exists=True,
        committed=None,
    ):
        #: ``indexed_at`` the catalog holds for the file under test; ``None`` lists no row, so nothing is stale.
        self._committed = committed
        self._partitions = partitions if partitions is not None else []
        self._files = files if files is not None else {}
        self._exists = exists
        self._chunks = chunks if chunks is not None else []
        self._members = members if members is not None else []
        self._partition_exists = partition_exists
        self.created: list[tuple[str, int | None, int | None]] = []

    async def list_partitions(self):
        return list(self._partitions)

    async def list_files(self, partition, limit=None):
        files = self._files.get(partition, []) if isinstance(self._files, dict) else list(self._files)
        return files[:limit] if limit is not None else files

    async def file_exists(self, file_id, partition):
        return self._exists

    async def get_file_chunks(self, partition, file_id, limit=2000):
        return list(self._chunks)

    async def drop_stale_chunk_rows(self, rows, *, partition, file_id):
        # The real filter, over a catalog that holds one stamp for the file.
        stamp = self._committed

        class _Catalog:
            async def get_indexed_documents(self, keys):
                return dict.fromkeys(keys, stamp) if stamp is not None else {}

        return await drop_stale_rows(_Catalog(), rows, partition=partition, file_id=file_id)

    async def list_members(self, partition):
        return list(self._members)

    async def partition_exists(self, partition):
        return self._partition_exists

    async def create_partition(self, partition, user_id, *, max_owned=None):
        # Mirror PgPartitionRepository: the creator is granted owner.
        self.created.append((partition, user_id, max_owned))
        self._members.append({"user_id": user_id, "role": "owner"})


class RaceLostPartitions(FakePartitions):
    async def create_partition(self, partition, user_id, *, max_owned=None):
        self.created.append((partition, user_id, max_owned))
        self._members.append({"user_id": user_id, "role": "owner"})
        raise ValidationError(
            f"Partition '{partition}' already exists.",
            status_code=409,
            code="PARTITION_EXISTS",
        )


class FakeIndexing:
    def __init__(self, *, state="COMPLETED", error="boom", add_error: BaseException | None = None):
        self._state = state
        self._error = error
        self._add_error = add_error
        self.deleted: list[tuple[str, str]] = []
        self.updated: list[tuple] = []
        self.copied: list[dict] = []
        self.added: list[dict] = []

    async def get_task_state(self, task_id):
        return self._state

    async def get_task_error(self, task_id):
        return self._error

    async def delete_file(self, file_id, partition):
        self.deleted.append((file_id, partition))

    async def update_metadata(self, file_id, metadata, partition, user):
        self.updated.append((file_id, metadata, partition, user))

    async def copy_file(self, **kwargs):
        self.copied.append(kwargs)

    async def add_file(self, **kwargs):
        self.added.append(kwargs)
        if self._add_error is not None:
            raise self._add_error
        return "task-123"


class FakeJobs:
    def __init__(self, *, details=None, tasks=None):
        self._details = details
        self._tasks = tasks if tasks is not None else []

    async def get_task_details(self, task_id, *, require_owner_identity=False):
        self.require_owner_identity = require_owner_identity
        return self._details

    async def list_tasks(self, *, is_admin, user_id, task_status=None):
        self.last = {"is_admin": is_admin, "user_id": user_id, "task_status": task_status}
        return [dict(t) for t in self._tasks]


class FakeConversion:
    def __init__(self, *, chunk=None):
        self._chunk = chunk

    async def get_chunk(self, chunk_id):
        return self._chunk


class FakeVectorStore:
    def __init__(self, *, rows=None):
        self._rows = rows if rows is not None else []
        self.queries: list[tuple] = []

    async def query_chunks_by_filter(self, collection, filters, output_fields=None):
        self.queries.append((collection, filters, output_fields))
        return [dict(r) for r in self._rows]


def _service(
    *,
    retrieval=None,
    partitions=None,
    indexing=None,
    jobs=None,
    conversion=None,
    vector_store=None,
    default_top_k=5,
    max_top_k=50,
    similarity_threshold=0.8,
    store=None,
    save_uploaded_files=True,
):
    return MCPService(
        retrieval_service=retrieval or FakeRetrieval(),
        partition_service=partitions or FakePartitions(),
        indexing_service=indexing or FakeIndexing(),
        job_service=jobs or FakeJobs(),
        conversion_service=conversion or FakeConversion(),
        vector_store=vector_store or FakeVectorStore(),
        collection="chunks",
        upload_store=store or FsObjectStore(_DATA_DIR),
        save_uploaded_files=save_uploaded_files,
        default_top_k=default_top_k,
        max_top_k=max_top_k,
        similarity_threshold=similarity_threshold,
    )


# ---------------------------------------------------------------------------
# Search + scope ACL
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_search_empty_query_raises():
    with pytest.raises(ValueError):
        await _service().search_documents(query="   ", partitions=None, top_k=None, allowed_partitions=["all"])


@pytest.mark.asyncio
async def test_search_missing_auth_context_raises():
    with pytest.raises(PermissionError):
        await _service().search_documents(query="hi", partitions=None, top_k=None, allowed_partitions=None)


@pytest.mark.asyncio
async def test_search_admin_wildcard_passthrough():
    retrieval = FakeRetrieval()
    await _service(retrieval=retrieval).search_documents(
        query="hi", partitions=None, top_k=None, allowed_partitions=["all"]
    )
    assert retrieval.calls[0]["partitions"] == ["all"]


@pytest.mark.asyncio
async def test_search_all_request_resolves_to_allowed():
    retrieval = FakeRetrieval()
    await _service(retrieval=retrieval).search_documents(
        query="hi", partitions=["all"], top_k=None, allowed_partitions=["a", "b"]
    )
    assert retrieval.calls[0]["partitions"] == ["a", "b"]


@pytest.mark.asyncio
async def test_search_all_with_empty_allowed_partitions_fails_closed():
    with pytest.raises(PermissionError, match="No accessible partitions"):
        await _service().search_documents(query="hi", partitions=["all"], top_k=None, allowed_partitions=[])


@pytest.mark.asyncio
async def test_search_denied_partition_raises():
    with pytest.raises(PermissionError):
        await _service().search_documents(query="hi", partitions=["c"], top_k=None, allowed_partitions=["a", "b"])


@pytest.mark.asyncio
async def test_search_top_k_capped_to_max():
    retrieval = FakeRetrieval()
    out = await _service(retrieval=retrieval, max_top_k=50).search_documents(
        query="hi", partitions=["a"], top_k=999, allowed_partitions=["a"]
    )
    assert retrieval.calls[0]["top_k"] == 50
    assert out["top_k"] == 50


@pytest.mark.asyncio
async def test_search_top_k_default_used():
    retrieval = FakeRetrieval()
    await _service(retrieval=retrieval, default_top_k=7).search_documents(
        query="hi", partitions=["a"], top_k=None, allowed_partitions=["a"]
    )
    assert retrieval.calls[0]["top_k"] == 7


@pytest.mark.asyncio
async def test_search_nonpositive_top_k_raises():
    with pytest.raises(ValueError):
        await _service().search_documents(query="hi", partitions=["a"], top_k=0, allowed_partitions=["a"])


@pytest.mark.asyncio
async def test_search_file_id_builds_filter():
    retrieval = FakeRetrieval()
    svc = _service(retrieval=retrieval)
    await svc.search_documents(query="hi", partitions=["a"], top_k=3, allowed_partitions=["a"], file_id="f1")
    call = retrieval.calls[0]
    # Bound through filter_params (parameterized), not a hand-built literal expr.
    assert call["filter_params"] == {"file_id": "f1"}
    assert call.get("filter") is None


@pytest.mark.asyncio
async def test_search_rejects_file_id_with_slash():
    with pytest.raises(ValueError):
        await _service().search_documents(
            query="hi", partitions=["a"], top_k=3, allowed_partitions=["a"], file_id="a/b"
        )


@pytest.mark.asyncio
async def test_search_shapes_chunks():
    chunks = [FakeChunk(_id=11, text="body", metadata={"file_id": "f1", "_openrag_indexing_task_id": "t1"})]
    out = await _service(retrieval=FakeRetrieval(chunks=chunks)).search_documents(
        query="hi", partitions=["a"], top_k=3, allowed_partitions=["a"]
    )
    assert out["count"] == 1
    doc = out["documents"][0]
    assert doc["chunk_id"] == 11
    assert doc["content"] == "body"
    assert doc["metadata"]["file_id"] == "f1"
    assert "_openrag_indexing_task_id" not in doc["metadata"]


# ---------------------------------------------------------------------------
# Partitions & files
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_partitions_filtered_by_allowed():
    parts = [{"partition": "a"}, {"partition": "b"}, {"partition": "c"}]
    out = await _service(partitions=FakePartitions(partitions=parts)).list_partitions(allowed_partitions=["a", "c"])
    assert {p["partition"] for p in out["partitions"]} == {"a", "c"}
    assert out["count"] == 2


@pytest.mark.asyncio
async def test_list_partitions_admin_sees_all():
    parts = [{"partition": "a"}, {"partition": "b"}]
    out = await _service(partitions=FakePartitions(partitions=parts)).list_partitions(allowed_partitions=["all"])
    assert out["count"] == 2


@pytest.mark.asyncio
async def test_list_files_denied_raises():
    with pytest.raises(PermissionError):
        await _service().list_files(partition="x", allowed_partitions=["a"])


@pytest.mark.asyncio
async def test_get_file_info_not_found():
    svc = _service(partitions=FakePartitions(exists=False))
    with pytest.raises(FileNotFoundError):
        await svc.get_file_info(partition="a", file_id="missing", allowed_partitions=["a"])


@pytest.mark.asyncio
async def test_get_file_info_strips_id_text_vector_from_metadata():
    rows = [
        {
            "_id": 1,
            "file_id": "f1",
            "page": 2,
            "text": "body",
            "vector": [0.1, 0.2],
            "_openrag_indexing_task_id": "t1",
        }
    ]
    svc = _service(partitions=FakePartitions(exists=True), vector_store=FakeVectorStore(rows=rows))
    out = await svc.get_file_info(partition="a", file_id="f1", allowed_partitions=["a"])
    assert out["chunk_count"] == 1
    assert {"_id", "text", "vector", "_openrag_indexing_task_id"}.isdisjoint(out["metadata"])
    assert out["metadata"]["file_id"] == "f1"


@pytest.mark.asyncio
async def test_get_file_info_count_not_capped():
    # Exact count from the vector store, not PartitionService's 2000 cap.
    rows = [{"_id": i, "file_id": "f1"} for i in range(2500)]
    svc = _service(partitions=FakePartitions(exists=True), vector_store=FakeVectorStore(rows=rows))
    out = await svc.get_file_info(partition="a", file_id="f1", allowed_partitions=["a"])
    assert out["chunk_count"] == 2500


@pytest.mark.asyncio
async def test_get_file_chunks_paginates_with_content():
    rows = [
        {"_id": i, "text": f"c{i}", "file_id": "f1", "partition": "a", "_openrag_indexing_task_id": "t1"}
        for i in range(5)
    ]
    svc = _service(vector_store=FakeVectorStore(rows=rows))
    out = await svc.get_file_chunks(partition="a", file_id="f1", allowed_partitions=["a"], offset=1, limit=2)
    assert out["total_chunks"] == 5
    assert out["has_more"] is True
    assert [c["chunk_id"] for c in out["chunks"]] == [1, 2]
    assert out["chunks"][0]["content"] == "c1"
    assert "text" not in out["chunks"][0]["metadata"]
    assert "_openrag_indexing_task_id" not in out["chunks"][0]["metadata"]


@pytest.mark.asyncio
async def test_get_file_chunks_limit_all():
    rows = [{"_id": i, "text": f"c{i}"} for i in range(3)]
    svc = _service(vector_store=FakeVectorStore(rows=rows))
    out = await svc.get_file_chunks(partition="a", file_id="f1", allowed_partitions=["a"], offset=0, limit=-1)
    assert len(out["chunks"]) == 3
    assert out["has_more"] is False


@pytest.mark.asyncio
async def test_fuzzy_search_ranks_and_cuts_off():
    files = {
        "a": [{"file_id": "annual_report", "filename": "annual_report.pdf"}, {"file_id": "zzz", "filename": "zzz.txt"}]
    }
    svc = _service(partitions=FakePartitions(files=files))
    out = await svc.fuzzy_search_files(query="annual report", allowed_partitions=["a"], partition="a", cutoff=0.4)
    assert out["count"] == 1
    assert out["files"][0]["file_id"] == "annual_report"
    assert "score" in out["files"][0]


@pytest.mark.asyncio
async def test_fuzzy_search_empty_query_raises():
    with pytest.raises(ValueError):
        await _service().fuzzy_search_files(query="  ", allowed_partitions=["a"])


# ---------------------------------------------------------------------------
# Tasks
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_task_status_not_found():
    with pytest.raises(KeyError):
        await _service(jobs=FakeJobs(details=None)).get_task_status(task_id="t1", user_id=1, is_admin=False)


@pytest.mark.asyncio
async def test_task_status_owner_mismatch_raises():
    jobs = FakeJobs(details={"user_id": 2})
    with pytest.raises(PermissionError):
        await _service(jobs=jobs).get_task_status(task_id="t1", user_id=1, is_admin=False)


@pytest.mark.asyncio
async def test_task_status_admin_bypasses_owner():
    jobs = FakeJobs(details={"user_id": 2})
    out = await _service(jobs=jobs, indexing=FakeIndexing(state="COMPLETED")).get_task_status(
        task_id="t1", user_id=1, is_admin=True
    )
    assert out["task_state"] == "COMPLETED"
    assert "error" not in out


@pytest.mark.parametrize(("is_admin", "expected"), [(False, True), (True, False)])
@pytest.mark.asyncio
async def test_task_status_forwards_owner_identity_requirement(is_admin: bool, expected: bool) -> None:
    jobs = FakeJobs(details={"user_id": 1})

    await _service(jobs=jobs, indexing=FakeIndexing(state="COMPLETED")).get_task_status(
        task_id="t1",
        user_id=1,
        is_admin=is_admin,
    )

    assert jobs.require_owner_identity is expected


@pytest.mark.asyncio
async def test_task_status_failed_redacts_error_for_non_admin():
    jobs = FakeJobs(details={"user_id": 1})
    out = await _service(jobs=jobs, indexing=FakeIndexing(state="FAILED", error="kaboom")).get_task_status(
        task_id="t1", user_id=1, is_admin=False
    )
    assert out["task_state"] == "FAILED"
    assert out["error"] == "Task failed. Contact an administrator for details."


@pytest.mark.asyncio
async def test_task_status_failed_includes_raw_error_for_admin():
    jobs = FakeJobs(details={"user_id": 1})
    out = await _service(jobs=jobs, indexing=FakeIndexing(state="FAILED", error="kaboom")).get_task_status(
        task_id="t1", user_id=1, is_admin=True
    )
    assert out["error"] == "kaboom"


@pytest.mark.asyncio
async def test_list_my_tasks_forwards_scope_and_redacts_failed_for_non_admin():
    jobs = FakeJobs(
        tasks=[
            {"task_id": "t1", "state": "FAILED", "details": {}},
            {"task_id": "t2", "state": "COMPLETED", "details": {}},
        ]
    )
    out = await _service(jobs=jobs, indexing=FakeIndexing(error="why")).list_my_tasks(
        user_id=5, is_admin=False, task_status="failed"
    )
    assert jobs.last == {"is_admin": False, "user_id": 5, "task_status": "failed"}
    failed = next(t for t in out["tasks"] if t["task_id"] == "t1")
    assert failed["error"] == "Task failed. Contact an administrator for details."
    completed = next(t for t in out["tasks"] if t["task_id"] == "t2")
    assert "error" not in completed


@pytest.mark.asyncio
async def test_list_my_tasks_keeps_raw_failed_error_for_admin():
    jobs = FakeJobs(tasks=[{"task_id": "t1", "state": "FAILED", "details": {}}])
    out = await _service(jobs=jobs, indexing=FakeIndexing(error="why")).list_my_tasks(
        user_id=5, is_admin=True, task_status="failed"
    )
    assert out["tasks"][0]["error"] == "why"


# ---------------------------------------------------------------------------
# Chunk lookup
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_chunk_by_id_not_found():
    with pytest.raises(KeyError):
        await _service(conversion=FakeConversion(chunk=None)).get_chunk_by_id(chunk_id="9", allowed_partitions=["a"])


@pytest.mark.asyncio
async def test_get_chunk_by_id_in_another_partition_is_reported_as_missing():
    chunk = {"page_content": "x", "metadata": {"partition": "secret"}}
    with pytest.raises(KeyError) as denied:
        await _service(conversion=FakeConversion(chunk=chunk)).get_chunk_by_id(chunk_id="9", allowed_partitions=["a"])
    with pytest.raises(KeyError) as missing:
        await _service(conversion=FakeConversion(chunk=None)).get_chunk_by_id(chunk_id="9", allowed_partitions=["a"])
    assert str(denied.value) == str(missing.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("allowed", [["a"], ["all"]])
async def test_get_chunk_by_id_allows_in_scope(allowed):
    chunk = {"page_content": "x", "metadata": {"partition": "a"}}
    out = await _service(conversion=FakeConversion(chunk=chunk)).get_chunk_by_id(
        chunk_id="9", allowed_partitions=allowed
    )
    assert out["page_content"] == "x"


@pytest.mark.asyncio
async def test_no_read_shows_where_a_file_is_stored():
    stored = {"object_key": "legacy/a.pdf", "source": "/d/a.pdf"}
    row = {"file_id": "f1", "filename": "a.pdf", "partition": "a", **stored}
    service = _service(
        partitions=FakePartitions(files={"a": [row]}),
        conversion=FakeConversion(chunk={"page_content": "x", "metadata": {"partition": "a", **stored}}),
    )

    (listed,) = (await service.list_files(partition="a", allowed_partitions=["a"]))["files"]
    (found,) = (await service.fuzzy_search_files(query="a.pdf", partition="a", allowed_partitions=["a"]))["files"]
    chunk = await service.get_chunk_by_id(chunk_id="9", allowed_partitions=["a"])

    for metadata in (listed, found, chunk["metadata"]):
        assert "object_key" not in metadata
        assert metadata["source"] == "/d/a.pdf"


# ---------------------------------------------------------------------------
# Write operations + editor ACL
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delete_file_requires_editor():
    parts = FakePartitions(members=[{"user_id": 1, "role": "viewer"}])
    with pytest.raises(PermissionError):
        await _service(partitions=parts).delete_file(partition="a", file_id="f1", allowed_partitions=["a"], user_id=1)


@pytest.mark.asyncio
async def test_delete_file_editor_succeeds():
    parts = FakePartitions(members=[{"user_id": 1, "role": "editor"}], exists=True)
    indexing = FakeIndexing()
    out = await _service(partitions=parts, indexing=indexing).delete_file(
        partition="a", file_id="f1", allowed_partitions=["a"], user_id=1
    )
    assert indexing.deleted == [("f1", "a")]
    assert "deleted" in out["message"]


@pytest.mark.asyncio
async def test_delete_file_admin_wildcard_bypasses_membership():
    indexing = FakeIndexing()
    await _service(partitions=FakePartitions(exists=True), indexing=indexing).delete_file(
        partition="a", file_id="f1", allowed_partitions=["all"], user_id=1
    )
    assert indexing.deleted == [("f1", "a")]


@pytest.mark.parametrize("partition", ["all", "ALL"])
@pytest.mark.asyncio
async def test_admin_wildcard_cannot_delete_in_a_reserved_partition(partition):
    """The store reads `all` as every partition: deleting file X in it deleted X everywhere."""
    indexing = FakeIndexing()
    with pytest.raises(PermissionError, match="reserved"):
        await _service(partitions=FakePartitions(exists=True), indexing=indexing).delete_file(
            partition=partition, file_id="f1", allowed_partitions=["all"], user_id=1
        )
    assert indexing.deleted == []


@pytest.mark.asyncio
async def test_delete_file_invalid_file_id():
    with pytest.raises(ValueError):
        await _service().delete_file(partition="a", file_id="bad/id", allowed_partitions=["all"], user_id=1)


@pytest.mark.asyncio
async def test_copy_file_dest_exists_raises():
    parts = FakePartitions(exists=True)  # both source and dest "exist"
    with pytest.raises(FileExistsError):
        await _service(partitions=parts).copy_file(
            source_partition="a",
            source_file_id="s",
            dest_partition="a",
            dest_file_id="d",
            allowed_partitions=["all"],
            user_id=1,
        )


@pytest.mark.asyncio
async def test_copy_file_success():
    # source exists, dest does not
    class P(FakePartitions):
        async def file_exists(self, file_id, partition):
            return file_id == "s"

    indexing = FakeIndexing()
    out = await _service(partitions=P(), indexing=indexing).copy_file(
        source_partition="a",
        source_file_id="s",
        dest_partition="b",
        dest_file_id="d",
        allowed_partitions=["all"],
        user_id=1,
        extra_metadata={"author": "alice", "degraded_stages": ["caption"]},
    )
    assert indexing.copied[0]["source_file_id"] == "s"
    assert indexing.copied[0]["target_partition"] == "b"
    assert indexing.copied[0]["metadata"] == {"author": "alice"}
    assert out["dest_file_id"] == "d"


# ---------------------------------------------------------------------------
# index_url
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_index_url_rejects_non_http_scheme():
    with pytest.raises(ValueError):
        await _service(partitions=FakePartitions(exists=False)).index_url(
            url="ftp://x/y.pdf", partition="a", file_id="f1", allowed_partitions=["all"], user_id=1
        )


@pytest.mark.asyncio
async def test_index_url_refuses_an_id_too_long_for_a_key_before_making_the_partition():
    parts = FakePartitions(exists=False, partition_exists=False)
    with pytest.raises(ValidationError) as raised:
        await _service(partitions=parts).index_url(
            url="https://x/y.pdf", partition="newpart", file_id="x" * 192, allowed_partitions=["other"], user_id=7
        )
    assert raised.value.status_code == 400
    assert parts.created == []


@pytest.mark.asyncio
async def test_index_url_existing_file_raises(monkeypatch):
    parts = FakePartitions(exists=True)
    with pytest.raises(FileExistsError):
        await _service(partitions=parts).index_url(
            url="https://x/y.pdf", partition="a", file_id="f1", allowed_partitions=["all"], user_id=1
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/x.pdf",  # loopback
        "http://localhost/x.pdf",  # localhost name
        "http://169.254.169.254/latest/meta-data",  # cloud metadata
        "http://10.0.0.5/x.pdf",  # private
        "http://2130706433/x.pdf",  # decimal-encoded 127.0.0.1
        "file:///etc/passwd",  # non-http scheme
    ],
)
async def test_index_url_blocks_ssrf_targets(url):
    parts = FakePartitions(exists=False, partition_exists=False)
    with pytest.raises(ValueError):
        await _service(partitions=parts).index_url(
            url=url, partition="newpart", file_id="f1", allowed_partitions=["all"], user_id=1
        )


@pytest.mark.asyncio
async def test_assert_host_resolves_safely_blocks_dns_to_private(monkeypatch):
    from services.orchestrators import mcp_service as mcp_mod

    class FakeLoop:
        async def getaddrinfo(self, host, port, type=None):
            return [(0, 0, 0, "", ("169.254.169.254", 0))]  # cloud metadata

    monkeypatch.setattr(mcp_mod.asyncio, "get_running_loop", lambda: FakeLoop())
    with pytest.raises(ValueError):
        await MCPService._assert_host_resolves_safely("metadata.evil.example")


@pytest.mark.asyncio
async def test_assert_host_resolves_safely_allows_public(monkeypatch):
    from services.orchestrators import mcp_service as mcp_mod

    class FakeLoop:
        async def getaddrinfo(self, host, port, type=None):
            return [(0, 0, 0, "", ("8.8.8.8", 0))]

    monkeypatch.setattr(mcp_mod.asyncio, "get_running_loop", lambda: FakeLoop())
    await MCPService._assert_host_resolves_safely("dns.example")  # no raise


@pytest.mark.asyncio
async def test_index_url_auto_creates_partition_and_indexes(monkeypatch):
    parts = FakePartitions(exists=False, partition_exists=False)
    indexing = FakeIndexing()
    svc = _service(partitions=parts, indexing=indexing)

    async def fake_download(url, dest):
        return await svc._upload_store.put_bytes(dest, _PDF_HEADER + b"data")

    monkeypatch.setattr(svc, "_safe_download", fake_download)

    out = await svc.index_url(
        url="https://example.com/report.pdf",
        partition="newpart",
        file_id="f1",
        allowed_partitions=["other"],
        user_id=7,
        extra_metadata={
            "author": "me",
            "created_by": 999,
            "degraded_stages": ["caption"],
        },
    )
    # auto-created the missing partition, owned by the caller
    assert parts.created == [("newpart", 7, 100)]
    added = indexing.added[0]
    assert added["file_id"] == "f1"
    assert added["partition"] == "newpart"
    assert added["sanitized_filename"] == "report.pdf"
    assert added["metadata"]["source_url"] == "https://example.com/report.pdf"
    assert added["metadata"]["author"] == "me"
    assert "created_by" not in added["metadata"]  # protected key dropped
    assert "degraded_stages" not in added["metadata"]
    assert out["task_id"] == "task-123"


@pytest.mark.asyncio
async def test_index_url_removes_download_when_content_is_duplicate(monkeypatch):
    from core.utils.exceptions import ConflictError

    parts = FakePartitions(exists=False, partition_exists=True, members=[{"user_id": 7, "role": "editor"}])
    indexing = FakeIndexing(
        add_error=ConflictError(
            "This document already exists in partition 'p1'.",
            code="DOCUMENT_CONTENT_EXISTS",
        )
    )
    svc = _service(partitions=parts, indexing=indexing)
    downloaded_key = None

    async def fake_download(url, dest):
        nonlocal downloaded_key
        downloaded_key = dest
        return await svc._upload_store.put_bytes(dest, _PDF_HEADER + b"duplicate")

    monkeypatch.setattr(svc, "_safe_download", fake_download)

    with pytest.raises(ConflictError):
        await svc.index_url(
            url="https://example.com/report.pdf",
            partition="p1",
            file_id="f2",
            allowed_partitions=["p1"],
            user_id=7,
        )

    assert downloaded_key is not None
    assert not await svc._upload_store.exists(downloaded_key)


@pytest.mark.asyncio
async def test_index_url_names_the_running_task_when_the_file_is_already_indexing(monkeypatch):
    from core.utils.exceptions import ConflictError

    parts = FakePartitions(exists=False, partition_exists=True, members=[{"user_id": 7, "role": "editor"}])
    indexing = FakeIndexing(
        add_error=ConflictError(
            "File 'f2' is already being indexed in partition 'p1'.",
            code="DOCUMENT_INDEXING_IN_PROGRESS",
            existing_task_id="task-running",
        )
    )
    svc = _service(partitions=parts, indexing=indexing)
    downloaded_key = None

    async def fake_download(url, dest):
        nonlocal downloaded_key
        downloaded_key = dest
        return await svc._upload_store.put_bytes(dest, _PDF_HEADER + b"retry")

    monkeypatch.setattr(svc, "_safe_download", fake_download)

    with pytest.raises(ConflictError) as caught:
        await svc.index_url(
            url="https://example.com/report.pdf",
            partition="p1",
            file_id="f2",
            allowed_partitions=["p1"],
            user_id=7,
        )

    assert caught.value.code == "DOCUMENT_INDEXING_IN_PROGRESS"
    assert caught.value.extra == {"existing_task_id": "task-running"}
    assert "get_indexation_task_status with task_id='task-running'" in str(caught.value)
    assert downloaded_key is not None
    assert not await svc._upload_store.exists(downloaded_key)


@pytest.mark.asyncio
async def test_index_url_removes_download_when_dispatch_is_cancelled(monkeypatch):
    parts = FakePartitions(exists=False, partition_exists=True, members=[{"user_id": 7, "role": "editor"}])
    indexing = FakeIndexing(add_error=asyncio.CancelledError())
    svc = _service(partitions=parts, indexing=indexing)
    downloaded_key = None

    async def fake_download(url, dest):
        nonlocal downloaded_key
        downloaded_key = dest
        return await svc._upload_store.put_bytes(dest, _PDF_HEADER + b"partial")

    monkeypatch.setattr(svc, "_safe_download", fake_download)

    with pytest.raises(asyncio.CancelledError):
        await svc.index_url(
            url="https://example.com/report.pdf",
            partition="p1",
            file_id="f2",
            allowed_partitions=["p1"],
            user_id=7,
        )

    assert downloaded_key is not None
    assert not await svc._upload_store.exists(downloaded_key)


@pytest.mark.asyncio
async def test_index_url_keeps_the_download_when_a_worker_may_be_running(monkeypatch):
    """As for an upload: a worker that may have started has not necessarily read
    the file yet, and it deletes its own input once it settles."""
    error = asyncio.CancelledError()
    mark_indexing_worker_may_be_running(error)
    parts = FakePartitions(exists=False, partition_exists=True, members=[{"user_id": 7, "role": "editor"}])
    svc = _service(partitions=parts, indexing=FakeIndexing(add_error=error))
    downloaded_key = None

    async def fake_download(url, dest):
        nonlocal downloaded_key
        downloaded_key = dest
        return await svc._upload_store.put_bytes(dest, _PDF_HEADER + b"submitted")

    monkeypatch.setattr(svc, "_safe_download", fake_download)

    with pytest.raises(asyncio.CancelledError):
        await svc.index_url(
            url="https://example.com/report.pdf",
            partition="p1",
            file_id="f2",
            allowed_partitions=["p1"],
            user_id=7,
        )

    assert downloaded_key is not None and await svc._upload_store.exists(downloaded_key)


@pytest.mark.asyncio
async def test_index_url_removes_download_when_the_content_check_is_cancelled(monkeypatch):
    """The package check awaits, so a cancelled request raises CancelledError
    inside the validation block — a BaseException, which an `except Exception`
    would let past while leaving the download on disk."""
    parts = FakePartitions(exists=False, partition_exists=True, members=[{"user_id": 7, "role": "editor"}])
    svc = _service(partitions=parts, indexing=FakeIndexing())
    downloaded_key = None

    async def fake_download(url, dest):
        nonlocal downloaded_key
        downloaded_key = dest
        return await svc._upload_store.put_bytes(dest, b"PK\x03\x04 not a real package")

    def cancelled(*_args):
        raise asyncio.CancelledError

    monkeypatch.setattr(svc, "_safe_download", fake_download)
    monkeypatch.setattr("services.orchestrators.mcp_service.validate_ooxml_package", cancelled)

    with pytest.raises(asyncio.CancelledError):
        await svc.index_url(
            url="https://example.com/report.docx",
            partition="p1",
            file_id="f3",
            allowed_partitions=["p1"],
            user_id=7,
        )

    assert downloaded_key is not None
    assert not await svc._upload_store.exists(downloaded_key)


@pytest.mark.asyncio
async def test_index_url_removes_download_when_the_content_contradicts_the_url(monkeypatch):
    """The other exit from the same block: a refused file must not be left behind."""
    parts = FakePartitions(exists=False, partition_exists=True, members=[{"user_id": 7, "role": "editor"}])
    svc = _service(partitions=parts, indexing=FakeIndexing())
    downloaded_key = None

    async def fake_download(url, dest):
        nonlocal downloaded_key
        downloaded_key = dest
        return await svc._upload_store.put_bytes(dest, b"\x89PNG\r\n\x1a\n" + b"\x00" * 64)  # a PNG at a .pdf URL

    monkeypatch.setattr(svc, "_safe_download", fake_download)

    with pytest.raises(ValidationError):
        await svc.index_url(
            url="https://example.com/report.pdf",
            partition="p1",
            file_id="f4",
            allowed_partitions=["p1"],
            user_id=7,
        )

    assert downloaded_key is not None
    assert not await svc._upload_store.exists(downloaded_key)


@pytest.mark.asyncio
async def test_index_url_downloads_an_extensionless_url_under_its_mimetype_suffix(monkeypatch):
    parts = FakePartitions(exists=False, partition_exists=True, members=[{"user_id": 7, "role": "editor"}])
    indexing = FakeIndexing()
    svc = _service(partitions=parts, indexing=indexing)
    downloaded_key = None

    async def fake_download(url, dest):
        nonlocal downloaded_key
        downloaded_key = dest
        return await svc._upload_store.put_bytes(dest, _PDF_HEADER + b"data")

    monkeypatch.setattr(svc, "_safe_download", fake_download)

    await svc.index_url(
        url="https://example.com/download",
        partition="p1",
        file_id="f5",
        allowed_partitions=["p1"],
        user_id=7,
        extra_metadata={"mimetype": "application/pdf"},
    )

    assert downloaded_key is not None and object_keys.parse_key(downloaded_key).suffix == ".pdf"
    assert indexing.added[0]["file_path"] == svc._upload_store.source_for(downloaded_key)
    assert indexing.added[0]["object_key"] == downloaded_key


@pytest.mark.asyncio
async def test_index_url_checks_an_extensionless_url_against_its_mimetype(monkeypatch):
    parts = FakePartitions(exists=False, partition_exists=True, members=[{"user_id": 7, "role": "editor"}])
    svc = _service(partitions=parts, indexing=FakeIndexing())

    async def fake_download(url, dest):
        return await svc._upload_store.put_bytes(dest, b"\x89PNG\r\n\x1a\n" + b"\x00" * 64)

    monkeypatch.setattr(svc, "_safe_download", fake_download)

    with pytest.raises(ValidationError):
        await svc.index_url(
            url="https://example.com/download",
            partition="p1",
            file_id="f6",
            allowed_partitions=["p1"],
            user_id=7,
            extra_metadata={"mimetype": "application/pdf"},
        )


@pytest.mark.asyncio
async def test_index_url_admin_auto_create_bypasses_partition_cap(monkeypatch):
    parts = FakePartitions(exists=False, partition_exists=False)
    indexing = FakeIndexing()
    svc = _service(partitions=parts, indexing=indexing)

    async def fake_download(url, dest):
        return await svc._upload_store.put_bytes(dest, _PDF_HEADER + b"data")

    monkeypatch.setattr(svc, "_safe_download", fake_download)

    await svc.index_url(
        url="https://example.com/report.pdf",
        partition="adminpart",
        file_id="f1",
        allowed_partitions=["other"],
        user_id=1,
        is_admin=True,
    )

    assert parts.created == [("adminpart", 1, None)]
    assert indexing.added[0]["user"] == {"id": 1, "is_admin": True}


@pytest.mark.asyncio
async def test_index_url_treats_partition_exists_race_as_success(monkeypatch):
    parts = RaceLostPartitions(exists=False, partition_exists=False)
    indexing = FakeIndexing()
    svc = _service(partitions=parts, indexing=indexing)

    async def fake_download(url, dest):
        return await svc._upload_store.put_bytes(dest, _PDF_HEADER + b"data")

    monkeypatch.setattr(svc, "_safe_download", fake_download)

    out = await svc.index_url(
        url="https://example.com/report.pdf",
        partition="newpart",
        file_id="f1",
        allowed_partitions=["other"],
        user_id=7,
    )

    assert parts.created == [("newpart", 7, 100)]
    assert indexing.added[0]["partition"] == "newpart"
    assert out["task_id"] == "task-123"


async def _index(svc, monkeypatch, url, **kwargs) -> Path:
    """Index *url* with a stubbed download and return the path the task was given."""

    async def fake_download(_url, key):
        return await svc._upload_store.put_bytes(key, _PDF_HEADER + b"data")

    monkeypatch.setattr(svc, "_safe_download", fake_download)
    await svc.index_url(url=url, partition="p1", file_id="f1", allowed_partitions=["p1"], user_id=7, **kwargs)
    return Path(svc._indexing.added[0]["file_path"])


def _editor_service(**kwargs):
    parts = FakePartitions(exists=False, partition_exists=True, members=[{"user_id": 7, "role": "editor"}])
    return _service(partitions=parts, indexing=FakeIndexing(), **kwargs)


@pytest.mark.asyncio
async def test_index_url_stores_the_download_as_an_upload_of_the_file(monkeypatch, data_dir):
    """Under the key an upload of this file would get: every node reads it
    through the store, and the task keeps or deletes it, as an upload's."""
    svc = _editor_service()
    stored = await _index(svc, monkeypatch, "https://example.com/docs/report-2026.pdf")

    key = svc._upload_store.key_for_source(str(stored))
    parsed = object_keys.parse_key(key)
    assert (parsed.prefix, parsed.partition, parsed.file_id, parsed.suffix) == ("originals", "p1", "f1", ".pdf")
    assert stored.read_bytes() == _PDF_HEADER + b"data"
    added = svc._indexing.added[0]
    assert added["file_size"] == len(_PDF_HEADER + b"data")
    assert added["content_sha256"] == (await svc._upload_store.stat(key)).sha256
    assert added["sanitized_filename"] == "report-2026.pdf"


@pytest.mark.asyncio
async def test_index_url_without_saved_uploads_stores_under_uploads(monkeypatch, data_dir):
    svc = _editor_service(save_uploaded_files=False)
    stored = await _index(svc, monkeypatch, "https://example.com/report.pdf")

    assert object_keys.parse_key(svc._upload_store.key_for_source(str(stored))).prefix == "uploads"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/..",
        "https://example.com/a/..%2F..%2Fetc%2Fpasswd",
        "https://example.com/%2e%2e",
        "https://example.com/.pdf",
    ],
)
async def test_index_url_keeps_a_hostile_url_name_out_of_the_key(monkeypatch, data_dir, url):
    svc = _editor_service()
    stored = await _index(svc, monkeypatch, url, extra_metadata={"mimetype": "application/pdf"})

    assert object_keys.parse_key(svc._upload_store.key_for_source(str(stored))).suffix == ".pdf"
    assert _stored_files(data_dir) == [str(stored.relative_to(data_dir.resolve()))]


@pytest.mark.asyncio
async def test_index_url_stores_a_name_no_key_can_end_with_without_a_suffix(monkeypatch, data_dir):
    svc = _editor_service()

    async def fake_download(_url, key):
        return await svc._upload_store.put_bytes(key, b"plain text")

    monkeypatch.setattr(svc, "_safe_download", fake_download)
    await svc.index_url(
        url="https://example.com/minutes.cozy-note", partition="p1", file_id="f1", allowed_partitions=["p1"], user_id=7
    )

    key = svc._upload_store.key_for_source(svc._indexing.added[0]["file_path"])
    assert object_keys.parse_key(key).suffix == ""


@pytest.mark.asyncio
async def test_index_url_refuses_a_file_id_no_key_can_hold_before_downloading(monkeypatch, data_dir):
    svc = _editor_service()
    downloads = []

    async def fake_download(url, key):
        downloads.append(url)

    monkeypatch.setattr(svc, "_safe_download", fake_download)

    with pytest.raises(ValidationError) as exc:
        await svc.index_url(
            url="https://example.com/report.pdf",
            partition="p1",
            file_id="f" * 192,
            allowed_partitions=["p1"],
            user_id=7,
        )

    assert exc.value.status_code == 400
    assert downloads == [] and _stored_files(data_dir) == []


def _serve(monkeypatch, handler) -> None:
    from services.orchestrators import mcp_service as mcp_mod

    real_async_client = mcp_mod.httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(mcp_mod.httpx, "AsyncClient", factory)


async def _resolves_ok(host):  # skip real DNS
    return None


@pytest.mark.asyncio
async def test_safe_download_rejects_redirect_to_private(monkeypatch):
    # A public host that 302-redirects to a loopback target must be rejected on
    # the re-validated hop, not followed.
    _serve(monkeypatch, lambda request: httpx.Response(302, headers={"location": "http://127.0.0.1/secret"}))
    svc = _service()
    monkeypatch.setattr(svc, "_assert_host_resolves_safely", _resolves_ok)

    with pytest.raises(ValueError, match="disallowed"):
        await svc._safe_download("http://public.example/file.pdf", object_keys.tmp_key(".pdf"))


@pytest.mark.asyncio
async def test_safe_download_resolves_the_httpx_idna_hostname(monkeypatch):
    sent_hosts: list[str] = []
    resolved_hosts: list[str] = []

    def handler(request):
        sent_hosts.append(request.url.raw_host.decode("ascii"))
        return httpx.Response(200, content=_PDF_HEADER + b"data")

    _serve(monkeypatch, handler)
    svc = _service()

    async def capture_resolved_host(host):
        resolved_hosts.append(host)

    monkeypatch.setattr(svc, "_assert_host_resolves_safely", capture_resolved_host)

    await svc._safe_download("https://faß.example/file.pdf", object_keys.tmp_key(".pdf"))

    assert resolved_hosts == ["xn--fa-hia.example"]
    assert sent_hosts == ["xn--fa-hia.example"]


@pytest.mark.asyncio
async def test_index_url_streams_the_download_into_the_store(monkeypatch, data_dir):
    _serve(monkeypatch, lambda request: httpx.Response(200, content=_PDF_HEADER + b"data"))
    svc = _editor_service()
    monkeypatch.setattr(svc, "_assert_host_resolves_safely", _resolves_ok)

    await svc.index_url(
        url="https://example.com/report.pdf", partition="p1", file_id="f7", allowed_partitions=["p1"], user_id=7
    )

    stored = Path(svc._indexing.added[0]["file_path"])
    assert stored.read_bytes() == _PDF_HEADER + b"data"
    assert _stored_files(data_dir) == [str(stored.relative_to(data_dir.resolve()))]


@pytest.mark.asyncio
async def test_index_url_over_the_size_ceiling_stores_nothing(monkeypatch, data_dir):
    _serve(monkeypatch, lambda request: httpx.Response(200, content=_PDF_HEADER + b"x" * 4096))
    svc = _editor_service()
    svc.max_download_bytes = 1024
    monkeypatch.setattr(svc, "_assert_host_resolves_safely", _resolves_ok)

    with pytest.raises(RuntimeError, match="exceeds"):
        await svc.index_url(
            url="https://example.com/report.pdf", partition="p1", file_id="f8", allowed_partitions=["p1"], user_id=7
        )

    assert _stored_files(data_dir) == [] and svc._indexing.added == []


@pytest.mark.asyncio
async def test_index_url_cancelled_mid_download_stores_nothing(monkeypatch, data_dir):
    svc = _editor_service()
    started = asyncio.Event()

    async def stalled_body():
        yield _PDF_HEADER
        started.set()
        await asyncio.Event().wait()

    async def fake_download(_url, key):
        return await svc._upload_store.put_stream(key, stalled_body())

    monkeypatch.setattr(svc, "_safe_download", fake_download)
    task = asyncio.ensure_future(
        svc.index_url(
            url="https://example.com/report.pdf", partition="p1", file_id="f9", allowed_partitions=["p1"], user_id=7
        )
    )
    await asyncio.wait_for(started.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    for _ in range(20):
        await asyncio.sleep(0)

    assert _stored_files(data_dir) == []


# ---------------------------------------------------------------------------
# Metadata hardening + input bounds
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_update_metadata_strips_protected_keys():
    indexing = FakeIndexing()
    await _service(partitions=FakePartitions(exists=True), indexing=indexing).update_file_metadata(
        partition="a",
        file_id="f1",
        metadata={
            "author": "x",
            "source": "/evil",
            "created_by": 999,
            "degraded_stages": ["caption"],
        },
        allowed_partitions=["all"],
        user_id=1,
    )
    _file_id, sent_md, _partition, _user = indexing.updated[0]
    assert sent_md["author"] == "x"
    assert "source" not in sent_md and "created_by" not in sent_md and "degraded_stages" not in sent_md


@pytest.mark.asyncio
async def test_update_metadata_refuses_another_partition():
    from unittest.mock import MagicMock

    from services.orchestrators.indexing_service import IndexingService

    class Dispatcher:
        def __init__(self) -> None:
            self.updated: list = []

        async def update_file_metadata(self, *args):
            self.updated.append(args)

    dispatcher = Dispatcher()
    indexing = IndexingService(document_repo=MagicMock(), workspace_repo=MagicMock(), dispatcher=dispatcher)
    svc = _service(partitions=FakePartitions(exists=True), indexing=indexing)
    with pytest.raises(ValidationError) as exc:
        await svc.update_file_metadata(
            partition="src",
            file_id="f1",
            metadata={"partition": "dest"},
            allowed_partitions=["all"],
            user_id=5,
        )
    assert exc.value.code == "PARTITION_CHANGE_UNSUPPORTED"
    assert dispatcher.updated == []


@pytest.mark.asyncio
async def test_get_file_chunks_rejects_bad_offset_and_limit():
    svc = _service(partitions=FakePartitions(exists=True))
    with pytest.raises(ValueError):
        await svc.get_file_chunks(partition="a", file_id="f1", allowed_partitions=["a"], offset=-1)
    with pytest.raises(ValueError):
        await svc.get_file_chunks(partition="a", file_id="f1", allowed_partitions=["a"], limit=0)


@pytest.mark.asyncio
async def test_get_file_chunks_caps_page_size():
    from services.orchestrators.mcp_service import _MAX_CHUNKS_PER_CALL

    rows = [{"_id": i, "text": f"c{i}"} for i in range(_MAX_CHUNKS_PER_CALL + 50)]
    svc = _service(vector_store=FakeVectorStore(rows=rows))
    out = await svc.get_file_chunks(partition="a", file_id="f1", allowed_partitions=["a"], offset=0, limit=-1)
    assert len(out["chunks"]) == _MAX_CHUNKS_PER_CALL
    assert out["has_more"] is True


@pytest.mark.asyncio
async def test_task_status_uses_authorized_queue_snapshot():
    from core.models.catalog import QueueTaskDetails

    details = QueueTaskDetails({"user_id": 1, "error_code": "dependency_unavailable"}, "QUEUED")
    service = _service(jobs=FakeJobs(details=details), indexing=FakeIndexing(state="SERIALIZING"))
    result = await service.get_task_status(task_id="t1", user_id=1, is_admin=False)
    assert result["task_state"] == "QUEUED"
    assert result["details"] == details


_OLD_STAMP = datetime(2026, 12, 1, tzinfo=UTC)
_COMMITTED_STAMP = datetime(2026, 12, 2, tzinfo=UTC)


def _two_versions() -> list[dict]:
    """Two chunks of an older version of f1 (listed first), then three of the committed one."""

    def row(index: int, stamp: datetime, title: str) -> dict:
        return {
            "_id": index,
            "text": f"c{index}",
            "file_id": "f1",
            "partition": "a",
            "title": title,
            "_openrag_indexing_task_id": "t",
            "indexed_at": stamp.isoformat(),
        }

    return [row(i, _OLD_STAMP, "old title") for i in range(2)] + [
        row(i, _COMMITTED_STAMP, "new title") for i in range(2, 5)
    ]


@pytest.mark.asyncio
async def test_get_file_info_counts_and_describes_only_the_committed_version():
    svc = _service(
        partitions=FakePartitions(committed=_COMMITTED_STAMP), vector_store=FakeVectorStore(rows=_two_versions())
    )

    out = await svc.get_file_info(partition="a", file_id="f1", allowed_partitions=["a"])

    # The older version's chunks come first in the store: they must neither count nor supply the metadata.
    assert out["chunk_count"] == 3
    assert out["metadata"]["title"] == "new title"


@pytest.mark.asyncio
async def test_get_file_chunks_pages_only_through_the_committed_version():
    svc = _service(
        partitions=FakePartitions(committed=_COMMITTED_STAMP), vector_store=FakeVectorStore(rows=_two_versions())
    )

    out = await svc.get_file_chunks(partition="a", file_id="f1", allowed_partitions=["a"], offset=0, limit=2)

    assert out["total_chunks"] == 3
    assert out["has_more"] is True
    assert [c["chunk_id"] for c in out["chunks"]] == [2, 3]
