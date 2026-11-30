"""Unit tests for :class:`PgJobRepository`."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from core.models.catalog import DocumentStatus, IndexationJob
from core.utils.error_summary import failure_reason_from_exception
from services.persistence.job_repo import PgJobRepository

_NOW = datetime(2026, 9, 1, tzinfo=UTC)


def _row(**kwargs):
    base = {
        "id": "task-1",
        "partition": "tenant-a",
        "file_id": "file-1",
        "filename": "report.pdf",
        "user_id": 7,
        "status": "QUEUED",
        "error": None,
        "error_reason": None,
        "degraded_stages": [],
        "stage_tracking_version": None,
        "created_at": _NOW,
        "updated_at": _NOW,
        "started_at": None,
        "completed_at": None,
    }
    base.update(kwargs)
    return base


class _FakePool:
    def __init__(self, *, fetchrow=None, fetch=None, fetchval=None):
        self.calls: list[tuple[str, tuple]] = []
        self._fetchrow = fetchrow
        self._fetch = fetch or []
        self._fetchval = fetchval

    async def fetchrow(self, query, *params):
        self.calls.append((query, params))
        return self._fetchrow

    async def fetch(self, query, *params):
        self.calls.append((query, params))
        return self._fetch

    async def fetchval(self, query, *params):
        self.calls.append((query, params))
        return self._fetchval


def _repo(pool):
    return PgJobRepository(lambda: pool)


@pytest.mark.asyncio
async def test_claim_jobs_accepts_multiple_lanes():
    class Transaction:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return None

    class Connection:
        def __init__(self):
            self.calls = []

        def transaction(self):
            return Transaction()

        async def fetch(self, query, *params):
            self.calls.append((query, params))
            return []

    class Acquire:
        def __init__(self, connection):
            self.connection = connection

        async def __aenter__(self):
            return self.connection

        async def __aexit__(self, *_exc):
            return None

    class Pool:
        def __init__(self, connection):
            self.connection = connection

        def acquire(self):
            return Acquire(self.connection)

    connection = Connection()
    repo = _repo(Pool(connection))

    jobs = await repo.claim_jobs(lanes=["gpu-marker", "gpu-docling"], limit=4, owner="worker", lease_seconds=90)

    assert jobs == []
    query, params = connection.calls[0]
    assert "j.lane = ANY($1::text[])" in query
    assert params == (["gpu-marker", "gpu-docling"], 16, ["CANCELLED", "COMPLETED", "FAILED"], [])


@pytest.mark.asyncio
async def test_claim_jobs_skips_empty_lane_list_without_database_access():
    pool = _FakePool()

    jobs = await _repo(pool).claim_jobs(lanes=[], limit=4, owner="worker", lease_seconds=90)

    assert jobs == []
    assert pool.calls == []


def test_indexation_job_retains_instrumentation_version() -> None:
    job = IndexationJob(id="task-1", stage_tracking_version=1)

    assert getattr(job, "stage_tracking_version", None) == 1


@pytest.mark.asyncio
async def test_upsert_job_persists_and_never_erases_a_known_tracking_version():
    pool = _FakePool(fetchrow=_row(status="QUEUED", stage_tracking_version=1))
    repo = _repo(pool)

    job = await repo.upsert_job(IndexationJob(id="task-1", stage_tracking_version=1))

    query, params = pool.calls[0]
    assert "stage_tracking_version" in query
    assert "COALESCE(jobs.stage_tracking_version" in query
    assert params[11] == 1
    assert job.stage_tracking_version == 1


@pytest.mark.asyncio
async def test_upsert_job_writes_the_task_row_and_maps_it_back():
    pool = _FakePool(fetchrow=_row(status="SERIALIZING"))
    repo = _repo(pool)

    job = await repo.upsert_job(
        IndexationJob(
            id="task-1",
            status=DocumentStatus.SERIALIZING,
            partition="tenant-a",
            file_id="file-1",
            filename="report.pdf",
            user_id=7,
        )
    )

    query, params = pool.calls[0]
    assert params[:6] == ("task-1", "tenant-a", "file-1", 7, "SERIALIZING", None)
    assert params[10] == "report.pdf"
    assert "filename" in query
    assert job.status is DocumentStatus.SERIALIZING
    assert job.file_id == "file-1"
    assert job.filename == "report.pdf"


@pytest.mark.asyncio
async def test_upsert_job_persists_degraded_stages() -> None:
    pool = _FakePool(fetchrow=_row(status="COMPLETED", degraded_stages=["caption", "topic_tag"]))
    repo = _repo(pool)

    job = await repo.upsert_job(
        IndexationJob(
            id="task-1",
            status=DocumentStatus.COMPLETED,
            partition="tenant-a",
            degraded_stages=["caption", "topic_tag"],
        )
    )

    query, params = pool.calls[0]
    assert params[9] == ["caption", "topic_tag"]
    assert "degraded_stages" in query
    assert job.degraded_stages == ["caption", "topic_tag"]


@pytest.mark.asyncio
async def test_upsert_job_keeps_settled_states_and_bounds_the_error():
    pool = _FakePool(fetchrow=_row(status="FAILED", error="boom"))
    repo = _repo(pool)

    await repo.upsert_job(
        IndexationJob(id="task-1", status=DocumentStatus.FAILED, partition="tenant-a", error="x" * 20_000)
    )

    query, params = pool.calls[0]
    # A settled row never reopens, mirroring the TaskStateManager guard.
    assert "WHEN jobs.status = ANY($26::text[]) THEN jobs.status" in query
    assert sorted(params[25]) == ["CANCELLED", "COMPLETED", "FAILED"]
    assert len(params[5]) == 8_000


@pytest.mark.asyncio
async def test_upsert_job_persists_the_capped_failure_reason() -> None:
    reason = failure_reason_from_exception(RuntimeError("x" * 10_000))
    pool = _FakePool(fetchrow=_row(status="FAILED", error="traceback", error_reason=reason))
    repo = _repo(pool)

    job = await repo.upsert_job(
        IndexationJob(
            id="task-1",
            status=DocumentStatus.FAILED,
            partition="tenant-a",
            error="traceback",
            error_reason=reason,
        )
    )

    query, params = pool.calls[0]
    assert len(reason) == 8_000
    assert " ... " in reason
    assert params[6] == reason
    assert "THEN jobs.error_reason" in " ".join(query.split())
    assert job.error_reason == reason


@pytest.mark.asyncio
async def test_upsert_job_freezes_the_outcome_fields_together_on_a_settled_row():
    """A FAILED write that lost the cancel race must not mark a CANCELLED row.

    Freezing ``status`` alone leaves ``error`` and ``completed_at`` writable, so
    the row reads CANCELLED while carrying the loser's traceback.
    """
    pool = _FakePool(fetchrow=_row(status="CANCELLED"))
    repo = _repo(pool)

    await repo.upsert_job(
        IndexationJob(
            id="task-1",
            status=DocumentStatus.FAILED,
            partition="tenant-a",
            error="late traceback",
            completed_at=_NOW,
        )
    )

    query, _params = pool.calls[0]
    compact = " ".join(query.split())
    settled = "jobs.status = ANY($26::text[])"
    for field, frozen in (
        ("status", "jobs.status"),
        ("error", "jobs.error"),
        ("error_reason", "jobs.error_reason"),
        ("completed_at", "jobs.completed_at"),
        ("degraded_stages", "jobs.degraded_stages"),
    ):
        assert f"{field} = CASE WHEN {settled} THEN {frozen}" in compact, field


@pytest.mark.asyncio
async def test_upsert_job_keeps_the_first_started_at():
    """Queue wait is measured against the first stamp, so a retry cannot move it."""
    pool = _FakePool(fetchrow=_row(status="SERIALIZING", started_at=_NOW))
    repo = _repo(pool)

    job = await repo.upsert_job(
        IndexationJob(
            id="task-1",
            status=DocumentStatus.SERIALIZING,
            partition="tenant-a",
            started_at=_NOW,
        )
    )

    query, params = pool.calls[0]
    assert "started_at = COALESCE(jobs.started_at, EXCLUDED.started_at)" in query
    assert params[7] == _NOW
    assert job.started_at == _NOW


@pytest.mark.asyncio
async def test_upsert_job_never_rewrites_user_id_on_conflict():
    """ON DELETE SET NULL owns the column once the row exists.

    A terminal worker write still carries the id of a user who has since been
    deleted. Taking it here re-points the row at a missing user, Postgres
    rejects the whole upsert, the caller swallows it as best-effort history,
    and the terminal status is lost.
    """
    pool = _FakePool(fetchrow=_row(user_id=None))
    repo = _repo(pool)

    await repo.upsert_job(IndexationJob(id="task-1", status=DocumentStatus.COMPLETED, partition="tenant-a", user_id=7))

    query, _params = pool.calls[0]
    update_clause = query.split("DO UPDATE SET", 1)[1].split("RETURNING", 1)[0]
    statements = [line for line in update_clause.splitlines() if not line.strip().startswith("--")]
    assert "user_id" not in "\n".join(statements)


@pytest.mark.asyncio
async def test_get_job_returns_none_when_absent():
    assert await _repo(_FakePool(fetchrow=None)).get_job("nope") is None


@pytest.mark.asyncio
async def test_list_jobs_filters_by_status_and_user():
    pool = _FakePool(fetch=[_row(), _row(id="task-2")])
    repo = _repo(pool)

    jobs = await repo.list_jobs(statuses=["QUEUED", "SERIALIZING"], user_id=7, offset=-5, limit=0)

    query, params = pool.calls[0]
    # The filter belongs in the query: applying it after LIMIT would hide older
    # matches behind newer rows of another status.
    assert "status = ANY($1::text[])" in query
    assert params == (["QUEUED", "SERIALIZING"], 7, 0, 1)
    assert [job.id for job in jobs] == ["task-1", "task-2"]


@pytest.mark.asyncio
async def test_list_jobs_by_stage_order_returns_a_bounded_filtered_page():
    pool = _FakePool(fetch=[_row(status="SERIALIZING")])
    repo = _repo(pool)

    jobs = await repo.list_jobs_by_stage_order(
        statuses=["SERIALIZING"],
        user_id=7,
        exclude_task_ids=["actor-task"],
        offset=24,
        limit=12,
    )

    query, params = pool.calls[0]
    assert "LEFT JOIN job_stage_state" in query
    assert "stage_progress.position_score" in query
    assert "FROM unnest($3::text[]) AS excluded_task_ids(task_id)" in query
    assert "OFFSET $4 LIMIT $5" in query
    assert params[:5] == (["SERIALIZING"], 7, ["actor-task"], 24, 12)
    assert params[5] == ["parse", "caption", "chunk", "contextualize", "topic_tag", "embed", "store"]
    assert params[6] == ["between_stages", "finalizing"]
    assert "jobs.status = ANY($8::text[])" in query
    assert "THEN -EXTRACT(EPOCH FROM jobs.created_at)" in query
    assert "ELSE EXTRACT(EPOCH FROM jobs.created_at)" in query
    assert params[7] == ["CANCELLED", "COMPLETED", "FAILED"]
    assert [job.id for job in jobs] == ["task-1"]


@pytest.mark.asyncio
async def test_list_task_page_by_stage_order_merges_actor_rows_with_a_bounded_window():
    import json

    pool = _FakePool(
        fetch=[
            {"task_id": "actor-only", "job_json": None},
            {"task_id": "durable-task", "job_json": json.dumps(_row(id="durable-task"), default=str)},
        ]
    )
    repo = _repo(pool)
    created_at = _NOW - timedelta(hours=1)

    page = await repo.list_task_page_by_stage_order(
        statuses=None,
        user_id=7,
        actor_overlays=[("actor-only", "QUEUED", created_at)],
        offset=12,
        limit=8,
    )

    query, params = pool.calls[0]
    assert "WITH actor_overlays AS" in query
    assert "UNION ALL" in query
    assert "OFFSET $6 LIMIT $7" in query
    assert params[:7] == (None, 7, ["actor-only"], ["QUEUED"], [created_at], 12, 8)
    assert page[0] == ("actor-only", None)
    assert page[1][0] == "durable-task"
    assert page[1][1].id == "durable-task"


@pytest.mark.asyncio
async def test_get_job_list_metadata_counts_matching_jobs_by_partition():
    pool = _FakePool(
        fetch=[
            {"partition": "tenant-a", "count": 3},
            {"partition": "tenant-b", "count": 2},
        ]
    )
    repo = _repo(pool)

    metadata = await repo.get_job_list_metadata(statuses=["FAILED"], user_id=7)

    query, params = pool.calls[0]
    assert "GROUP BY partition" in query
    assert params == (["FAILED"], 7)
    assert metadata == (5, {"tenant-a": 3, "tenant-b": 2})


@pytest.mark.asyncio
async def test_get_job_list_metadata_reads_actor_states_in_the_same_snapshot():
    pool = _FakePool(
        fetch=[
            {"row_type": "partition", "partition": "tenant-a", "count": 3, "id": None, "status": None},
            {"row_type": "actor", "partition": "tenant-b", "count": 0, "id": "actor-task", "status": "FAILED"},
        ]
    )
    repo = _repo(pool)

    metadata = await repo.get_job_list_metadata_with_actor_rows(
        statuses=["SERIALIZING", "QUEUED"],
        user_id=7,
        actor_task_ids=["actor-task"],
    )

    query, params = pool.calls[0]
    assert "WITH matching_partitions AS" in query
    assert "FROM matching_partitions" in query
    assert "id = ANY($3::text[])" in query
    assert params == (7, ["SERIALIZING", "QUEUED"], ["actor-task"])
    assert metadata == (3, {"tenant-a": 3}, {"actor-task": ("FAILED", "tenant-b")})


@pytest.mark.asyncio
async def test_get_latest_stage_ids_reads_the_newest_attempt_event_per_task():
    pool = _FakePool(fetch=[{"task_id": "task-1", "stage_id": "embed"}])
    repo = _repo(pool)

    stages = await repo.get_latest_stage_ids(["task-1"])

    query, params = pool.calls[0]
    assert "DISTINCT ON (task_id)" in query
    assert "ORDER BY task_id, attempt DESC, sequence DESC" in query
    assert params == (["task-1"],)
    assert stages == {"task-1": "embed"}


@pytest.mark.asyncio
async def test_get_jobs_returns_rows_for_known_task_ids():
    pool = _FakePool(fetch=[_row(), _row(id="task-2")])
    repo = _repo(pool)

    jobs = await repo.get_jobs(["task-1", "task-2"])

    query, params = pool.calls[0]
    assert "id = ANY($1::text[])" in query
    assert params == (["task-1", "task-2"],)
    assert [job.id for job in jobs] == ["task-1", "task-2"]


@pytest.mark.asyncio
async def test_count_jobs_returns_counts_by_status():
    pool = _FakePool(
        fetch=[
            {"status": "QUEUED", "count": 2},
            {"status": "COMPLETED", "count": 4},
        ]
    )
    repo = _repo(pool)

    counts = await repo.count_jobs()

    query, params = pool.calls[0]
    assert "COUNT(*)::int" in query
    assert "GROUP BY status" in query
    assert params == ()
    assert counts == {"QUEUED": 2, "COMPLETED": 4}


@pytest.mark.asyncio
async def test_get_job_states_reads_only_ids_and_statuses():
    pool = _FakePool(fetch=[{"id": "task-1", "status": "QUEUED"}, {"id": "task-2", "status": "SERIALIZING"}])
    repo = _repo(pool)

    states = await repo.get_job_states(statuses=["QUEUED", "SERIALIZING"])

    query, params = pool.calls[0]
    assert "SELECT id, status FROM jobs" in query
    assert "status = ANY($1::text[])" in query
    assert "id = ANY($2::text[])" in query
    assert params == (["QUEUED", "SERIALIZING"], None)
    assert states == {"task-1": "QUEUED", "task-2": "SERIALIZING"}


@pytest.mark.asyncio
async def test_get_job_states_filters_by_task_id():
    pool = _FakePool(fetch=[{"id": "task-1", "status": "COMPLETED"}])

    states = await _repo(pool).get_job_states(job_ids=["task-1", "gone"])

    assert pool.calls[0][1] == (None, ["task-1", "gone"])
    assert states == {"task-1": "COMPLETED"}


@pytest.mark.asyncio
async def test_get_job_states_refuses_an_unfiltered_read():
    pool = _FakePool()

    with pytest.raises(ValueError):
        await _repo(pool).get_job_states()
    assert pool.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("kwargs", [{"statuses": []}, {"job_ids": []}])
async def test_get_job_states_skips_the_query_for_an_empty_filter(kwargs):
    pool = _FakePool(fetch=[{"id": "task-1", "status": "QUEUED"}])

    assert await _repo(pool).get_job_states(**kwargs) == {}
    assert pool.calls == []


@pytest.mark.asyncio
async def test_fail_orphaned_jobs_skips_settled_rows_and_live_tasks():
    pool = _FakePool(fetchval=3)
    repo = _repo(pool)

    cutoff = _NOW - timedelta(minutes=5)
    assert await repo.fail_orphaned_jobs(active_ids=["task-9"], error="restart", before=cutoff) == 3

    query, params = pool.calls[0]
    assert "status <> ALL($2::text[])" in query
    assert "id <> ALL($3::text[])" in query
    # A row written moments ago belongs to a dispatch still in flight.
    assert "updated_at < $4" in query
    assert "completed_at = now()" in query
    assert params[2] == ["task-9"]
    assert params[3] == cutoff


@pytest.mark.asyncio
async def test_purge_terminal_jobs_only_removes_settled_rows():
    pool = _FakePool(fetchval=12)
    repo = _repo(pool)
    cutoff = _NOW - timedelta(days=30)

    assert await repo.purge_terminal_jobs(older_than=cutoff) == 12

    query, params = pool.calls[0]
    assert "status = ANY($1::text[])" in query
    # Must match ix_jobs_settled_at, or the sweep cannot use it.
    assert "COALESCE(completed_at, created_at) < $2" in query
    assert params[1] == cutoff
