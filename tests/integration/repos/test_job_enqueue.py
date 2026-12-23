"""Postgres coverage for atomic indexing admission."""

import asyncio
import uuid

import asyncpg
import pytest
import pytest_asyncio
from core.models.catalog import DocumentStatus, FileFenceKind, IndexationJob
from core.utils.exceptions import ConfigError, ConflictError, OpenRAGError
from core.utils.object_keys import upload_key
from cryptography.fernet import Fernet, InvalidToken
from services.persistence.queue_callback import queue_callback_cipher

from .test_file_fences import _wait_until_blocked_by
from .test_file_quota_reservations import _create_user, _file_count, _reservations

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="session")]

# A data directory no test writes under: no ``source`` names a path in it.
_SOURCE_PREFIX = "/srv/openrag-test-data/"


def _upload_key(name: str) -> str:
    """A real ``uploads/`` key, one ``parse_key`` reads back, the same for the same name.

    The sweep deletes only keys it can parse, so a made-up key would let a
    test pass without deleting anything.
    """
    return upload_key(uuid.uuid5(uuid.NAMESPACE_URL, name).hex, ".pdf")


async def _wait_for_upload_key_lock_waiter(store, timeout: float = 5.0) -> None:
    """Return once a backend waits on an advisory lock: here, an upload key's."""
    deadline = asyncio.get_running_loop().time() + timeout
    while not await store.pool.fetchval(
        """
        SELECT EXISTS (
            SELECT 1 FROM pg_stat_activity
             WHERE datname = current_database() AND wait_event_type = 'Lock' AND wait_event = 'advisory'
        )
        """
    ):
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError(f"no enqueue waited on an upload key's lock within {timeout}s")
        await asyncio.sleep(0.02)


@pytest_asyncio.fixture(loop_scope="session")
async def submission(postgres_store):
    partition = "queue-admission"
    await postgres_store.partition_repo.create_partition(partition)
    user_id = await _create_user(postgres_store, file_quota=2)
    return IndexationJob(
        partition=partition, file_id="file", user_id=user_id, lane="cpu", object_key=_upload_key("file")
    )


async def test_enqueue_rolls_back_quota_and_fence_if_insert_fails(postgres_store, submission):
    # PostgreSQL rejects a NUL in a text value during the INSERT. The filename
    # is first sent to the database after taking the quota slot and the fence.
    invalid_job = submission.model_copy(update={"filename": "invalid\x00filename"})
    with pytest.raises(asyncpg.CharacterNotInRepertoireError):
        await postgres_store.job_repo.enqueue(invalid_job, default_quota=-1)

    assert await postgres_store.job_repo.get_job(submission.id) is None
    assert await postgres_store.file_fence_repo.get(partition=submission.partition, file_id=submission.file_id) is None
    assert await _file_count(postgres_store, submission.user_id) == 0
    assert await _reservations(postgres_store, submission.user_id) == 0


async def test_concurrent_retries_return_the_same_job_and_reserve_one_slot(postgres_store, submission):
    async def enqueue():
        return await postgres_store.job_repo.enqueue(submission, default_quota=-1)

    rows = await asyncio.gather(*(enqueue() for _ in range(4)))
    assert rows == [rows[0]] * 4
    assert rows[0].available_at is not None
    assert await _reservations(postgres_store, submission.user_id) == 1
    assert await _file_count(postgres_store, submission.user_id) == 1
    fence = await postgres_store.file_fence_repo.get(partition=submission.partition, file_id=submission.file_id)
    assert fence.holder_id == submission.id

    with pytest.raises(ConflictError, match="INDEXING_JOB_ID_CONFLICT"):
        await postgres_store.job_repo.enqueue(
            submission.model_copy(update={"object_key": _upload_key("other")}), default_quota=-1
        )


async def test_a_retry_after_a_worker_moved_the_job_to_another_lane_returns_the_job(postgres_store, submission):
    """The lane follows from the file and the settings: a worker's reroute (#1585) doesn't make a retry a new submission."""
    await postgres_store.job_repo.enqueue(submission, default_quota=-1)
    [claimed] = await postgres_store.job_repo.claim_jobs(lanes=["cpu"], limit=1, owner="cpu-worker", lease_seconds=90)
    assert (
        await postgres_store.job_repo.give_back_job(
            job_id=claimed.id, attempt=claimed.attempt, owner="cpu-worker", lane="gpu-marker"
        )
        == DocumentStatus.QUEUED
    )

    retried = await postgres_store.job_repo.enqueue(submission, default_quota=-1)

    assert (retried.id, retried.lane, retried.status) == (submission.id, "gpu-marker", DocumentStatus.QUEUED)
    assert await _reservations(postgres_store, submission.user_id) == 1


async def test_claim_jobs_accepts_both_gpu_parser_lanes(postgres_store, submission):
    marker = submission.model_copy(
        update={"id": "marker-job", "file_id": "marker-file", "lane": "gpu-marker", "object_key": "uploads/marker"}
    )
    docling = submission.model_copy(
        update={"id": "docling-job", "file_id": "docling-file", "lane": "gpu-docling", "object_key": "uploads/docling"}
    )
    for job in (marker, docling):
        await postgres_store.job_repo.enqueue(job, default_quota=-1)

    claimed = await postgres_store.job_repo.claim_jobs(
        lanes=["gpu-marker", "gpu-docling"], limit=2, owner="dual-parser-worker", lease_seconds=90
    )

    assert {job.id: job.lane for job in claimed} == {
        "marker-job": "gpu-marker",
        "docling-job": "gpu-docling",
    }
    assert all(job.attempt == 1 and job.status == "SERIALIZING" for job in claimed)


GPU_LANES = ["gpu-marker", "gpu-docling"]


async def _queue_on_lanes(postgres_store, submission, *names_and_lanes: tuple[str, str]) -> dict[str, IndexationJob]:
    """Queue one job per (name, lane), oldest first, for a user with room for all of them."""
    user_id = await _create_user(postgres_store, file_quota=len(names_and_lanes))
    queued = {}
    for name, lane in names_and_lanes:
        job = submission.model_copy(
            update={
                "id": f"{name}-job",
                "file_id": f"{name}-file",
                "lane": lane,
                "object_key": _upload_key(name),
                "user_id": user_id,
            }
        )
        queued[name] = await postgres_store.job_repo.enqueue(job, default_quota=-1)
    return queued


async def test_lane_limits_cap_what_one_claim_takes_from_each_lane(postgres_store, submission):
    await _queue_on_lanes(
        postgres_store,
        submission,
        ("marker-1", "gpu-marker"),
        ("marker-2", "gpu-marker"),
        ("marker-3", "gpu-marker"),
        ("docling-1", "gpu-docling"),
        ("docling-2", "gpu-docling"),
    )

    claimed = await postgres_store.job_repo.claim_jobs(
        lanes=GPU_LANES, limit=3, owner="dual", lease_seconds=90, lane_limits={"gpu-marker": 1, "gpu-docling": 2}
    )

    # Marker's second job comes before Docling's second: passed over, not an end.
    assert sorted(job.id for job in claimed) == ["docling-1-job", "docling-2-job", "marker-1-job"]


async def test_a_solo_job_next_in_one_lane_stops_the_refills_of_the_other(postgres_store, submission):
    """A worker serving both GPU lanes, busy on Marker: a Docling solo job waits for it to drain, not for Marker's backlog (#1585)."""
    repo = postgres_store.job_repo
    queued = await _queue_on_lanes(
        postgres_store, submission, ("marker-1", "gpu-marker"), ("solo", "gpu-docling"), ("marker-2", "gpu-marker")
    )
    await postgres_store.pool.execute("UPDATE jobs SET run_alone = true WHERE id = $1", queued["solo"].id)
    [running] = await repo.claim_jobs(
        lanes=GPU_LANES, limit=1, owner="dual", lease_seconds=90, lane_limits={"gpu-marker": 1, "gpu-docling": 0}
    )
    assert running.id == queued["marker-1"].id

    # A Marker slot is free, and Marker has a job queued: the solo job is next, so nothing.
    assert (
        await repo.claim_jobs(
            lanes=GPU_LANES, limit=2, owner="dual", lease_seconds=90, lane_limits={"gpu-marker": 1, "gpu-docling": 1}
        )
        == []
    )

    assert await repo.give_back_job(job_id=running.id, attempt=running.attempt, owner="dual") == DocumentStatus.QUEUED
    claimed = await repo.claim_jobs(
        lanes=GPU_LANES, limit=3, owner="dual", lease_seconds=90, lane_limits={"gpu-marker": 2, "gpu-docling": 1}
    )

    assert [job.id for job in claimed] == [queued["solo"].id]  # drained: the solo job alone


async def test_a_solo_job_next_in_a_full_lane_still_stops_the_claim(postgres_store, submission):
    """The full lane is read too: claiming only the lanes with room would refill Docling past Marker's solo job."""
    repo = postgres_store.job_repo
    queued = await _queue_on_lanes(
        postgres_store, submission, ("marker-1", "gpu-marker"), ("solo", "gpu-marker"), ("docling-1", "gpu-docling")
    )
    [running] = await repo.claim_jobs(lanes=["gpu-marker"], limit=1, owner="dual", lease_seconds=90)
    assert running.id == queued["marker-1"].id
    await postgres_store.pool.execute(
        "UPDATE jobs SET run_alone = true, priority = priority + 1 WHERE id = $1", queued["solo"].id
    )

    claimed = await repo.claim_jobs(
        lanes=GPU_LANES, limit=1, owner="dual", lease_seconds=90, lane_limits={"gpu-marker": 0, "gpu-docling": 1}
    )

    assert claimed == []


async def test_a_solo_job_behind_a_full_lane_s_head_still_stops_the_claim(postgres_store, submission):
    """Its lane's head passed over, the solo job behind it is next, before Docling's job."""
    repo = postgres_store.job_repo
    queued = await _queue_on_lanes(
        postgres_store,
        submission,
        ("marker-0", "gpu-marker"),
        ("marker-1", "gpu-marker"),
        ("solo", "gpu-marker"),
        ("docling-1", "gpu-docling"),
    )
    [running] = await repo.claim_jobs(lanes=["gpu-marker"], limit=1, owner="dual", lease_seconds=90)
    assert running.id == queued["marker-0"].id
    await postgres_store.pool.execute(
        "UPDATE jobs SET priority = priority + 1 WHERE id = ANY($1::text[])", [queued["marker-1"].id, queued["solo"].id]
    )
    await postgres_store.pool.execute("UPDATE jobs SET run_alone = true WHERE id = $1", queued["solo"].id)

    claimed = await repo.claim_jobs(
        lanes=GPU_LANES, limit=1, owner="dual", lease_seconds=90, lane_limits={"gpu-marker": 0, "gpu-docling": 1}
    )

    assert claimed == []


async def test_a_solo_job_in_a_lane_with_no_room_stops_the_claim_with_nothing_running(postgres_store, submission):
    """No room in its lane is reason enough: the worker's count of its runs may still hold one the rows have settled."""
    repo = postgres_store.job_repo
    queued = await _queue_on_lanes(postgres_store, submission, ("solo", "gpu-marker"), ("docling-1", "gpu-docling"))
    await postgres_store.pool.execute("UPDATE jobs SET run_alone = true WHERE id = $1", queued["solo"].id)

    claimed = await repo.claim_jobs(
        lanes=GPU_LANES, limit=1, owner="dual", lease_seconds=90, lane_limits={"gpu-marker": 0, "gpu-docling": 1}
    )

    assert claimed == []


async def test_a_job_given_back_on_another_lane_after_the_read_is_not_claimed_there(
    postgres_store, submission, monkeypatch
):
    """Read on Marker, moved to Docling before the claim: claimed, it would count against the wrong lane's room."""
    queued = await _queue_on_lanes(postgres_store, submission, ("moved", "gpu-marker"))
    fetchrow = asyncpg.connection.Connection.fetchrow
    moved: list[str] = []

    async def move_before_the_claim(self, query, *args, **kwargs):
        if "candidate_lock" in query and not moved:
            await self.execute("UPDATE jobs SET lane = 'gpu-docling' WHERE id = $1", queued["moved"].id)
            moved.append(queued["moved"].id)
        return await fetchrow(self, query, *args, **kwargs)

    monkeypatch.setattr(asyncpg.connection.Connection, "fetchrow", move_before_the_claim)

    claimed = await postgres_store.job_repo.claim_jobs(
        lanes=GPU_LANES, limit=1, owner="dual", lease_seconds=90, lane_limits={"gpu-marker": 1, "gpu-docling": 0}
    )

    assert moved == [queued["moved"].id]
    assert claimed == []


async def test_a_full_lane_s_backlog_is_read_once_per_claim_not_paged_through(postgres_store, submission, monkeypatch):
    """Its refills read only the lanes with room: read again, a full lane would yield one more skipped job per read."""
    await _queue_on_lanes(
        postgres_store,
        submission,
        *((f"marker-{index}", "gpu-marker") for index in range(60)),
        ("docling-0", "gpu-docling"),
    )
    reads: list[list[str]] = []
    fetch = asyncpg.connection.Connection.fetch

    async def counting_reads(self, query, *args, **kwargs):
        if "requested_lanes" in query:  # the candidate read
            reads.append(list(args[0]))
        return await fetch(self, query, *args, **kwargs)

    monkeypatch.setattr(asyncpg.connection.Connection, "fetch", counting_reads)

    claimed = await postgres_store.job_repo.claim_jobs(
        lanes=GPU_LANES, limit=3, owner="dual", lease_seconds=90, lane_limits={"gpu-marker": 0, "gpu-docling": 3}
    )

    assert [job.id for job in claimed] == ["docling-0-job"]
    assert reads == [GPU_LANES, ["gpu-docling"]]


async def test_concurrent_claimers_return_a_job_only_once(postgres_store, submission):
    await postgres_store.job_repo.enqueue(submission, default_quota=-1)

    claims = await asyncio.gather(
        *(
            postgres_store.job_repo.claim_jobs(lanes=["cpu"], limit=1, owner=f"worker-{index}", lease_seconds=90)
            for index in range(2)
        )
    )

    claimed_jobs = [job for batch in claims for job in batch]
    assert [job.id for job in claimed_jobs] == [submission.id]
    assert claimed_jobs[0].attempt == 1


@pytest.mark.parametrize(("expiry_seconds", "expected_claims"), [(-1, 1), (3600, 0)])
async def test_claim_jobs_only_takes_over_expired_foreign_fences(
    postgres_store, submission, expiry_seconds, expected_claims
):
    await postgres_store.job_repo.enqueue(submission, default_quota=-1)
    await postgres_store.pool.execute(
        "UPDATE file_fences SET holder_id = 'missing-holder', "
        "expires_at = clock_timestamp() + make_interval(secs => $3) "
        "WHERE partition_name = $1 AND file_id = $2",
        submission.partition,
        submission.file_id,
        expiry_seconds,
    )

    claimed = await postgres_store.job_repo.claim_jobs(lanes=["cpu"], limit=1, owner="worker", lease_seconds=90)

    assert len(claimed) == expected_claims
    fence = await postgres_store.file_fence_repo.get(partition=submission.partition, file_id=submission.file_id)
    assert fence.holder_id == (submission.id if expected_claims else "missing-holder")


async def test_claim_jobs_rejects_nonpositive_lease(postgres_store, submission):
    with pytest.raises(ValueError, match="lease_seconds must be positive"):
        await postgres_store.job_repo.claim_jobs(lanes=["cpu"], limit=1, owner="worker", lease_seconds=0)


async def test_claim_jobs_does_not_claim_a_job_from_a_recreated_partition(postgres_store, submission):
    repository = postgres_store.job_repo
    old_job = submission.model_copy(update={"id": "old-partition-job"})
    await repository.enqueue(old_job, default_quota=-1)
    # A delete that doesn't cancel the partition's jobs (a crash between the
    # two, a manual delete): the repository's own delete cancels them (#1604).
    await postgres_store.pool.execute("DELETE FROM partitions WHERE partition = $1", submission.partition)
    await postgres_store.partition_repo.create_partition(submission.partition)

    new_job = submission.model_copy(
        update={"id": "new-partition-job", "file_id": "new-file", "object_key": _upload_key("new-partition-job")}
    )
    await repository.enqueue(new_job, default_quota=-1)

    claimed = await repository.claim_jobs(lanes=["cpu"], limit=2, owner="worker", lease_seconds=90)

    assert [job.id for job in claimed] == [new_job.id]
    assert (await repository.get_job(old_job.id)).status is DocumentStatus.QUEUED


async def test_claim_refreshes_the_fence_already_held_by_the_job(postgres_store, submission):
    repository = postgres_store.job_repo
    await repository.enqueue(submission, default_quota=-1)
    await postgres_store.pool.execute(
        "UPDATE file_fences SET expires_at = clock_timestamp() - interval '1 second' "
        "WHERE partition_name = $1 AND file_id = $2",
        submission.partition,
        submission.file_id,
    )

    [claimed] = await repository.claim_jobs(lanes=["cpu"], limit=1, owner="worker", lease_seconds=90)

    fence = await postgres_store.file_fence_repo.get(partition=submission.partition, file_id=submission.file_id)
    assert fence.holder_id == claimed.id
    assert fence.acquired_at == claimed.heartbeat_at
    assert fence.expires_at == claimed.lease_expires_at


async def test_claim_jobs_runs_only_the_latest_queued_replacement_per_file(postgres_store, submission):
    repository = postgres_store.job_repo
    holder = submission.model_copy(update={"id": "running-holder"})
    await repository.enqueue(holder, default_quota=-1)
    await postgres_store.pool.execute("UPDATE jobs SET status = 'SERIALIZING' WHERE id = $1", holder.id)
    await postgres_store.file_fence_repo.acquire(
        partition=submission.partition,
        file_id=submission.file_id,
        kind=FileFenceKind.INDEX,
        holder_id=holder.id,
        ttl_seconds=120,
    )

    older_replace = submission.model_copy(update={"id": "older-replace", "object_key": _upload_key("older")})
    newest_replace = submission.model_copy(update={"id": "newest-replace", "object_key": _upload_key("newest")})
    await repository.enqueue(older_replace, default_quota=-1, replace=True)
    await repository.enqueue(newest_replace, default_quota=-1, replace=True)
    superseded = await repository.get_job(older_replace.id)
    assert superseded.status == DocumentStatus.CANCELLED
    assert superseded.error_reason == "superseded"
    assert superseded.superseded_by == newest_replace.id
    fence = await postgres_store.file_fence_repo.get(partition=submission.partition, file_id=submission.file_id)
    assert fence.holder_id == holder.id

    # Once the incumbent settles, only the newest queued replacement may run.
    await postgres_store.pool.execute("UPDATE jobs SET status = 'COMPLETED' WHERE id = $1", holder.id)
    claimed = await repository.claim_jobs(lanes=["cpu"], limit=2, owner="worker", lease_seconds=90)

    assert [job.id for job in claimed] == [newest_replace.id]
    fence = await postgres_store.file_fence_repo.get(partition=submission.partition, file_id=submission.file_id)
    assert fence.holder_id == newest_replace.id


async def _payload(store, job_id: str) -> dict:
    return await store.pool.fetchval("SELECT payload FROM jobs WHERE id = $1", job_id)


async def test_a_superseded_job_loses_its_callback_token_and_keeps_the_rest_of_its_payload(
    postgres_store, submission, monkeypatch
):
    # A superseded job never calls back: its token goes with the supersession.
    monkeypatch.setenv("INDEXING_SECRETS_KEY", Fernet.generate_key().decode())
    repository = postgres_store.job_repo
    older = submission.model_copy(update={"payload": {"metadata": {"doc_rev": "1"}, "workspace_ids": ["w1"]}})
    await repository.enqueue(older, default_quota=-1, callback_token="older-secret", replace=True)
    before = await _payload(postgres_store, older.id)
    assert "callback_token_encrypted" in before
    newer = older.model_copy(update={"id": "newer-replace", "object_key": _upload_key("newer-replace")})

    await repository.enqueue(newer, default_quota=-1, callback_token="newer-secret", replace=True)

    assert (await repository.get_job(older.id)).superseded_by == newer.id
    after = await _payload(postgres_store, older.id)
    assert "callback_token_encrypted" not in after
    expected = {key: value for key, value in before.items() if key != "callback_token_encrypted"}
    assert after == {**expected, "callback_done": True}
    assert "callback_token_encrypted" in await _payload(postgres_store, newer.id)


@pytest.mark.parametrize(
    "retry_token",
    [
        pytest.param("older-secret", id="its-own-token"),
        pytest.param("another-secret", id="another-token"),
        pytest.param(None, id="no-token"),
    ],
)
async def test_a_retry_of_a_superseded_job_gets_its_record_whatever_token_it_carries(
    postgres_store, submission, monkeypatch, retry_token
):
    # The server dropped the token: it has nothing to compare the retry's with.
    monkeypatch.setenv("INDEXING_SECRETS_KEY", Fernet.generate_key().decode())
    repository = postgres_store.job_repo
    await repository.enqueue(submission, default_quota=-1, callback_token="older-secret", replace=True)
    newer = submission.model_copy(update={"id": "newer-replace", "object_key": _upload_key("newer-replace")})
    await repository.enqueue(newer, default_quota=-1, callback_token="newer-secret", replace=True)

    retried = await repository.enqueue(submission, default_quota=-1, callback_token=retry_token, replace=True)

    assert (retried.id, retried.status, retried.superseded_by) == (submission.id, DocumentStatus.CANCELLED, newer.id)
    assert "callback_token_encrypted" not in await _payload(postgres_store, submission.id)
    assert (await repository.get_job(newer.id)).status == DocumentStatus.QUEUED


async def test_a_retry_bringing_a_token_its_live_job_never_had_is_still_refused(
    postgres_store, submission, monkeypatch
):
    # Only a token the server dropped is waived: a job still waiting on its
    # callback compares the retry's token as before.
    monkeypatch.setenv("INDEXING_SECRETS_KEY", Fernet.generate_key().decode())
    repository = postgres_store.job_repo
    await repository.enqueue(submission, default_quota=-1)

    with pytest.raises(ConflictError, match="INDEXING_JOB_ID_CONFLICT"):
        await repository.enqueue(submission, default_quota=-1, callback_token="a-token")


async def test_callback_done_is_the_servers_to_set(postgres_store, submission):
    with pytest.raises(ValueError, match="callback token"):
        await postgres_store.job_repo.enqueue(
            submission.model_copy(update={"payload": {"callback_done": True}}), default_quota=-1
        )


async def test_a_replacement_refused_at_quota_leaves_the_job_it_would_supersede_untouched(
    postgres_store, submission, monkeypatch
):
    monkeypatch.setenv("INDEXING_SECRETS_KEY", Fernet.generate_key().decode())
    repository = postgres_store.job_repo
    await repository.enqueue(submission, default_quota=-1, callback_token="older-secret")
    row_before = dict(await postgres_store.pool.fetchrow("SELECT * FROM jobs WHERE id = $1", submission.id))
    other_user = await _create_user(postgres_store, file_quota=0)
    refused = submission.model_copy(
        update={"id": "refused-replace", "user_id": other_user, "object_key": _upload_key("refused-replace")}
    )

    with pytest.raises(OpenRAGError) as caught:
        await repository.enqueue(refused, default_quota=-1, callback_token="newer-secret", replace=True)

    assert caught.value.code == "FILE_QUOTA_EXCEEDED"
    assert dict(await postgres_store.pool.fetchrow("SELECT * FROM jobs WHERE id = $1", submission.id)) == row_before
    assert await repository.get_job(refused.id) is None
    assert await postgres_store.pool.fetchval("SELECT count(*) FROM queue_superseded_uploads") == 0
    fence = await postgres_store.file_fence_repo.get(partition=submission.partition, file_id=submission.file_id)
    assert fence.holder_id == submission.id
    assert await _reservations(postgres_store, submission.user_id) == 1


async def test_a_replace_never_supersedes_a_ray_job_of_the_same_file(postgres_store, submission):
    # T11 is a queue rule: a Ray row of the file is the Ray path's to settle.
    await postgres_store.pool.execute(
        "INSERT INTO jobs (id, status, partition, file_id, object_key) VALUES ('ray-job', 'QUEUED', $1, $2, $3)",
        submission.partition,
        submission.file_id,
        _upload_key("ray-job"),
    )

    await postgres_store.job_repo.enqueue(submission, default_quota=-1, replace=True)

    ray_job = await postgres_store.job_repo.get_job("ray-job")
    assert (ray_job.status, ray_job.superseded_by) == (DocumentStatus.QUEUED, None)
    assert await postgres_store.pool.fetchval("SELECT count(*) FROM queue_superseded_uploads") == 0


async def test_a_freed_fence_goes_to_the_oldest_waiting_queue_job(postgres_store, submission):
    # The oldest is the one that must run first: a committed job back in
    # QUEUED is older than the replace waiting behind it. Both carry their
    # partition's id, as every job enqueue writes: one without it belongs to
    # no partition and is never handed the fence (#1622).
    for job_id, age in (("newer-waiting", 60.0), ("oldest-waiting", 120.0)):
        await postgres_store.pool.execute(
            """
            INSERT INTO jobs (id, status, partition, file_id, lane, object_key, created_at, partition_id)
            VALUES ($1, 'QUEUED', $2::text, $3, 'cpu', $4, now() - make_interval(secs => $5),
                    (SELECT id FROM partitions WHERE partition = $2::text))
            """,
            job_id,
            submission.partition,
            submission.file_id,
            _upload_key(job_id),
            age,
        )

    fence = await postgres_store.file_fence_repo.acquire(
        partition=submission.partition,
        file_id=submission.file_id,
        kind=FileFenceKind.INDEX,
        holder_id="plain-upload",
        ttl_seconds=120,
    )

    assert fence.holder_id == "oldest-waiting"


@pytest.mark.parametrize(
    ("case", "slot_goes_to"),
    [
        pytest.param("newest-replace", "newer", id="newest-replace-takes-it"),
        pytest.param("cataloged", None, id="cataloged-file-needs-none"),
        pytest.param("not-a-replace", None, id="plain-upload-is-not-a-successor"),
        pytest.param("holds-its-own", None, id="successor-with-its-own-slot-keeps-it"),
        pytest.param("other-user", None, id="another-users-job-is-not-a-successor"),
        pytest.param("still-running", None, id="a-running-jobs-slot-is-released-not-handed-on"),
    ],
)
async def test_a_settled_jobs_slot_goes_only_to_the_newest_replace_that_needs_one(
    postgres_store, submission, case, slot_goes_to
):
    # The slot moves only to a replace of a file not in the catalog, by the
    # same user, that holds none: any other waiting job either needs no slot
    # or already has its own. Among several, the newest is the one left once
    # T11 supersedes the rest.
    store = postgres_store
    user_id = submission.user_id
    # The waiting jobs below carry their partition's id, as every job enqueue
    # writes: one without it is an orphan, which gets no slot (#1622).
    await store.pool.execute("UPDATE users SET file_quota = 5 WHERE id = $1", user_id)
    await store.user_repo.try_reserve_file_slot(user_id, "settled", default_quota=-1)
    await store.pool.execute(
        "INSERT INTO jobs (id, status, partition, file_id, lane) VALUES ('settled', $3, $1, $2, 'cpu')",
        submission.partition,
        submission.file_id,
        "SERIALIZING" if case == "still-running" else "FAILED",
    )
    waiting_user = await _create_user(store, file_quota=5) if case == "other-user" else user_id
    payload = {} if case == "not-a-replace" else {"replace": True}
    for job_id, age in (("older", 120.0), ("newer", 60.0)):
        await store.pool.execute(
            """
            INSERT INTO jobs (id, status, partition, file_id, lane, user_id, payload, created_at, partition_id)
            VALUES ($1, 'QUEUED', $2::text, $3, 'cpu', $4, $5, now() - make_interval(secs => $6),
                    (SELECT id FROM partitions WHERE partition = $2::text))
            """,
            job_id,
            submission.partition,
            submission.file_id,
            waiting_user,
            payload,
            age,
        )
    if case == "cataloged":
        await store.pool.execute(
            "INSERT INTO files (file_id, partition_name, file_metadata) VALUES ($1, $2, '{}'::jsonb)",
            submission.file_id,
            submission.partition,
        )
    if case == "holds-its-own":
        for job_id in ("older", "newer"):
            await store.user_repo.try_reserve_file_slot(user_id, job_id, default_quota=-1)
    held_before = await _reservations(store, user_id)

    await store.user_repo.release_file_slot("settled")

    slots = {row["id"] for row in await store.pool.fetch("SELECT id FROM file_quota_reservations")}
    assert "settled" not in slots
    if slot_goes_to is not None:
        assert slots == {slot_goes_to}
        assert await _reservations(store, user_id) == held_before
    else:
        assert slots == ({"older", "newer"} if case == "holds-its-own" else set())
        assert await _reservations(store, user_id) == held_before - 1
    assert await _file_count(store, user_id) == await _reservations(store, user_id)


async def test_superseded_upload_cleanup_survives_failed_delete_and_job_retention(postgres_store, submission, tmp_path):
    from core.utils.object_keys import new_upload_id, upload_key
    from services.storage.fs_object_store import FsObjectStore
    from services.workers.superseded_upload_cleanup import sweep_superseded_uploads

    class IntermittentStore(FsObjectStore):
        should_fail = True

        async def delete(self, key: str) -> None:
            if self.should_fail:
                raise OSError("storage temporarily unavailable")
            await super().delete(key)

    store = IntermittentStore(tmp_path)
    old = submission.model_copy(update={"object_key": upload_key(new_upload_id())})
    new = submission.model_copy(update={"id": "new-queued-upload", "object_key": upload_key(new_upload_id())})

    async def contents():
        yield b"upload"

    for job in (old, new):
        await store.put_stream(job.object_key, contents())

    repository = postgres_store.job_repo
    await repository.enqueue(old, default_quota=-1)
    await repository.enqueue(new, default_quota=-1, replace=True)
    await sweep_superseded_uploads(repository, store)
    assert await store.exists(old.object_key)
    assert await store.exists(new.object_key)
    assert await repository.claim_superseded_uploads(limit=10, source_prefix=_SOURCE_PREFIX) == []

    await postgres_store.pool.execute(
        "UPDATE jobs SET completed_at = now() - interval '100 days' WHERE id = $1", old.id
    )
    from datetime import UTC, datetime

    assert await repository.purge_terminal_jobs(older_than=datetime.now(UTC)) == 1
    await postgres_store.pool.execute("UPDATE queue_superseded_uploads SET retry_at = clock_timestamp()")
    store.should_fail = False
    await sweep_superseded_uploads(repository, store)

    assert not await store.exists(old.object_key)
    assert await store.exists(new.object_key)
    assert await postgres_store.pool.fetchval("SELECT count(*) FROM queue_superseded_uploads") == 0


async def test_only_one_sweeper_leases_a_superseded_upload(postgres_store, submission):
    repository = postgres_store.job_repo
    await repository.enqueue(submission, default_quota=-1)
    replacement = submission.model_copy(update={"id": "new-lease-test", "object_key": _upload_key("new-lease-test")})
    await repository.enqueue(replacement, default_quota=-1, replace=True)
    records = await asyncio.gather(
        repository.claim_superseded_uploads(limit=1, source_prefix=_SOURCE_PREFIX),
        repository.claim_superseded_uploads(limit=1, source_prefix=_SOURCE_PREFIX),
    )
    [(job_id, object_key, first_lease)] = [record for batch in records for record in batch]
    assert (job_id, object_key) == (submission.id, submission.object_key)
    reused = submission.model_copy(update={"id": "old-key-reused", "file_id": "different-file"})
    with pytest.raises(ConflictError, match="INDEXING_UPLOAD_CLEANUP_PENDING"):
        await repository.enqueue(reused, default_quota=-1)
    await postgres_store.pool.execute("UPDATE queue_superseded_uploads SET retry_at = clock_timestamp()")
    [(_, _, next_lease)] = await repository.claim_superseded_uploads(limit=1, source_prefix=_SOURCE_PREFIX)
    await repository.complete_superseded_upload(job_id=job_id, lease=first_lease)
    assert await postgres_store.pool.fetchval("SELECT retry_at FROM queue_superseded_uploads") == next_lease
    await repository.complete_superseded_upload(job_id=job_id, lease=next_lease)
    assert await postgres_store.pool.fetchval("SELECT count(*) FROM queue_superseded_uploads") == 0


@pytest.mark.parametrize("reference", ["queued_job", "indexed_by_job", "source", "object_key"])
async def test_superseded_upload_is_not_claimed_while_its_object_is_referenced(postgres_store, submission, reference):
    repository = postgres_store.job_repo
    shared_key = _upload_key("shared-staged-key")
    # Another job of the same object, on another file, enqueued first: a key
    # already recorded for cleanup can't be enqueued again.
    other = submission.model_copy(update={"id": "other-user-of-key", "file_id": "other-file", "object_key": shared_key})
    superseded = submission.model_copy(update={"object_key": shared_key})
    await repository.enqueue(other, default_quota=-1)
    await repository.enqueue(superseded, default_quota=-1)
    await repository.enqueue(
        superseded.model_copy(update={"id": "replaces-shared-key", "object_key": _upload_key("new")}),
        default_quota=-1,
        replace=True,
    )
    assert await postgres_store.pool.fetchval("SELECT object_key FROM queue_superseded_uploads") == shared_key

    if reference == "queued_job":
        release_sql, release_args = "UPDATE jobs SET status = 'FAILED' WHERE id = $1", (other.id,)
    else:
        await postgres_store.pool.execute("UPDATE jobs SET status = 'COMPLETED' WHERE id = $1", other.id)
        by_catalog = reference in ("source", "object_key")
        metadata = {
            "source": {"source": f"{_SOURCE_PREFIX}{shared_key}"},
            # A row naming the key, whatever its source says (another mount, another store).
            "object_key": {"object_key": shared_key, "source": "/elsewhere/report.pdf"},
        }.get(reference, {})
        await postgres_store.pool.execute(
            "INSERT INTO files (file_id, partition_name, file_metadata, indexed_by_job) VALUES ($1, $2, $3::json, $4)",
            "cataloged-file" if by_catalog else other.file_id,
            other.partition,
            metadata,
            None if by_catalog else other.id,
        )
        release_sql, release_args = "DELETE FROM files", ()

    assert await repository.claim_superseded_uploads(limit=10, source_prefix=_SOURCE_PREFIX) == []
    await postgres_store.pool.execute(release_sql, *release_args)
    [(job_id, object_key, _)] = await repository.claim_superseded_uploads(limit=10, source_prefix=_SOURCE_PREFIX)
    assert (job_id, object_key) == (superseded.id, shared_key)


async def test_replacement_reusing_the_staged_key_does_not_schedule_its_deletion(postgres_store, submission):
    repository = postgres_store.job_repo
    await repository.enqueue(submission, default_quota=-1)
    replacement = submission.model_copy(update={"id": "same-upload-key"})
    await repository.enqueue(replacement, default_quota=-1, replace=True)
    assert (await repository.get_job(submission.id)).status is DocumentStatus.CANCELLED
    assert await postgres_store.pool.fetchval("SELECT count(*) FROM queue_superseded_uploads") == 0


async def test_superseded_legacy_key_does_not_remove_a_catalog_original(postgres_store, submission, tmp_path):
    from core.utils.object_keys import legacy_key
    from services.storage.fs_object_store import FsObjectStore
    from services.workers.superseded_upload_cleanup import sweep_superseded_uploads

    original = tmp_path / "existing.pdf"
    original.write_bytes(b"catalog original")
    submission = submission.model_copy(update={"object_key": legacy_key(original.name)})
    replacement = submission.model_copy(update={"id": "safe-replacement", "object_key": _upload_key("new")})
    repository = postgres_store.job_repo
    await repository.enqueue(submission, default_quota=-1)
    await repository.enqueue(replacement, default_quota=-1, replace=True)
    # The catalog still serves the file. The sweep never deletes a legacy/
    # object, so the record must go anyway: kept, it would refuse every later
    # job of this key (INDEXING_UPLOAD_CLEANUP_PENDING) while protecting nothing.
    await postgres_store.pool.execute(
        "INSERT INTO files (file_id, partition_name, file_metadata) VALUES ('cataloged-legacy', $1, $2::json)",
        submission.partition,
        {"source": str(original.resolve())},
    )
    await sweep_superseded_uploads(repository, FsObjectStore(tmp_path))

    assert original.read_bytes() == b"catalog original"
    assert await postgres_store.pool.fetchval("SELECT count(*) FROM queue_superseded_uploads") == 0
    reindex = submission.model_copy(update={"id": "reindex-legacy", "file_id": "cataloged-legacy"})
    assert (await repository.enqueue(reindex, default_quota=-1)).id == reindex.id


@pytest.mark.parametrize("kind", ["originals", "uploads", "markdown_sidecar"])
async def test_sweep_deletes_a_superseded_upload_but_never_a_markdown_sidecar(
    postgres_store, submission, tmp_path, kind
):
    from core.utils.object_keys import markdown_sidecar_key, new_upload_id, original_key
    from services.storage.fs_object_store import FsObjectStore
    from services.workers.superseded_upload_cleanup import sweep_superseded_uploads

    staged_key = {
        "originals": original_key(submission.partition, submission.file_id, new_upload_id(), ".pdf"),
        "uploads": upload_key(new_upload_id(), ".pdf"),
        "markdown_sidecar": markdown_sidecar_key(upload_key(new_upload_id(), ".pdf")),
    }[kind]
    store = FsObjectStore(tmp_path)
    old = submission.model_copy(update={"object_key": staged_key})
    new = submission.model_copy(
        update={"id": "replaces-staged-upload", "object_key": upload_key(new_upload_id(), ".pdf")}
    )

    async def contents():
        yield b"upload"

    for job in (old, new):
        await store.put_stream(job.object_key, contents())
    repository = postgres_store.job_repo
    await repository.enqueue(old, default_quota=-1)
    await repository.enqueue(new, default_quota=-1, replace=True)
    await sweep_superseded_uploads(repository, store)

    # A markdown sidecar is never a staged upload (D15): its record goes, its object stays.
    assert await store.exists(old.object_key) is (kind == "markdown_sidecar")
    assert await store.exists(new.object_key)
    assert await postgres_store.pool.fetchval("SELECT count(*) FROM queue_superseded_uploads") == 0


async def test_a_replace_does_not_supersede_a_committed_job_waiting_to_finish(postgres_store, submission):
    # IDX_03B_SPEC I8, P10: a job whose catalog commit went through and that is
    # back in QUEUED to finish what follows it can only end COMPLETED.
    repository = postgres_store.job_repo
    await repository.enqueue(submission, default_quota=-1)
    await postgres_store.pool.execute(
        "INSERT INTO files (file_id, partition_name, file_metadata, indexed_by_job) VALUES ($1, $2, '{}'::json, $3)",
        submission.file_id,
        submission.partition,
        submission.id,
    )
    replacement = submission.model_copy(
        update={"id": "replace-after-commit", "object_key": _upload_key("replace-after-commit")}
    )
    await repository.enqueue(replacement, default_quota=-1, replace=True)

    committed = await repository.get_job(submission.id)
    assert committed.status is DocumentStatus.QUEUED
    assert committed.superseded_by is None
    assert (await repository.get_job(replacement.id)).status is DocumentStatus.QUEUED
    fence = await postgres_store.file_fence_repo.get(partition=submission.partition, file_id=submission.file_id)
    assert fence.holder_id == submission.id
    assert await postgres_store.pool.fetchval("SELECT count(*) FROM queue_superseded_uploads") == 0
    # The catalog holds the file, so the replace takes no slot (P9).
    assert not await postgres_store.pool.fetchval(
        "SELECT EXISTS (SELECT 1 FROM file_quota_reservations WHERE id = $1)", replacement.id
    )

    # Once the committed job ends, the replace gets the fence.
    await postgres_store.pool.execute("UPDATE jobs SET status = 'COMPLETED' WHERE id = $1", submission.id)
    await postgres_store.file_fence_repo.release(
        partition=submission.partition, file_id=submission.file_id, holder_id=submission.id
    )
    fence = await postgres_store.file_fence_repo.acquire(
        partition=submission.partition,
        file_id=submission.file_id,
        kind=FileFenceKind.INDEX,
        holder_id="first-upload-after-commit",
        ttl_seconds=120,
    )
    assert fence.holder_id == replacement.id


async def test_a_delete_takes_a_freed_fence_instead_of_handing_it_to_a_waiting_replacement(postgres_store, submission):
    # Only a delete takes a file over from its queue jobs (IDX_03B_SPEC I4);
    # the handoff to a waiting replacement is for indexing and metadata.
    repository = postgres_store.job_repo
    await repository.enqueue(submission, default_quota=-1)
    await postgres_store.pool.execute("UPDATE jobs SET status = 'SERIALIZING' WHERE id = $1", submission.id)
    waiting = submission.model_copy(
        update={"id": "replace-behind-delete", "object_key": _upload_key("replace-behind-delete")}
    )
    await repository.enqueue(waiting, default_quota=-1, replace=True)
    await postgres_store.pool.execute("UPDATE jobs SET status = 'COMPLETED' WHERE id = $1", submission.id)

    fence = await postgres_store.file_fence_repo.acquire(
        partition=submission.partition,
        file_id=submission.file_id,
        kind=FileFenceKind.DELETE,
        holder_id="file-delete",
        ttl_seconds=120,
        take_over_finished_task=True,
    )
    assert (fence.kind, fence.holder_id) == (FileFenceKind.DELETE, "file-delete")


async def test_a_supersede_waits_for_an_enqueue_of_the_same_upload_key(postgres_store, submission, monkeypatch):
    # The sweep can't see a job still being enqueued. So the supersession that
    # records a key for deletion waits for an enqueue of that key, and the
    # sweep then finds its job and keeps the object.
    repository = postgres_store.job_repo
    shared_key = _upload_key("shared-while-in-flight")
    superseded = submission.model_copy(update={"object_key": shared_key})
    await repository.enqueue(superseded, default_quota=-1)
    other_user = await _create_user(postgres_store, file_quota=-1)
    in_flight = superseded.model_copy(
        update={"id": "in-flight-same-key", "file_id": "other-file", "user_id": other_user}
    )
    replacement = superseded.model_copy(
        update={"id": "supersedes-in-flight-key", "object_key": _upload_key("supersedes-in-flight-key")}
    )

    entered, proceed = asyncio.Event(), asyncio.Event()
    reserve = repository._user_repo.try_reserve_file_slot

    async def reserve_after_pause(user_id, reservation_id, **kwargs):
        if reservation_id == in_flight.id:
            entered.set()
            await proceed.wait()
        return await reserve(user_id, reservation_id, **kwargs)

    monkeypatch.setattr(repository._user_repo, "try_reserve_file_slot", reserve_after_pause)
    tasks = [asyncio.create_task(repository.enqueue(in_flight, default_quota=-1))]
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        tasks.append(asyncio.create_task(repository.enqueue(replacement, default_quota=-1, replace=True)))
        await _wait_for_upload_key_lock_waiter(postgres_store)
    finally:
        proceed.set()
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=10)

    assert await postgres_store.pool.fetchval("SELECT object_key FROM queue_superseded_uploads") == shared_key
    assert await repository.claim_superseded_uploads(limit=10, source_prefix=_SOURCE_PREFIX) == []


async def test_an_enqueue_of_a_key_being_recorded_for_deletion_waits_and_is_refused(
    postgres_store, submission, monkeypatch
):
    repository = postgres_store.job_repo
    superseded = submission.model_copy(update={"object_key": _upload_key("being-recorded")})
    await repository.enqueue(superseded, default_quota=-1)
    replacement = superseded.model_copy(update={"id": "records-the-key", "object_key": _upload_key("records-the-key")})
    other_user = await _create_user(postgres_store, file_quota=-1)
    reuse = superseded.model_copy(update={"id": "reuses-the-key", "file_id": "other-file", "user_id": other_user})

    entered, proceed = asyncio.Event(), asyncio.Event()
    transfer = repository._user_repo.transfer_replacement_file_slot

    async def transfer_after_pause(*args, **kwargs):
        # Called once the supersede has recorded the key, before it commits.
        entered.set()
        await proceed.wait()
        return await transfer(*args, **kwargs)

    monkeypatch.setattr(repository._user_repo, "transfer_replacement_file_slot", transfer_after_pause)
    tasks = [asyncio.create_task(repository.enqueue(replacement, default_quota=-1, replace=True))]
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        tasks.append(asyncio.create_task(repository.enqueue(reuse, default_quota=-1)))
        await _wait_for_upload_key_lock_waiter(postgres_store)
    finally:
        proceed.set()
        results = await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=10)

    assert results[0].id == replacement.id
    assert isinstance(results[1], ConflictError)
    assert "INDEXING_UPLOAD_CLEANUP_PENDING" in str(results[1])
    assert await repository.get_job(reuse.id) is None


async def test_failed_replacement_never_journals_its_predecessor(postgres_store, submission):
    repository = postgres_store.job_repo
    await repository.enqueue(submission, default_quota=-1)
    other_user = await _create_user(postgres_store, file_quota=0)
    replacement = submission.model_copy(
        update={"id": "denied", "user_id": other_user, "object_key": _upload_key("new-queued-upload")}
    )
    with pytest.raises(OpenRAGError, match="FILE_QUOTA_EXCEEDED"):
        await repository.enqueue(replacement, default_quota=-1, replace=True)
    assert (await repository.get_job(submission.id)).status is DocumentStatus.QUEUED
    assert await postgres_store.pool.fetchval("SELECT count(*) FROM queue_superseded_uploads") == 0


@pytest.mark.parametrize("release_fence", [False, True])
@pytest.mark.parametrize("terminal_status", ["COMPLETED", "FAILED"])
async def test_waiting_replacement_blocks_metadata_and_new_upload(
    postgres_store, submission, terminal_status, release_fence
):
    repository = postgres_store.job_repo
    fences = postgres_store.file_fence_repo
    file = {"partition": submission.partition, "file_id": submission.file_id}
    await repository.enqueue(submission, default_quota=-1)
    await postgres_store.pool.execute("UPDATE jobs SET status = 'SERIALIZING' WHERE id = $1", submission.id)
    replacement = submission.model_copy(update={"id": "waiting-replacement", "object_key": _upload_key("replacement")})
    await repository.enqueue(replacement, default_quota=-1, replace=True)

    await postgres_store.pool.execute("UPDATE jobs SET status = $2 WHERE id = $1", submission.id, terminal_status)
    if release_fence:
        assert await fences.release(**file, holder_id=submission.id)

    new_upload = submission.model_copy(update={"id": "new-upload", "object_key": _upload_key("new")})
    with pytest.raises(ConflictError, match="DOCUMENT_INDEXING_IN_PROGRESS") as refused:
        await repository.enqueue(new_upload, default_quota=-1)
    assert refused.value.extra["existing_task_id"] == replacement.id
    assert await repository.get_job(new_upload.id) is None
    assert await _reservations(postgres_store, submission.user_id) == 1

    fence = await fences.acquire(**file, kind=FileFenceKind.METADATA, holder_id="metadata", ttl_seconds=60)
    assert fence.kind is FileFenceKind.INDEX
    assert fence.holder_id == replacement.id
    assert await fences.get(**file) == fence

    await repository.enqueue(new_upload, default_quota=-1, replace=True)
    assert (await repository.get_job(replacement.id)).superseded_by == new_upload.id
    assert (await fences.get(**file)).holder_id == new_upload.id
    assert await _reservations(postgres_store, submission.user_id) == 1

    await postgres_store.pool.execute("UPDATE jobs SET status = 'CANCELLED' WHERE id = $1", new_upload.id)
    fence = await fences.acquire(**file, kind=FileFenceKind.METADATA, holder_id="metadata", ttl_seconds=60)
    assert fence.holder_id == "metadata"


async def test_acquire_does_not_restore_a_running_jobs_lost_fence(postgres_store, submission):
    fences = postgres_store.file_fence_repo
    file = {"partition": submission.partition, "file_id": submission.file_id}
    await postgres_store.job_repo.enqueue(submission, default_quota=-1)
    await postgres_store.pool.execute("UPDATE jobs SET status = 'SERIALIZING' WHERE id = $1", submission.id)
    assert await fences.take_over(
        **file, kind=FileFenceKind.DELETE, holder_id="delete", expected_holder_id=submission.id, ttl_seconds=60
    )
    assert await fences.release(**file, holder_id="delete")

    fence = await fences.acquire(**file, kind=FileFenceKind.METADATA, holder_id="metadata", ttl_seconds=60)

    assert fence.holder_id == "metadata"
    assert await fences.get(**file) == fence


async def test_newest_replacement_shares_running_upload_slot_at_quota(postgres_store, submission):
    await postgres_store.pool.execute("UPDATE users SET file_quota = 1 WHERE id = $1", submission.user_id)
    await postgres_store.job_repo.enqueue(submission, default_quota=-1)
    await postgres_store.pool.execute("UPDATE jobs SET status = 'SERIALIZING' WHERE id = $1", submission.id)
    older = submission.model_copy(update={"id": "shared-older", "object_key": _upload_key("older")})
    newest = submission.model_copy(update={"id": "shared-newest", "object_key": _upload_key("newest")})
    await postgres_store.job_repo.enqueue(older, default_quota=-1, replace=True)
    await postgres_store.job_repo.enqueue(newest, default_quota=-1, replace=True)
    assert (await postgres_store.job_repo.get_job(older.id)).status == DocumentStatus.CANCELLED
    await postgres_store.pool.execute("UPDATE jobs SET status = 'FAILED' WHERE id = $1", submission.id)
    await postgres_store.user_repo.release_file_slot(submission.id)
    assert await _reservations(postgres_store, submission.user_id) == 1
    assert await _file_count(postgres_store, submission.user_id) == 1
    assert await postgres_store.pool.fetchval("SELECT id FROM file_quota_reservations") == newest.id


async def test_concurrent_replacements_lock_user_before_inserting_jobs(postgres_store, submission, monkeypatch):
    user_id = await _create_user(postgres_store, file_quota=2)
    first = submission.model_copy(
        update={
            "id": "parallel-replacement-a",
            "file_id": "parallel-file-a",
            "user_id": user_id,
            "object_key": _upload_key("parallel-replacement-a"),
        }
    )
    second = submission.model_copy(
        update={
            "id": "parallel-replacement-b",
            "file_id": "parallel-file-b",
            "user_id": user_id,
            "object_key": _upload_key("parallel-replacement-b"),
        }
    )
    repo = postgres_store.job_repo
    original_lock = repo._user_repo.lock_replacement_quota_users
    first_locked = asyncio.Event()
    second_attempting = asyncio.Event()
    release_first = asyncio.Event()
    first_connection = []

    async def hold_first_replacement_lock(conn, partition, file_id, replacement_user_id, *args, **kwargs):
        if file_id == first.file_id:
            assert await conn.fetchval("SELECT 1 FROM jobs WHERE id = $1", first.id) is None
            await original_lock(conn, partition, file_id, replacement_user_id, *args, **kwargs)
            first_connection.append(conn)
            first_locked.set()
            await release_first.wait()
            return
        if file_id == second.file_id:
            second_attempting.set()
        await original_lock(conn, partition, file_id, replacement_user_id, *args, **kwargs)

    monkeypatch.setattr(repo._user_repo, "lock_replacement_quota_users", hold_first_replacement_lock)
    first_task = asyncio.create_task(repo.enqueue(first, default_quota=-1, replace=True))
    second_task = None
    try:
        await asyncio.wait_for(first_locked.wait(), timeout=5)
        second_task = asyncio.create_task(repo.enqueue(second, default_quota=-1, replace=True))
        await asyncio.wait_for(second_attempting.wait(), timeout=5)
        await _wait_until_blocked_by(postgres_store, first_connection[0])
        assert (
            await postgres_store.pool.fetchval(
                "SELECT count(*) FROM jobs WHERE id = ANY($1::text[])", [first.id, second.id]
            )
            == 0
        )
    finally:
        release_first.set()
        results = await asyncio.gather(
            *(task for task in (first_task, second_task) if task is not None),
            return_exceptions=True,
        )
    for result in results:
        if isinstance(result, BaseException):
            raise result
    assert await _reservations(postgres_store, user_id) == 2
    assert await _file_count(postgres_store, user_id) == 2


async def test_running_upload_success_consumes_shared_slot_once(postgres_store, submission):
    await postgres_store.pool.execute("UPDATE users SET file_quota = 1 WHERE id = $1", submission.user_id)
    await postgres_store.job_repo.enqueue(submission, default_quota=-1)
    await postgres_store.pool.execute("UPDATE jobs SET status = 'SERIALIZING' WHERE id = $1", submission.id)
    replacement = submission.model_copy(update={"id": "waiting-success", "object_key": _upload_key("replacement")})
    await postgres_store.job_repo.enqueue(replacement, default_quota=-1, replace=True)
    assert await postgres_store.document_repo.add_file_to_partition(
        submission.file_id,
        submission.partition,
        user_id=submission.user_id,
        quota_reservation_id=submission.id,
        fence_holder_id=submission.id,
    )
    await postgres_store.user_repo.release_file_slot(submission.id)
    assert await _reservations(postgres_store, submission.user_id) == 0
    assert await _file_count(postgres_store, submission.user_id) == 1


@pytest.mark.parametrize("other_quota", [0, 1])
async def test_running_upload_slot_does_not_bypass_other_users_quota(postgres_store, submission, other_quota):
    await postgres_store.pool.execute("UPDATE users SET file_quota = 1 WHERE id = $1", submission.user_id)
    await postgres_store.job_repo.enqueue(submission, default_quota=-1)
    await postgres_store.pool.execute("UPDATE jobs SET status = 'SERIALIZING' WHERE id = $1", submission.id)
    other = await _create_user(postgres_store, file_quota=other_quota)
    replacement = submission.model_copy(update={"id": f"waiting-other-user-{other_quota}", "user_id": other})
    if other_quota == 0:
        with pytest.raises(OpenRAGError, match="FILE_QUOTA_EXCEEDED"):
            await postgres_store.job_repo.enqueue(replacement, default_quota=-1, replace=True)
        assert await _reservations(postgres_store, other) == 0
        assert await _file_count(postgres_store, other) == 0
        return

    await postgres_store.job_repo.enqueue(replacement, default_quota=-1, replace=True)
    assert await _reservations(postgres_store, other) == 1
    assert await _file_count(postgres_store, other) == 1
    await postgres_store.pool.execute("UPDATE jobs SET status = 'FAILED' WHERE id = $1", submission.id)
    await postgres_store.user_repo.release_file_slot(submission.id)
    assert await _reservations(postgres_store, submission.user_id) == 0
    assert await _file_count(postgres_store, submission.user_id) == 0
    assert await _reservations(postgres_store, other) == 1
    assert await _file_count(postgres_store, other) == 1


@pytest.mark.parametrize("terminal_status", ["FAILED", "CANCELLED"])
async def test_waiting_replacement_keeps_running_upload_slot_after_failure(postgres_store, submission, terminal_status):
    await postgres_store.pool.execute("UPDATE users SET file_quota = 1 WHERE id = $1", submission.user_id)
    await postgres_store.job_repo.enqueue(submission, default_quota=-1)
    await postgres_store.pool.execute("UPDATE jobs SET status = 'SERIALIZING' WHERE id = $1", submission.id)
    replacement = submission.model_copy(update={"id": "waiting-replacement", "object_key": _upload_key("replacement")})
    await postgres_store.job_repo.enqueue(replacement, default_quota=-1, replace=True)
    assert await _reservations(postgres_store, submission.user_id) == 1
    assert await _file_count(postgres_store, submission.user_id) == 1

    await postgres_store.pool.execute("UPDATE jobs SET status = $2 WHERE id = $1", submission.id, terminal_status)
    await asyncio.gather(*(postgres_store.user_repo.release_file_slot(submission.id) for _ in range(2)))
    assert await _reservations(postgres_store, submission.user_id) == 1
    assert await _file_count(postgres_store, submission.user_id) == 1
    assert await postgres_store.pool.fetchval("SELECT id FROM file_quota_reservations") == replacement.id


async def test_retry_payload_ignores_object_key_order_but_preserves_json_types(postgres_store, submission):
    repository = postgres_store.job_repo
    first = submission.model_copy(update={"payload": {"options": {"flag": True, "items": [False, 1]}}})
    stored = await repository.enqueue(first, default_quota=-1)

    reordered = first.model_copy(update={"payload": {"options": {"items": [False, 1.0], "flag": True}}})
    assert await repository.enqueue(reordered, default_quota=-1) == stored

    for options in ({"flag": 1, "items": [False, 1]}, {"flag": True, "items": [0, 1]}):
        changed = first.model_copy(update={"payload": {"options": options}})
        with pytest.raises(ConflictError, match="INDEXING_JOB_ID_CONFLICT"):
            await repository.enqueue(changed, default_quota=-1)

    assert await repository.get_job(first.id) == stored
    assert await _reservations(postgres_store, first.user_id) == 1


@pytest.mark.parametrize(
    ("kind", "replace", "code"),
    [
        (FileFenceKind.INDEX, False, "DOCUMENT_INDEXING_IN_PROGRESS"),
        (FileFenceKind.DELETE, True, "DOCUMENT_DELETE_IN_PROGRESS"),
        (FileFenceKind.METADATA, True, "DOCUMENT_METADATA_UPDATE_IN_PROGRESS"),
    ],
)
async def test_enqueue_refuses_incompatible_fence(postgres_store, submission, kind, replace, code):
    await postgres_store.file_fence_repo.acquire(
        partition=submission.partition, file_id=submission.file_id, kind=kind, holder_id="other", ttl_seconds=120
    )
    with pytest.raises(ConflictError, match=code) as refused:
        await postgres_store.job_repo.enqueue(submission, default_quota=-1, replace=replace)
    if kind is FileFenceKind.INDEX:
        assert refused.value.extra["existing_task_id"] == "other"
    else:
        assert "existing_task_id" not in refused.value.extra
    assert await postgres_store.job_repo.get_job(submission.id) is None
    assert await _reservations(postgres_store, submission.user_id) == 0
    assert await _file_count(postgres_store, submission.user_id) == 0


async def test_replacement_behind_unreserved_holder_reserves_quota(postgres_store, submission):
    await postgres_store.file_fence_repo.acquire(
        partition=submission.partition,
        file_id=submission.file_id,
        kind=FileFenceKind.INDEX,
        holder_id="other",
        ttl_seconds=120,
    )
    row = await postgres_store.job_repo.enqueue(submission, default_quota=-1, replace=True)
    assert row.status == "QUEUED"
    assert await _reservations(postgres_store, submission.user_id) == 1
    assert await _file_count(postgres_store, submission.user_id) == 1
    fence = await postgres_store.file_fence_repo.get(partition=submission.partition, file_id=submission.file_id)
    assert fence.holder_id == "other"


async def test_replacement_inherits_queued_fence_and_reserved_quota(postgres_store, submission):
    await postgres_store.pool.execute("UPDATE users SET file_quota = 1 WHERE id = $1", submission.user_id)
    repository = postgres_store.job_repo
    await repository.enqueue(submission, default_quota=-1)
    before = await postgres_store.file_fence_repo.get(partition=submission.partition, file_id=submission.file_id)
    replacement = submission.model_copy(update={"id": "replacement", "object_key": _upload_key("replacement")})

    await repository.enqueue(replacement, default_quota=-1, replace=True)

    previous = await repository.get_job(submission.id)
    assert previous.status == DocumentStatus.CANCELLED
    assert previous.superseded_by == replacement.id
    after = await postgres_store.file_fence_repo.get(partition=submission.partition, file_id=submission.file_id)
    assert after.holder_id == replacement.id
    assert after.expires_at == before.expires_at
    assert await _file_count(postgres_store, submission.user_id) == 1
    assert await _reservations(postgres_store, submission.user_id) == 1
    assert await postgres_store.pool.fetchval("SELECT id FROM file_quota_reservations") == replacement.id


@pytest.mark.parametrize("admin_original", [False, True])
async def test_replacement_by_another_user_respects_their_quota(postgres_store, submission, admin_original):
    repository = postgres_store.job_repo
    if admin_original:
        submission.user_id = await _create_user(postgres_store, is_admin=True)
    await repository.enqueue(submission, default_quota=-1)
    other_user = await _create_user(postgres_store, file_quota=0)
    replacement = submission.model_copy(update={"id": "other-replacement", "user_id": other_user})

    with pytest.raises(OpenRAGError, match="FILE_QUOTA_EXCEEDED"):
        await repository.enqueue(replacement, default_quota=-1, replace=True)

    assert (await repository.get_job(submission.id)).status == DocumentStatus.QUEUED
    assert await repository.get_job(replacement.id) is None
    assert await _reservations(postgres_store, submission.user_id) == (0 if admin_original else 1)
    assert await _file_count(postgres_store, other_user) == 0


async def test_replacement_of_existing_file_does_not_consume_replacement_quota(postgres_store, submission):
    repository = postgres_store.job_repo
    await postgres_store.pool.execute(
        "INSERT INTO files (file_id, partition_name, file_metadata, created_by) VALUES ($1, $2, '{}'::jsonb, $3)",
        submission.file_id,
        submission.partition,
        submission.user_id,
    )
    other_user = await _create_user(postgres_store, file_quota=0)
    replacement = submission.model_copy(update={"id": "existing-file-replacement", "user_id": other_user})

    stored = await repository.enqueue(replacement, default_quota=-1, replace=True)

    assert stored.id == replacement.id
    assert await _file_count(postgres_store, other_user) == 0
    assert await _reservations(postgres_store, other_user) == 0
    assert await repository.get_job(replacement.id) is not None


@pytest.mark.parametrize("same_user", [False, True])
async def test_existing_file_replacement_releases_superseded_slot(postgres_store, submission, same_user):
    repository = postgres_store.job_repo
    upload_owner = await _create_user(postgres_store, is_admin=True)
    upload = submission.model_copy(update={"user_id": upload_owner})
    await repository.enqueue(upload, default_quota=-1)
    await postgres_store.pool.execute("UPDATE jobs SET status = 'SERIALIZING' WHERE id = $1", upload.id)
    waiting = submission.model_copy(update={"id": "waiting-for-first-upload"})
    await repository.enqueue(waiting, default_quota=-1, replace=True)
    assert await _reservations(postgres_store, waiting.user_id) == 1
    assert await postgres_store.document_repo.add_file_to_partition(
        upload.file_id, upload.partition, user_id=upload_owner, fence_holder_id=upload.id
    )
    await postgres_store.pool.execute("UPDATE jobs SET status = 'COMPLETED' WHERE id = $1", upload.id)

    replacement_user = waiting.user_id if same_user else await _create_user(postgres_store, file_quota=0)
    replacement = submission.model_copy(update={"id": "replace-catalog-file", "user_id": replacement_user})
    stored = await repository.enqueue(replacement, default_quota=-1, replace=True)

    assert stored.status == DocumentStatus.QUEUED
    superseded = await repository.get_job(waiting.id)
    assert superseded.status == DocumentStatus.CANCELLED
    assert superseded.superseded_by == replacement.id
    assert await _reservations(postgres_store, waiting.user_id) == 0
    assert await _reservations(postgres_store, replacement_user) == 0
    assert await _file_count(postgres_store, waiting.user_id) == 0
    assert await _file_count(postgres_store, replacement_user) == 0


async def test_release_racing_replacement_uses_fence_before_user(postgres_store, submission, monkeypatch):
    repository = postgres_store.job_repo
    await postgres_store.pool.execute("UPDATE users SET file_quota = 1 WHERE id = $1", submission.user_id)
    await repository.enqueue(submission, default_quota=-1)
    await postgres_store.pool.execute("UPDATE jobs SET status = 'FAILED' WHERE id = $1", submission.id)
    replacement = submission.model_copy(update={"id": "replacement-racing-release"})
    original_lock = repository._user_repo.lock_replacement_quota_users
    enqueue_has_fence = asyncio.Event()
    resume_enqueue = asyncio.Event()
    enqueue_connections = []

    async def pause_before_quota_lock(conn, partition, file_id, user_id, *args, **kwargs):
        enqueue_connections.append(conn)
        enqueue_has_fence.set()
        await resume_enqueue.wait()
        await original_lock(conn, partition, file_id, user_id, *args, **kwargs)

    monkeypatch.setattr(repository._user_repo, "lock_replacement_quota_users", pause_before_quota_lock)
    enqueue_task = asyncio.create_task(repository.enqueue(replacement, default_quota=-1, replace=True))
    tasks = [enqueue_task]
    try:
        await asyncio.wait_for(enqueue_has_fence.wait(), timeout=5)
        tasks.append(asyncio.create_task(postgres_store.user_repo.release_file_slot(submission.id)))
        await _wait_until_blocked_by(postgres_store, enqueue_connections[0])
    finally:
        resume_enqueue.set()
        results = await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=10)

    admitted, released = results
    assert admitted.status == DocumentStatus.QUEUED
    assert released is False  # The charge moved to the queued replacement.
    assert await _reservations(postgres_store, submission.user_id) == 1
    assert await _file_count(postgres_store, submission.user_id) == 1
    assert await postgres_store.pool.fetchval("SELECT id FROM file_quota_reservations") == replacement.id


@pytest.mark.parametrize("quota_case", ["existing", "unlimited", "admin"])
async def test_replacement_without_quota_charge_does_not_block_on_user_key_share(
    postgres_store, submission, quota_case
):
    user_id = await _create_user(
        postgres_store, file_quota=-1 if quota_case == "unlimited" else 0, is_admin=quota_case == "admin"
    )
    if quota_case == "existing":
        await postgres_store.pool.execute(
            "INSERT INTO files (file_id, partition_name, file_metadata, created_by) VALUES ($1, $2, '{}'::jsonb, $3)",
            submission.file_id,
            submission.partition,
            user_id,
        )
    replacement = submission.model_copy(update={"user_id": user_id})
    async with postgres_store.pool.acquire() as conn, conn.transaction():
        await conn.fetchval("SELECT id FROM users WHERE id = $1 FOR KEY SHARE", user_id)
        stored = await asyncio.wait_for(
            postgres_store.job_repo.enqueue(replacement, default_quota=-1, replace=True), timeout=5
        )
    assert stored.id == replacement.id
    assert await _reservations(postgres_store, user_id) == 0


async def test_cross_user_replacements_lock_both_users_in_id_order(postgres_store, submission, monkeypatch):
    # U < V. E1: U replaces cataloged f1, where V holds a slot, so U takes no
    # slot. E2: V replaces uncataloged f2, where U holds a slot. Had E1 locked
    # only V, E2 would lock U and wait for V while E1's INSERT waits for U's
    # KEY SHARE: a deadlock.
    repository = postgres_store.job_repo
    u = await _create_user(postgres_store, file_quota=2)
    v = await _create_user(postgres_store, file_quota=2)
    assert u < v
    # Each upload stages its own key: with a shared one, E2 would wait on
    # E1's upload-key lock and never reach the user locks this test is about.
    v_upload = submission.model_copy(
        update={"id": "v-upload-f1", "file_id": "f1", "user_id": v, "object_key": _upload_key("v-up-f1")}
    )
    u_upload = submission.model_copy(
        update={"id": "u-upload-f2", "file_id": "f2", "user_id": u, "object_key": _upload_key("u-up-f2")}
    )
    await repository.enqueue(v_upload, default_quota=-1)
    await repository.enqueue(u_upload, default_quota=-1)
    await postgres_store.pool.execute(
        "INSERT INTO files (file_id, partition_name, file_metadata, created_by) VALUES ('f1', $1, '{}'::jsonb, $2)",
        submission.partition,
        v,
    )
    e1_job = submission.model_copy(
        update={"id": "u-replaces-f1", "file_id": "f1", "user_id": u, "object_key": _upload_key("u-f1")}
    )
    e2_job = submission.model_copy(
        update={"id": "v-replaces-f2", "file_id": "f2", "user_id": v, "object_key": _upload_key("v-f2")}
    )

    original_lock = repository._user_repo.lock_replacement_quota_users
    e1_locked = asyncio.Event()
    resume_e1 = asyncio.Event()
    e1_connections = []

    async def pause_e1_after_quota_lock(conn, partition, file_id, user_id, *args, **kwargs):
        await original_lock(conn, partition, file_id, user_id, *args, **kwargs)
        if file_id == "f1":
            e1_connections.append(conn)
            e1_locked.set()
            await resume_e1.wait()

    monkeypatch.setattr(repository._user_repo, "lock_replacement_quota_users", pause_e1_after_quota_lock)
    tasks = [asyncio.create_task(repository.enqueue(e1_job, default_quota=-1, replace=True))]
    try:
        await asyncio.wait_for(e1_locked.wait(), timeout=5)
        tasks.append(asyncio.create_task(repository.enqueue(e2_job, default_quota=-1, replace=True)))
        await _wait_until_blocked_by(postgres_store, e1_connections[0])
    finally:
        resume_e1.set()
        results = await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=10)

    for result in results:
        if isinstance(result, BaseException):
            raise result
    assert [job.id for job in results] == [e1_job.id, e2_job.id]
    # f1 is cataloged: V's slot goes, U takes none. f2 isn't: V takes U's place.
    assert await _reservations(postgres_store, u) == 0
    assert await _reservations(postgres_store, v) == 1
    assert await postgres_store.pool.fetchval("SELECT id FROM file_quota_reservations") == e2_job.id


async def test_bulk_slot_cleanup_hands_off_charge_to_waiting_replacement(postgres_store, submission):
    await postgres_store.job_repo.enqueue(submission, default_quota=-1)
    await postgres_store.pool.execute("UPDATE jobs SET status = 'SERIALIZING' WHERE id = $1", submission.id)
    successor = submission.model_copy(update={"id": "successor-during-bulk-cleanup"})
    await postgres_store.job_repo.enqueue(successor, default_quota=-1, replace=True)
    await postgres_store.pool.execute("UPDATE jobs SET status = 'FAILED' WHERE id = $1", submission.id)

    released = await postgres_store.user_repo.release_stale_file_slots(
        live_ids=[successor.id], settled_ids=[submission.id], created_before=None
    )

    assert released == 0
    assert await postgres_store.pool.fetchval("SELECT id FROM file_quota_reservations") == successor.id
    assert await _file_count(postgres_store, submission.user_id) == 1


async def test_bulk_slot_cleanup_leaves_unfinished_queue_reservations_alone(postgres_store, submission):
    # IDX_03B_SPEC section 5: a queue job's id is never in #1315's live set, so
    # that sweep must skip its slot however old it is.
    from core.models.user import FileSlotGrant

    await postgres_store.job_repo.enqueue(submission, default_quota=-1)
    ray_task = "ray-task-no-actor-knows"
    grant = await postgres_store.user_repo.try_reserve_file_slot(submission.user_id, ray_task, default_quota=-1)
    assert grant is FileSlotGrant.RESERVED
    after_both = await postgres_store.pool.fetchval("SELECT clock_timestamp() + interval '1 minute'")

    released = await postgres_store.user_repo.release_stale_file_slots(
        live_ids=[], settled_ids=[], created_before=after_both
    )

    assert released == 1
    assert await postgres_store.pool.fetchval("SELECT id FROM file_quota_reservations") == submission.id
    assert await _file_count(postgres_store, submission.user_id) == 1


async def test_release_locks_user_before_waiting_for_successor(postgres_store, submission):
    pool = postgres_store.pool
    await postgres_store.job_repo.enqueue(submission, default_quota=-1)
    await pool.execute("UPDATE jobs SET status = 'SERIALIZING' WHERE id = $1", submission.id)
    successor = submission.model_copy(update={"id": "successor-during-user-delete"})
    await postgres_store.job_repo.enqueue(successor, default_quota=-1, replace=True)
    await pool.execute("UPDATE jobs SET status = 'FAILED' WHERE id = $1", submission.id)

    release = None
    deletion = None
    try:
        async with pool.acquire() as locker, locker.transaction():
            await locker.fetchval("SELECT id FROM jobs WHERE id = $1 FOR UPDATE", successor.id)
            release = asyncio.create_task(postgres_store.user_repo.release_file_slot(submission.id))
            await _wait_until_blocked_by(postgres_store, locker)
            async with pool.acquire() as probe:
                with pytest.raises(asyncpg.LockNotAvailableError):
                    await probe.fetchval("SELECT id FROM users WHERE id = $1 FOR UPDATE NOWAIT", submission.user_id)
            deletion = asyncio.create_task(postgres_store.user_repo.delete_user(submission.user_id))
    finally:
        tasks = [task for task in (release, deletion) if task is not None]
        results = await asyncio.wait_for(asyncio.gather(*tasks), timeout=10)
    assert results == [False, True]


async def test_unfinished_job_cap_applies_to_admin_and_unlimited_users(postgres_store, submission):
    admin = await _create_user(postgres_store, is_admin=True)
    first = submission.model_copy(update={"user_id": admin})
    second = first.model_copy(update={"id": "second", "file_id": "other"})
    await postgres_store.job_repo.enqueue(first, default_quota=-1, max_unfinished_per_user=1)
    with pytest.raises(OpenRAGError, match="INDEXING_QUEUE_LIMIT_REACHED") as refusal:
        await postgres_store.job_repo.enqueue(second, default_quota=-1, max_unfinished_per_user=1)
    assert refusal.value.status_code == 429
    assert refusal.value.extra["retry_after"] == 60
    assert await postgres_store.job_repo.get_job(second.id) is None
    assert await _reservations(postgres_store, admin) == 0
    await postgres_store.job_repo.enqueue(second, default_quota=-1)


@pytest.mark.parametrize("is_admin", [False, True])
@pytest.mark.parametrize("scope", ["partition", "user"])
async def test_unfinished_job_cap_serializes_concurrent_submissions(
    postgres_store, submission, monkeypatch, is_admin, scope
):
    user_id = await _create_user(postgres_store, is_admin=is_admin)
    first = submission.model_copy(update={"user_id": user_id})
    second = first.model_copy(update={"id": "second", "file_id": "other"})
    repository = postgres_store.job_repo
    if scope == "partition":
        monkeypatch.setattr(repository, "_max_unfinished_per_partition", 1)
        second.user_id = await _create_user(postgres_store, is_admin=is_admin)
    acquire_fence = repository._file_fence_repo.acquire
    fence_reached = asyncio.get_running_loop().create_future()
    release_first = asyncio.Event()

    async def pause_first_before_insert(**kwargs):
        if kwargs["holder_id"] == first.id:
            fence_reached.set_result(kwargs["_connection"])
            await release_first.wait()
        return await acquire_fence(**kwargs)

    monkeypatch.setattr(repository._file_fence_repo, "acquire", pause_first_before_insert)

    async def enqueue(job):
        return await repository.enqueue(job, default_quota=-1, max_unfinished_per_user=1)

    first_task = asyncio.create_task(enqueue(first))
    second_task = None
    try:
        connection = await asyncio.wait_for(fence_reached, timeout=5)
        second_task = asyncio.create_task(enqueue(second))
        await _wait_until_blocked_by(postgres_store, connection)
    finally:
        release_first.set()
        results = await asyncio.gather(*(task for task in (first_task, second_task) if task), return_exceptions=True)

    accepted, refused = results
    assert accepted.id == first.id
    assert isinstance(refused, OpenRAGError)
    assert refused.code == "INDEXING_QUEUE_LIMIT_REACHED"
    assert refused.extra == {"limit": scope, "retry_after": 60}
    assert await repository.get_job(second.id) is None
    assert await postgres_store.file_fence_repo.get(partition=second.partition, file_id=second.file_id) is None


async def test_quota_refusal_leaves_no_job_or_fence(postgres_store, submission):
    user_id = await _create_user(postgres_store, file_quota=0)
    job = submission.model_copy(update={"user_id": user_id})
    with pytest.raises(OpenRAGError, match="FILE_QUOTA_EXCEEDED") as refusal:
        await postgres_store.job_repo.enqueue(job, default_quota=-1)
    assert refusal.value.status_code == 403
    assert await postgres_store.job_repo.get_job(job.id) is None
    assert await postgres_store.file_fence_repo.get(partition=job.partition, file_id=job.file_id) is None
    assert await _reservations(postgres_store, user_id) == 0


async def test_callback_tokens_use_dedicated_key_and_support_rotation(postgres_store, submission, monkeypatch):
    old_key, new_key, oidc_key = (Fernet.generate_key().decode() for _ in range(3))
    monkeypatch.setenv("INDEXING_SECRETS_KEY", old_key)
    monkeypatch.setenv("OIDC_TOKEN_ENCRYPTION_KEY", oidc_key)
    stored = await postgres_store.job_repo.enqueue(submission, default_quota=-1, callback_token="callback-secret")
    persisted_payload = await postgres_store.pool.fetchval("SELECT payload FROM jobs WHERE id = $1", submission.id)
    assert stored.payload is None
    assert "callback-secret" not in str(stored.model_dump())
    ciphertext = persisted_payload["callback_token_encrypted"].encode()
    assert Fernet(old_key).decrypt(ciphertext) == b"callback-secret"
    with pytest.raises(InvalidToken):
        Fernet(oidc_key).decrypt(ciphertext)

    monkeypatch.setenv("INDEXING_SECRETS_KEY", f"{new_key},{old_key}")
    replay = await postgres_store.job_repo.enqueue(submission, default_quota=-1, callback_token="callback-secret")
    assert replay == stored
    cipher = queue_callback_cipher()
    assert Fernet(new_key).decrypt(cipher.encrypt(b"new-token")) == b"new-token"
    with pytest.raises(InvalidToken):
        cipher.decrypt(Fernet(oidc_key).encrypt(b"legacy-token"))
    with pytest.raises(ConflictError, match="INDEXING_JOB_ID_CONFLICT"):
        await postgres_store.job_repo.enqueue(submission, default_quota=-1, callback_token="different-secret")


async def test_claim_competition_assigns_one_worker_and_keeps_fence_consistent(postgres_store, submission):
    await postgres_store.job_repo.enqueue(submission, default_quota=-1)

    claims = await asyncio.gather(
        postgres_store.job_repo.claim_jobs(lanes=["cpu"], limit=1, owner="worker-a", lease_seconds=90),
        postgres_store.job_repo.claim_jobs(lanes=["cpu"], limit=1, owner="worker-b", lease_seconds=90),
    )

    claimed = [job for batch in claims for job in batch]
    assert len(claimed) == 1
    assert claimed[0].attempt == 1
    assert claimed[0].lease_owner in {"worker-a", "worker-b"}
    fence = await postgres_store.file_fence_repo.get(partition=submission.partition, file_id=submission.file_id)
    assert fence.holder_id == claimed[0].id


async def test_heartbeat_renews_only_matching_live_attempt_and_returns_cancel(postgres_store, submission):
    await postgres_store.job_repo.enqueue(submission, default_quota=-1)
    [job] = await postgres_store.job_repo.claim_jobs(lanes=["cpu"], limit=1, owner="worker", lease_seconds=90)
    await postgres_store.pool.execute("UPDATE jobs SET cancel_requested = true WHERE id = $1", job.id)

    assert (
        await postgres_store.job_repo.heartbeat_jobs(
            claims=[(job.id, job.attempt - 1)], owner="worker", lease_seconds=90
        )
        == {}
    )
    assert (
        await postgres_store.job_repo.heartbeat_jobs(
            claims=[(job.id, job.attempt)], owner="stale-worker", lease_seconds=90
        )
        == {}
    )
    assert await postgres_store.job_repo.heartbeat_jobs(
        claims=[(job.id, job.attempt)], owner="worker", lease_seconds=90
    ) == {job.id: True}

    await postgres_store.pool.execute(
        "UPDATE jobs SET lease_expires_at = clock_timestamp() + interval '1 second' WHERE id = $1", job.id
    )
    connection = await postgres_store.pool.acquire()
    try:
        async with connection.transaction():
            await connection.fetchrow("SELECT id FROM jobs WHERE id = $1 FOR UPDATE", job.id)
            heartbeat = asyncio.create_task(
                postgres_store.job_repo.heartbeat_jobs(claims=[(job.id, job.attempt)], owner="worker", lease_seconds=90)
            )
            await _wait_until_blocked_by(postgres_store, connection)
            await asyncio.sleep(1.1)
    finally:
        await postgres_store.pool.release(connection)
    assert await heartbeat == {}


async def test_batch_heartbeat_grants_leases_after_waiting_for_claim_locks(postgres_store, submission):
    repository = postgres_store.job_repo
    for job_id in ("first-claim", "second-claim"):
        await repository.enqueue(
            submission.model_copy(update={"id": job_id, "file_id": job_id}),
            default_quota=-1,
        )
    first, second = await repository.claim_jobs(lanes=["cpu"], limit=2, owner="worker", lease_seconds=90)
    async with postgres_store.pool.acquire() as connection, connection.transaction():
        await connection.fetchval("SELECT id FROM jobs WHERE id = $1 FOR UPDATE", second.id)
        heartbeat = asyncio.create_task(
            repository.heartbeat_jobs(
                claims=[(first.id, first.attempt), (second.id, second.attempt)], owner="worker", lease_seconds=1
            )
        )
        await _wait_until_blocked_by(postgres_store, connection)
        await asyncio.sleep(1.1)
        released_after = await connection.fetchval("SELECT clock_timestamp()")

    assert await heartbeat == {first.id: False, second.id: False}
    for job in (first, second):
        renewed = await repository.get_job(job.id)
        assert renewed.heartbeat_at >= released_after
        assert renewed.lease_expires_at > released_after


async def test_heartbeat_does_not_wait_for_claims_expired_at_statement_start(postgres_store, submission):
    repository = postgres_store.job_repo
    for job_id in ("live-heartbeat-claim", "expired-heartbeat-claim"):
        await repository.enqueue(
            submission.model_copy(update={"id": job_id, "file_id": job_id}),
            default_quota=-1,
        )
    live, expired = await repository.claim_jobs(lanes=["cpu"], limit=2, owner="worker", lease_seconds=90)
    await postgres_store.pool.execute(
        "UPDATE jobs SET lease_expires_at = clock_timestamp() - interval '1 second' WHERE id = $1", expired.id
    )

    async with postgres_store.pool.acquire() as connection, connection.transaction():
        await connection.fetchval("SELECT id FROM jobs WHERE id = $1 FOR UPDATE", expired.id)
        renewed = await asyncio.wait_for(
            repository.heartbeat_jobs(
                claims=[(live.id, live.attempt), (expired.id, expired.attempt)], owner="worker", lease_seconds=90
            ),
            timeout=2,
        )

    assert renewed == {live.id: False}


async def test_claim_skips_expired_fence_held_by_a_queued_job(postgres_store, submission):
    repository = postgres_store.job_repo
    holder = submission.model_copy(update={"id": "active-job", "lane": "gpu-marker"})
    await repository.enqueue(holder, default_quota=-1)
    # Model two persisted attempts for one file without exercising supersession.
    await postgres_store.pool.execute(
        """
        INSERT INTO jobs (id, partition, partition_id, file_id, user_id, lane, status)
        SELECT $1, p.partition, p.id, $3, $4, 'cpu', 'QUEUED' FROM partitions p WHERE p.partition = $2
        """,
        submission.id,
        submission.partition,
        submission.file_id,
        submission.user_id,
    )
    await postgres_store.pool.execute(
        "UPDATE file_fences SET expires_at = clock_timestamp() - interval '1 second' "
        "WHERE partition_name = $1 AND file_id = $2",
        submission.partition,
        submission.file_id,
    )

    assert await repository.claim_jobs(lanes=["cpu"], limit=1, owner="worker", lease_seconds=90) == []
    fence = await postgres_store.file_fence_repo.get(partition=submission.partition, file_id=submission.file_id)
    assert fence.holder_id == holder.id


async def test_claim_skips_queued_jobs_whose_partition_was_deleted(postgres_store, submission):
    repository = postgres_store.job_repo
    await postgres_store.pool.execute(
        """
        INSERT INTO jobs (id, partition, partition_id, file_id, user_id, lane, status, priority)
        SELECT 'orphaned-partition-job', p.partition, p.id, 'orphaned-file', $2, 'cpu', 'QUEUED', 100
          FROM partitions p WHERE p.partition = $1
        """,
        submission.partition,
        submission.user_id,
    )
    # A delete that doesn't cancel the partition's jobs: the repository's own
    # delete cancels them (#1604).
    await postgres_store.pool.execute("DELETE FROM partitions WHERE partition = $1", submission.partition)

    live_partition = "queue-claim-live-partition"
    await postgres_store.partition_repo.create_partition(live_partition)
    live_job = submission.model_copy(
        update={"id": "live-partition-job", "partition": live_partition, "file_id": "live-file", "priority": 0}
    )
    await repository.enqueue(live_job, default_quota=-1)

    claimed = await repository.claim_jobs(lanes=["cpu"], limit=1, owner="worker", lease_seconds=90)

    assert [job.id for job in claimed] == [live_job.id]
    orphan = await repository.get_job("orphaned-partition-job")
    assert orphan.status is DocumentStatus.QUEUED


async def test_claim_skips_a_partition_locked_for_concurrent_deletion(postgres_store, submission):
    repository = postgres_store.job_repo
    live_partition = "queue-claim-delete-race"
    await postgres_store.partition_repo.create_partition(live_partition)
    first = submission.model_copy(update={"id": "delete-race-first", "priority": 20})
    ready = submission.model_copy(
        update={"id": "delete-race-ready", "partition": live_partition, "file_id": "delete-race-ready", "priority": 10}
    )
    await repository.enqueue(first, default_quota=-1)
    await repository.enqueue(ready, default_quota=-1)

    async with postgres_store.pool.acquire() as connection, connection.transaction():
        await connection.fetchval(
            "SELECT partition FROM partitions WHERE partition = $1 FOR UPDATE", submission.partition
        )
        claimed = await asyncio.wait_for(
            repository.claim_jobs(lanes=["cpu"], limit=1, owner="worker", lease_seconds=90), timeout=2
        )

    assert [job.id for job in claimed] == [ready.id]


async def test_claim_refills_the_priority_window_after_skipping_locked_fence(postgres_store, submission):
    repo = postgres_store.job_repo
    first = submission.model_copy(update={"priority": 3})
    second = submission.model_copy(update={"id": "second", "file_id": "second", "priority": 2})
    other_user = await _create_user(postgres_store, file_quota=10)
    other = submission.model_copy(update={"id": "other", "file_id": "other", "user_id": other_user, "priority": 1})
    for job in (first, second, other):
        await repo.enqueue(job, default_quota=-1)

    async with postgres_store.pool.acquire() as conn, conn.transaction():
        await conn.execute("SELECT holder_id FROM file_fences WHERE holder_id = $1 FOR UPDATE", first.id)
        [claimed] = await repo.claim_jobs(lanes=["cpu"], limit=1, owner="worker", lease_seconds=90)

    assert claimed.id == second.id


async def test_claim_batch_visits_other_partitions_before_second_job(postgres_store, submission):
    # P7: fairness is between partitions, whoever uploaded the jobs.
    submission.user_id = await _create_user(postgres_store, file_quota=10)
    await postgres_store.partition_repo.create_partition("queue-admission-other")
    same_partition_jobs = [
        submission.model_copy(update={"id": f"same-{index}", "file_id": f"same-file-{index}"}) for index in range(8)
    ]
    other_partition_job = submission.model_copy(
        update={"id": "other-partition-job", "file_id": "other-file", "partition": "queue-admission-other"}
    )
    for job in [*same_partition_jobs, other_partition_job]:
        await postgres_store.job_repo.enqueue(job, default_quota=-1)

    claimed = await postgres_store.job_repo.claim_jobs(lanes=["cpu"], limit=2, owner="worker", lease_seconds=90)

    assert [job.partition for job in claimed] == [submission.partition, "queue-admission-other"]


async def test_claim_refill_keeps_selected_counts_when_the_first_lease_expires(postgres_store, submission):
    repository = postgres_store.job_repo
    fair_user = await _create_user(postgres_store, file_quota=32)
    jobs = [
        submission.model_copy(
            update={
                "id": f"refill-fair-a-{index:02d}",
                "file_id": f"refill-fair-file-{index:02d}",
                "user_id": fair_user,
                "priority": 1,
            }
        )
        for index in range(17)
    ]
    for job in jobs[:16]:
        await repository.enqueue(job, default_quota=-1)

    other_user = await _create_user(postgres_store, file_quota=10)
    await postgres_store.pool.execute(
        """
        INSERT INTO jobs (id, partition, file_id, user_id, lane, status, lease_owner, lease_expires_at)
        VALUES ('refill-fair-running-b', $1, 'refill-fair-running-file', $2, 'cpu', 'SERIALIZING',
                'other-worker', clock_timestamp() + interval '1 hour')
        """,
        submission.partition,
        other_user,
    )
    other_queued = submission.model_copy(
        update={"id": "refill-fair-queued-b", "file_id": "refill-fair-file-b", "user_id": other_user, "priority": 1}
    )
    await repository.enqueue(other_queued, default_quota=-1)
    await repository.enqueue(jobs[16], default_quota=-1)

    await postgres_store.pool.execute(
        """
        CREATE FUNCTION expire_first_refill_claim() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF OLD.id = 'refill-fair-a-00' AND OLD.status = 'QUEUED' AND NEW.status = 'SERIALIZING' THEN
                NEW.lease_expires_at := clock_timestamp() - interval '1 second';
            END IF;
            RETURN NEW;
        END;
        $$
        """
    )
    try:
        await postgres_store.pool.execute(
            "CREATE TRIGGER expire_first_refill_claim BEFORE UPDATE ON jobs "
            "FOR EACH ROW EXECUTE FUNCTION expire_first_refill_claim()"
        )
        async with postgres_store.pool.acquire() as connection, connection.transaction():
            await connection.fetch(
                "SELECT holder_id FROM file_fences WHERE holder_id = ANY($1::text[]) FOR UPDATE",
                [job.id for job in jobs[1:16]],
            )
            claimed = await repository.claim_jobs(lanes=["cpu"], limit=2, owner="worker", lease_seconds=90)
    finally:
        await postgres_store.pool.execute("DROP TRIGGER IF EXISTS expire_first_refill_claim ON jobs")
        await postgres_store.pool.execute("DROP FUNCTION IF EXISTS expire_first_refill_claim()")

    assert [job.id for job in claimed] == [jobs[0].id, other_queued.id]


async def test_claim_treats_jobs_of_a_deleted_user_like_any_partition(postgres_store, submission):
    # R17g: a deleted uploader leaves user_id NULL; the partition still has its turn.
    orphaned_jobs = [
        submission.model_copy(update={"id": f"null-user-{index}", "file_id": f"null-file-{index}"})
        for index in range(2)
    ]
    for job in orphaned_jobs:
        await postgres_store.job_repo.enqueue(job, default_quota=-1)
    await postgres_store.pool.execute("DELETE FROM users WHERE id = $1", submission.user_id)
    await postgres_store.partition_repo.create_partition("queue-admission-other")
    other_user = await _create_user(postgres_store, file_quota=10)
    other_job = submission.model_copy(
        update={
            "id": "other-user-job",
            "file_id": "other-file",
            "user_id": other_user,
            "partition": "queue-admission-other",
        }
    )
    await postgres_store.job_repo.enqueue(other_job, default_quota=-1)

    claimed = await postgres_store.job_repo.claim_jobs(lanes=["cpu"], limit=2, owner="worker", lease_seconds=90)

    assert [(job.partition, job.user_id) for job in claimed] == [
        (submission.partition, None),
        ("queue-admission-other", other_user),
    ]


async def test_claim_skips_fence_locked_by_concurrent_delete(postgres_store, submission):
    await postgres_store.job_repo.enqueue(submission, default_quota=-1)
    conn = await postgres_store.pool.acquire()
    try:
        async with conn.transaction():
            await conn.fetchrow(
                "SELECT holder_id FROM file_fences WHERE partition_name = $1 AND file_id = $2 FOR UPDATE",
                submission.partition,
                submission.file_id,
            )
            claimed = await postgres_store.job_repo.claim_jobs(lanes=["cpu"], limit=1, owner="worker", lease_seconds=90)
            assert claimed == []
            await conn.execute(
                "UPDATE file_fences SET holder_kind = 'delete', holder_id = 'delete-op' WHERE partition_name = $1 AND file_id = $2",
                submission.partition,
                submission.file_id,
            )
            await conn.execute("UPDATE jobs SET status = 'CANCELLED' WHERE id = $1", submission.id)
    finally:
        await postgres_store.pool.release(conn)

    assert await postgres_store.job_repo.claim_jobs(lanes=["cpu"], limit=1, owner="worker", lease_seconds=90) == []


@pytest.mark.parametrize("lock_fence", [False, True])
async def test_claim_skips_busy_jobs_without_leaving_a_fence(postgres_store, submission, lock_fence):
    repository = postgres_store.job_repo
    await repository.enqueue(submission, default_quota=-1)
    ready = submission.model_copy(update={"id": "ready-job", "file_id": "ready-file"})
    await repository.enqueue(ready, default_quota=-1)
    await postgres_store.pool.execute(
        "DELETE FROM file_fences WHERE partition_name = $1 AND file_id = $2",
        submission.partition,
        submission.file_id,
    )

    async with postgres_store.pool.acquire() as connection, connection.transaction():
        if lock_fence:
            await postgres_store.file_fence_repo.acquire(
                partition=submission.partition,
                file_id=submission.file_id,
                kind=FileFenceKind.DELETE,
                holder_id="delete-op",
                ttl_seconds=90,
                _connection=connection,
            )
        else:
            await connection.fetchval("SELECT id FROM jobs WHERE id = $1 FOR UPDATE", submission.id)

        claimed = await asyncio.wait_for(
            repository.claim_jobs(lanes=["cpu"], limit=1, owner="worker", lease_seconds=90),
            timeout=3,
        )
        assert [job.id for job in claimed] == [ready.id]
        visible_fence = await postgres_store.file_fence_repo.get(
            partition=submission.partition, file_id=submission.file_id
        )
        assert visible_fence is None


async def test_claim_scans_past_locked_jobs_to_fill_available_slots(postgres_store, submission):
    repository = postgres_store.job_repo
    user_id = await _create_user(postgres_store, file_quota=10)
    jobs = [
        submission.model_copy(
            update={
                "id": f"locked-scan-{index}",
                "file_id": f"locked-scan-file-{index}",
                "object_key": f"uploads/locked-scan-{index}",
                "user_id": user_id,
            }
        )
        for index in range(5)
    ]
    for job in jobs:
        await repository.enqueue(job, default_quota=-1)

    connection = await postgres_store.pool.acquire()
    try:
        async with connection.transaction():
            await connection.fetch(
                "SELECT id FROM jobs WHERE id = ANY($1::text[]) FOR UPDATE",
                [job.id for job in jobs[:4]],
            )

            claimed = await repository.claim_jobs(lanes=["cpu"], limit=1, owner="worker", lease_seconds=90)
            assert [job.id for job in claimed] == [jobs[-1].id]
    finally:
        await postgres_store.pool.release(connection)


async def test_claim_batch_skips_only_the_partition_being_deleted(postgres_store):
    # The claim locks every partition of its candidates in one statement,
    # without waiting: the one a delete holds is skipped, the others claimed.
    repository = postgres_store.job_repo
    user_id = await _create_user(postgres_store, file_quota=-1)
    jobs = {}
    for name, priority in (("a", 30), ("b", 20), ("c", 10)):
        partition = f"batch-delete-race-{name}"
        await postgres_store.partition_repo.create_partition(partition)
        jobs[name] = await repository.enqueue(
            IndexationJob(
                partition=partition,
                file_id=f"batch-delete-race-file-{name}",
                user_id=user_id,
                lane="cpu",
                object_key=_upload_key(f"batch-delete-race-file-{name}"),
                priority=priority,
            ),
            default_quota=-1,
        )

    async with postgres_store.pool.acquire() as connection, connection.transaction():
        # The order of a partition delete: its row first, then the cascade.
        await connection.execute(
            "SELECT partition FROM partitions WHERE partition = $1 FOR UPDATE", "batch-delete-race-a"
        )
        claimed = await asyncio.wait_for(
            repository.claim_jobs(lanes=["cpu"], limit=3, owner="worker", lease_seconds=90), timeout=5
        )

    assert [job.id for job in claimed] == [jobs["b"].id, jobs["c"].id]
    assert await postgres_store.pool.fetchval("SELECT status FROM jobs WHERE id = $1", jobs["a"].id) == "QUEUED"
    fence = await postgres_store.file_fence_repo.get(
        partition="batch-delete-race-a", file_id="batch-delete-race-file-a"
    )
    assert (fence.kind, fence.holder_id) == (FileFenceKind.INDEX, jobs["a"].id)


async def test_claim_refills_past_the_first_candidates_when_other_claimers_hold_them(postgres_store):
    # The first read returns a few candidates; when other claimers hold them
    # all, the claim reads again, more this time, past the ones it tried.
    repository = postgres_store.job_repo
    user_id = await _create_user(postgres_store, file_quota=-1)
    jobs = []
    for index in range(20):
        partition = f"refill-burst-{index:02d}"
        await postgres_store.partition_repo.create_partition(partition)
        jobs.append(
            await repository.enqueue(
                IndexationJob(
                    partition=partition,
                    file_id=f"refill-burst-file-{index:02d}",
                    user_id=user_id,
                    lane="cpu",
                    object_key=_upload_key(f"refill-burst-file-{index:02d}"),
                    priority=100 - index,
                ),
                default_quota=-1,
            )
        )

    async with postgres_store.pool.acquire() as connection, connection.transaction():
        # More than the first read returns, as claimers in a burst hold them.
        await connection.fetch(
            "SELECT id FROM jobs WHERE id = ANY($1::text[]) FOR UPDATE", [job.id for job in jobs[:17]]
        )
        claimed = await repository.claim_jobs(lanes=["cpu"], limit=2, owner="worker", lease_seconds=90)

    assert [job.id for job in claimed] == [jobs[17].id, jobs[18].id]


async def test_claim_does_not_take_an_expired_fence_from_a_running_queue_job(postgres_store, submission):
    repository = postgres_store.job_repo
    await repository.enqueue(submission, default_quota=-1)
    [running] = await repository.claim_jobs(lanes=["cpu"], limit=1, owner="worker-a", lease_seconds=90)

    replacement = submission.model_copy(update={"id": "waiting-replacement", "object_key": "uploads/replacement"})
    await repository.enqueue(replacement, default_quota=-1, replace=True)
    await postgres_store.pool.execute(
        "UPDATE file_fences SET expires_at = clock_timestamp() - interval '1 second' "
        "WHERE partition_name = $1 AND file_id = $2",
        submission.partition,
        submission.file_id,
    )

    assert await repository.claim_jobs(lanes=["cpu"], limit=1, owner="worker-b", lease_seconds=90) == []
    still_running = await repository.get_job(running.id)
    fence = await postgres_store.file_fence_repo.get(partition=submission.partition, file_id=submission.file_id)
    assert still_running.status is DocumentStatus.SERIALIZING
    assert still_running.lease_owner == "worker-a"
    assert fence.holder_id == running.id


async def test_callback_token_requires_encryption_key_before_admission(postgres_store, submission, monkeypatch):
    monkeypatch.delenv("INDEXING_SECRETS_KEY", raising=False)
    monkeypatch.delenv("OIDC_TOKEN_ENCRYPTION_KEY", raising=False)

    with pytest.raises(ConfigError, match="INDEXING_SECRETS_KEY is required"):
        await postgres_store.job_repo.enqueue(submission, default_quota=-1, callback_token="callback-secret")

    assert await postgres_store.job_repo.get_job(submission.id) is None
    assert await postgres_store.file_fence_repo.get(partition=submission.partition, file_id=submission.file_id) is None
    assert await _reservations(postgres_store, submission.user_id) == 0


async def test_enqueue_waits_for_partition_delete_before_reserving_quota(postgres_store, submission):
    async with postgres_store.pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT 1 FROM partitions WHERE partition = $1 FOR UPDATE", submission.partition)
            task = asyncio.create_task(postgres_store.job_repo.enqueue(submission, default_quota=-1))
            await _wait_until_blocked_by(postgres_store, conn)
            assert await _reservations(postgres_store, submission.user_id) == 0
        await asyncio.wait_for(task, timeout=5)


async def test_partition_delete_wait_does_not_block_same_user_in_other_partition(postgres_store, submission):
    blocked_partition = "queue-admission-blocked"
    await postgres_store.partition_repo.create_partition(blocked_partition)
    blocked = submission.model_copy(update={"id": "blocked-job", "partition": blocked_partition})
    other = submission.model_copy(update={"id": "other-partition-job"})
    async with postgres_store.pool.acquire() as connection:
        async with connection.transaction():
            await connection.execute("SELECT 1 FROM partitions WHERE partition = $1 FOR UPDATE", blocked_partition)
            pending = asyncio.create_task(
                postgres_store.job_repo.enqueue(blocked, default_quota=-1, max_unfinished_per_user=2)
            )
            try:
                await _wait_until_blocked_by(postgres_store, connection)
                admitted = await asyncio.wait_for(
                    postgres_store.job_repo.enqueue(other, default_quota=-1, max_unfinished_per_user=2), timeout=2
                )
                assert admitted.id == other.id
                assert not pending.done()
            except BaseException:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
                raise
        assert (await asyncio.wait_for(pending, timeout=5)).id == blocked.id


@pytest.mark.parametrize("scope", ["user", "partition"])
async def test_unfinished_queue_limit_ignores_ray_jobs(postgres_store, submission, monkeypatch, scope):
    repo = postgres_store.job_repo
    monkeypatch.setattr(repo, f"_max_unfinished_per_{scope}", 1)
    ray_job = submission.model_copy(update={"id": "ray-active", "lane": None, "file_id": "ray-file"})
    await repo.upsert_job(ray_job)
    admitted = await repo.enqueue(submission, default_quota=-1)
    assert admitted.id == submission.id


async def test_user_limit_across_partitions_and_shared_account_exemption(postgres_store, submission, monkeypatch):
    repo = postgres_store.job_repo
    users = postgres_store.user_repo
    account = await users.create_legacy_user(
        display_name="shared",
        external_user_id=None,
        email=None,
        is_admin=True,
        file_quota=None,
        unfinished_jobs_limit=1,
    )
    uid = account["id"]
    assert account["unfinished_jobs_limit"] == 1
    assert (await users.get_user_dict_by_id(uid))["unfinished_jobs_limit"] == 1
    assert next(u for u in await users.list_users_dict() if u["id"] == uid)["unfinished_jobs_limit"] == 1
    await postgres_store.partition_repo.create_partition("another")
    first = submission.model_copy(update={"user_id": uid})
    second = first.model_copy(update={"partition": "another", "id": "second", "object_key": _upload_key("second")})
    monkeypatch.setattr(repo, "_max_unfinished_per_partition", 1)
    await repo.enqueue(first, default_quota=-1)
    assert (await repo.enqueue(first, default_quota=-1)).id == first.id
    with pytest.raises(OpenRAGError) as err:
        await repo.enqueue(second, default_quota=-1)
    assert err.value.extra["limit"] == "user"
    await users.update_user(uid, unfinished_jobs_limit=-1)
    async with postgres_store.pool.acquire() as conn, conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock(hashtext('openrag.indexing.enqueue.user'), $1::integer)", uid)
        await asyncio.wait_for(repo.enqueue(second, default_quota=-1, max_unfinished_per_user=1), timeout=3)
    with pytest.raises(OpenRAGError) as err:
        await repo.enqueue(first.model_copy(update={"id": "third", "file_id": "third"}), default_quota=-1)
    assert err.value.extra["limit"] == "partition"
    assert (await users.update_user(uid, unfinished_jobs_limit=None)).unfinished_jobs_limit is None
    monkeypatch.setattr(repo, "_max_unfinished_per_partition", None)
    with pytest.raises(OpenRAGError) as err:
        await repo.enqueue(
            first.model_copy(update={"id": "third", "file_id": "third"}), default_quota=-1, max_unfinished_per_user=1
        )
    assert err.value.extra["limit"] == "user"


async def test_partition_cap_counts_running_jobs_across_lanes_until_settled(postgres_store, submission, monkeypatch):
    repo = postgres_store.job_repo
    monkeypatch.setattr(repo, "_max_unfinished_per_partition", 1)
    await repo.enqueue(submission, default_quota=-1)
    [running] = await repo.claim_jobs(lanes=["cpu"], limit=1, owner="worker", lease_seconds=60)
    other = submission.model_copy(
        update={"id": "other", "file_id": "other", "lane": "gpu-marker", "object_key": _upload_key("other")}
    )
    with pytest.raises(OpenRAGError) as err:
        await repo.enqueue(other, default_quota=-1, max_unfinished_per_user=1)
    assert err.value.status_code == 429
    assert err.value.extra == {"limit": "partition", "retry_after": 60}
    assert await _reservations(postgres_store, submission.user_id) == 1
    await repo.cancel_job(running.id)
    await repo.settle_job(job_id=running.id, attempt=running.attempt, owner="worker", status=DocumentStatus.CANCELLED)
    await repo.enqueue(other, default_quota=-1)


async def test_concurrent_replacements_fit_both_caps_at_capacity(postgres_store, submission, monkeypatch):
    repo = postgres_store.job_repo
    monkeypatch.setattr(repo, "_max_unfinished_per_partition", 1)
    monkeypatch.setattr(repo, "_max_unfinished_per_user", 1)
    await repo.enqueue(submission, default_quota=-1)
    replacements = [submission.model_copy(update={"id": key, "object_key": _upload_key(key)}) for key in ("a", "b")]
    async with asyncio.timeout(10):
        await asyncio.gather(*(repo.enqueue(job, default_quota=-1, replace=True) for job in replacements))
    first = await repo.get_job(submission.id)
    middle = await repo.get_job(first.superseded_by)
    last = await repo.get_job(middle.superseded_by)
    assert first.status == middle.status == DocumentStatus.CANCELLED
    assert last.status == DocumentStatus.QUEUED
    assert await _reservations(postgres_store, submission.user_id) == 1
    fence = await postgres_store.file_fence_repo.get_live(partition=submission.partition, file_id=submission.file_id)
    assert fence.holder_id == last.id


async def test_replacing_another_users_job_does_not_free_personal_capacity(postgres_store, submission, monkeypatch):
    repo = postgres_store.job_repo
    monkeypatch.setattr(repo, "_max_unfinished_per_partition", 2)
    monkeypatch.setattr(repo, "_max_unfinished_per_user", 1)
    await repo.enqueue(submission, default_quota=-1)
    other = await _create_user(postgres_store, file_quota=3)
    busy = submission.model_copy(
        update={"id": "busy", "file_id": "busy", "user_id": other, "object_key": _upload_key("busy")}
    )
    await repo.enqueue(busy, default_quota=-1)
    replacement = submission.model_copy(update={"id": "new", "user_id": other, "object_key": _upload_key("new")})
    with pytest.raises(OpenRAGError) as err:
        await repo.enqueue(replacement, default_quota=-1, replace=True)
    assert err.value.status_code == 429 and err.value.extra["limit"] == "user"
    original = await repo.get_job(submission.id)
    assert original.status == DocumentStatus.QUEUED and original.superseded_by is None
    assert await repo.get_job("new") is None
    assert await _reservations(postgres_store, submission.user_id) == 1
    assert await _reservations(postgres_store, other) == 1
    await repo.cancel_job(busy.id)
    await repo.enqueue(replacement, default_quota=-1, replace=True)
    assert (await repo.get_job(submission.id)).superseded_by == "new"


@pytest.mark.parametrize("committed", [True, False])
async def test_replacement_cannot_discount_a_job_that_must_finish(postgres_store, submission, monkeypatch, committed):
    repo = postgres_store.job_repo
    monkeypatch.setattr(repo, "_max_unfinished_per_partition", 1)
    await repo.enqueue(submission, default_quota=-1)
    if committed:
        await postgres_store.pool.execute(
            "INSERT INTO files (file_id, partition_name, file_metadata, indexed_by_job) VALUES ($1, $2, '{}'::json, $3)",
            submission.file_id,
            submission.partition,
            submission.id,
        )
    else:
        [running] = await repo.claim_jobs(lanes=["cpu"], limit=1, owner="worker", lease_seconds=60)
        assert running.id == submission.id
    replacement = submission.model_copy(update={"id": "new", "object_key": _upload_key("new")})
    with pytest.raises(OpenRAGError) as err:
        await repo.enqueue(replacement, default_quota=-1, replace=True)
    assert err.value.status_code == 429 and err.value.extra["limit"] == "partition"
    assert (await repo.get_job(submission.id)).superseded_by is None
    assert await repo.get_job("new") is None
