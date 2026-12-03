"""PostgreSQL coverage for retry, recovery, and attempt fencing."""

import asyncio

import pytest
import pytest_asyncio
from core.models.catalog import IndexationJob
from core.utils.exceptions import ConflictError, FileFenceLostError
from services.workers.queue_sweeper import QueueSweeper

from .test_file_quota_reservations import _create_user, _reservations

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="session")]


@pytest_asyncio.fixture(loop_scope="session")
async def submission(postgres_store):
    partition = "queue-recovery"
    await postgres_store.partition_repo.create_partition(partition)
    user_id = await _create_user(postgres_store, file_quota=2)
    return IndexationJob(partition=partition, file_id="file", user_id=user_id, lane="cpu", object_key="uploads/file")


async def test_settlement_requires_current_attempt_and_owner(postgres_store, submission):
    await postgres_store.job_repo.enqueue(submission, default_quota=-1)
    [job] = await postgres_store.job_repo.claim_jobs(lanes=["cpu"], limit=1, owner="worker", lease_seconds=90)

    assert not await postgres_store.job_repo.settle_job(
        job_id=job.id, attempt=job.attempt - 1, owner="worker", status="COMPLETED"
    )
    assert not await postgres_store.job_repo.settle_job(
        job_id=job.id, attempt=job.attempt, owner="other-worker", status="COMPLETED"
    )
    await postgres_store.document_repo.add_file_to_partition(
        file_id=job.file_id,
        partition=job.partition,
        user_id=job.user_id,
        file_metadata={},
        chunk_count=1,
        quota_reservation_id=job.id,
        fence_holder_id=job.id,
        queue_attempt=job.attempt,
        queue_owner="worker",
    )
    assert not await postgres_store.job_repo.settle_job(
        job_id=job.id, attempt=job.attempt, owner="worker", status="FAILED", error="lease lost"
    )
    assert (await postgres_store.job_repo.get_job(job.id)).status.value == "SERIALIZING"
    await postgres_store.pool.execute(
        "UPDATE jobs SET lease_expires_at = clock_timestamp() - interval '1 second' WHERE id = $1", job.id
    )
    assert (await postgres_store.job_repo.sweep_queue_jobs()).requeued == 1
    await postgres_store.pool.execute("UPDATE jobs SET available_at = clock_timestamp() WHERE id = $1", job.id)
    [job] = await postgres_store.job_repo.claim_jobs(lanes=["cpu"], limit=1, owner="recovery", lease_seconds=90)
    assert job.attempt == 2
    assert await postgres_store.job_repo.settle_job(
        job_id=job.id, attempt=job.attempt, owner="recovery", status="COMPLETED"
    )
    assert (await postgres_store.job_repo.get_job(job.id)).status.value == "COMPLETED"
    assert await postgres_store.file_fence_repo.get(partition=job.partition, file_id=job.file_id) is None


async def test_queued_cancel_releases_only_job_resources_and_journals_upload(postgres_store, submission):
    repository = postgres_store.job_repo
    await repository.enqueue(submission, default_quota=-1)
    await postgres_store.pool.execute(
        """INSERT INTO file_content_claims (partition_name, content_sha256, file_id, claim_token)
           VALUES ($1, 'a', $2, $3)""",
        submission.partition,
        submission.file_id,
        f"task:{submission.id}",
    )

    assert await repository.cancel_queue_job(submission.id) == "cancelled"
    assert await repository.cancel_queue_job(submission.id) == "terminal"
    assert (await repository.get_job(submission.id)).status.value == "CANCELLED"
    assert (
        await postgres_store.pool.fetchval(
            "SELECT EXISTS (SELECT 1 FROM file_quota_reservations WHERE id = $1)", submission.id
        )
        is False
    )
    assert (
        await postgres_store.pool.fetchval(
            "SELECT EXISTS (SELECT 1 FROM file_content_claims WHERE claim_token = $1)", f"task:{submission.id}"
        )
        is False
    )
    assert await postgres_store.file_fence_repo.get(partition=submission.partition, file_id=submission.file_id) is None
    cleanup = await postgres_store.pool.fetchrow(
        "SELECT kind, target FROM queue_external_cleanups WHERE dedupe_key = $1",
        f"uploaded-object:{submission.id}:{submission.object_key}",
    )
    assert cleanup["kind"] == "uploaded_object"
    assert cleanup["target"] == {"object_key": submission.object_key}
    assert await repository.claim_jobs(lanes=["cpu"], limit=1, owner="after-cancel", lease_seconds=90) == []


async def test_claim_wins_cancel_race_with_postgres_transaction_barrier(postgres_store, submission):
    repository = postgres_store.job_repo
    await repository.enqueue(submission, default_quota=-1)
    connection = await postgres_store.pool.acquire()
    await connection.execute("CREATE TABLE queue_test_claim_barriers (job_id text PRIMARY KEY)")
    await connection.execute(
        """CREATE FUNCTION queue_test_pause_claim() RETURNS trigger LANGUAGE plpgsql AS $$
           BEGIN
             IF EXISTS (SELECT 1 FROM queue_test_claim_barriers WHERE job_id = NEW.id) THEN
               PERFORM pg_advisory_xact_lock(hashtextextended(NEW.id, 0));
             END IF;
             RETURN NEW;
           END; $$"""
    )
    await connection.execute(
        "CREATE TRIGGER queue_test_pause_claim AFTER UPDATE OF status ON jobs "
        "FOR EACH ROW WHEN (NEW.status = 'SERIALIZING') EXECUTE FUNCTION queue_test_pause_claim()"
    )
    await connection.execute("INSERT INTO queue_test_claim_barriers VALUES ($1)", submission.id)
    await connection.execute("SELECT pg_advisory_lock(hashtextextended($1, 0))", submission.id)
    control_pid = await connection.fetchval("SELECT pg_backend_pid()")

    try:
        claim_task = asyncio.create_task(
            repository.claim_jobs(lanes=["cpu"], limit=1, owner="claim-first", lease_seconds=90)
        )
        async with asyncio.timeout(5):
            while not await connection.fetchval(
                """SELECT EXISTS (
                       SELECT 1 FROM pg_stat_activity activity
                        WHERE $1 = ANY(pg_blocking_pids(activity.pid))
                          AND activity.query LIKE '%UPDATE jobs SET attempt%'
                   )""",
                control_pid,
            ):
                await asyncio.sleep(0)
        cancellation_started = asyncio.Event()

        async def cancel_after_claim_has_locked_the_file():
            cancellation_started.set()
            return await repository.cancel_queue_job(submission.id)

        cancel_task = asyncio.create_task(cancel_after_claim_has_locked_the_file())
        await cancellation_started.wait()
        await connection.execute("SELECT pg_advisory_unlock(hashtextextended($1, 0))", submission.id)
        [claimed] = await claim_task
        assert claimed.id == submission.id
        assert await cancel_task == "requested"

        job = await repository.get_job(submission.id)
        assert job.status.value == "SERIALIZING"
        assert job.cancel_requested is True
        assert job.lease_owner == "claim-first"
        fence = await postgres_store.file_fence_repo.get(partition=submission.partition, file_id=submission.file_id)
        assert fence.holder_id == submission.id
        assert await postgres_store.pool.fetchval(
            "SELECT EXISTS (SELECT 1 FROM file_quota_reservations WHERE id = $1)", submission.id
        )
        assert await repository.settle_job(
            job_id=submission.id, attempt=claimed.attempt, owner="claim-first", status="CANCELLED"
        )
        assert (await repository.get_job(submission.id)).status.value == "CANCELLED"
        assert not await postgres_store.pool.fetchval(
            "SELECT EXISTS (SELECT 1 FROM file_quota_reservations WHERE id = $1)", submission.id
        )
        assert (
            await postgres_store.file_fence_repo.get(partition=submission.partition, file_id=submission.file_id) is None
        )
    finally:
        await connection.execute("SELECT pg_advisory_unlock(hashtextextended($1, 0))", submission.id)
        await connection.execute("DROP TRIGGER IF EXISTS queue_test_pause_claim ON jobs")
        await connection.execute("DROP FUNCTION IF EXISTS queue_test_pause_claim()")
        await connection.execute("DROP TABLE IF EXISTS queue_test_claim_barriers")
        await postgres_store.pool.release(connection)


async def test_cancellation_wins_claim_race_with_transaction_barrier(postgres_store, submission, monkeypatch):
    repository = postgres_store.job_repo
    await repository.enqueue(submission, default_quota=-1)
    entered, proceed = asyncio.Event(), asyncio.Event()
    release_slot = repository._user_repo.release_file_slot

    async def pause_cancellation_before_commit(reservation_id, **kwargs):
        if reservation_id == submission.id and kwargs.get("_connection") is not None:
            entered.set()
            await proceed.wait()
        return await release_slot(reservation_id, **kwargs)

    monkeypatch.setattr(repository._user_repo, "release_file_slot", pause_cancellation_before_commit)
    cancel_task = asyncio.create_task(repository.cancel_queue_job(submission.id))
    await asyncio.wait_for(entered.wait(), timeout=5)

    assert await repository.claim_jobs(lanes=["cpu"], limit=1, owner="claim-after-cancel", lease_seconds=90) == []
    proceed.set()
    assert await cancel_task == "cancelled"
    job = await repository.get_job(submission.id)
    assert job.status.value == "CANCELLED"
    assert job.lease_owner is None
    assert not await postgres_store.pool.fetchval(
        "SELECT EXISTS (SELECT 1 FROM file_quota_reservations WHERE id = $1)", submission.id
    )
    assert await postgres_store.file_fence_repo.get(partition=submission.partition, file_id=submission.file_id) is None
    cleanup = await postgres_store.pool.fetchval(
        "SELECT target FROM queue_external_cleanups WHERE dedupe_key = $1",
        f"uploaded-object:{submission.id}:{submission.object_key}",
    )
    assert cleanup == {"object_key": submission.object_key}


async def test_expired_content_claim_stays_owned_by_an_unfinished_queue_job(postgres_store, submission):
    repository = postgres_store.job_repo
    await repository.enqueue(submission, default_quota=-1)
    await postgres_store.pool.execute(
        """INSERT INTO file_content_claims (
               partition_name, content_sha256, file_id, claim_token, expires_at
           ) VALUES ($1, 'long-wait-hash', $2, $3, clock_timestamp() - interval '25 hours')""",
        submission.partition,
        submission.file_id,
        f"task:{submission.id}",
    )

    conflicting_file = await postgres_store.document_repo.claim_content_sha256(
        file_id="other-file",
        partition=submission.partition,
        content_sha256="long-wait-hash",
        claim_token="other-task",
    )

    assert conflicting_file == submission.file_id
    assert (
        await postgres_store.document_repo.get_recoverable_content_sha256_claim(
            partition=submission.partition,
            content_sha256="long-wait-hash",
        )
        is None
    )


async def test_running_cancel_is_reported_by_heartbeat_and_settled_with_exact_cleanup(postgres_store, submission):
    repository = postgres_store.job_repo
    await repository.enqueue(submission, default_quota=-1)
    [job] = await repository.claim_jobs(lanes=["cpu"], limit=1, owner="worker", lease_seconds=90)

    assert await repository.cancel_queue_job(job.id) == "requested"
    assert await repository.heartbeat_jobs(claims=[(job.id, job.attempt)], owner="worker", lease_seconds=90) == {
        job.id: True
    }
    assert await repository.settle_job(job_id=job.id, attempt=job.attempt, owner="worker", status="CANCELLED")
    cleanup = await postgres_store.pool.fetchrow(
        """SELECT kind, target FROM queue_external_cleanups
             WHERE dedupe_key = $1""",
        f"staged-vectors:{job.id}:{job.attempt}",
    )
    assert cleanup["kind"] == "staged_vectors"
    assert cleanup["target"] == {
        "partition": job.partition,
        "file_id": job.file_id,
        "_openrag_indexing_task_id": job.id,
        "_openrag_indexing_attempt": job.attempt,
    }
    assert (await repository.get_job(job.id)).status.value == "CANCELLED"


async def test_sweeper_settles_expired_cancelled_attempt_without_requeue(postgres_store, submission):
    repository = postgres_store.job_repo
    await repository.enqueue(submission, default_quota=-1)
    [job] = await repository.claim_jobs(lanes=["cpu"], limit=1, owner="worker", lease_seconds=90)
    assert await repository.cancel_queue_job(job.id) == "requested"
    await postgres_store.pool.execute(
        "UPDATE jobs SET lease_expires_at = clock_timestamp() - interval '1 second' WHERE id = $1", job.id
    )

    result = await repository.sweep_queue_jobs()

    assert result.cancelled == 1
    assert result.requeued == 0
    assert (await repository.get_job(job.id)).status.value == "CANCELLED"
    assert await repository.claim_jobs(lanes=["cpu"], limit=1, owner="replacement-worker", lease_seconds=90) == []


async def test_cleanup_handoff_replays_after_interruption_and_is_idempotent(postgres_store, submission):
    repository = postgres_store.job_repo
    await repository.enqueue(submission, default_quota=-1)
    assert await repository.cancel_queue_job(submission.id) == "cancelled"
    claimed = await repository.claim_external_cleanups(owner="crashed-sweeper", limit=10)
    assert len(claimed) == 1
    assert claimed[0]["target"] == {"object_key": submission.object_key}

    # Simulate the external delete succeeding before the sweeper crashed.
    assert await repository.retry_external_cleanup(cleanup_id=claimed[0]["id"], owner="crashed-sweeper")
    replayed = await repository.claim_external_cleanups(owner="restarted-sweeper", limit=10)
    assert [row["id"] for row in replayed] == [claimed[0]["id"]]
    assert await repository.complete_external_cleanup(cleanup_id=claimed[0]["id"], owner="restarted-sweeper")
    assert not await repository.complete_external_cleanup(cleanup_id=claimed[0]["id"], owner="restarted-sweeper")
    assert await repository.claim_external_cleanups(owner="later-sweeper", limit=10) == []


async def test_delete_takes_over_fence_cancels_waiting_replacement_and_blocks_catalog_commit(
    postgres_store, submission
):
    repository = postgres_store.job_repo
    await repository.enqueue(submission, default_quota=-1)
    [running] = await repository.claim_jobs(lanes=["cpu"], limit=1, owner="worker", lease_seconds=90)
    replacement = submission.model_copy(update={"id": "waiting-replacement", "object_key": "uploads/replacement"})
    await repository.enqueue(replacement, default_quota=-1, replace=True)

    assert (
        await repository.cancel_file_queue_jobs(
            partition=running.partition,
            file_id=running.file_id,
            delete_holder_id="delete-operation",
            ttl_seconds=90,
        )
        == "acquired"
    )
    assert (await repository.get_job(running.id)).status.value == "SERIALIZING"
    assert (await repository.get_job(running.id)).cancel_requested is True
    assert (await repository.get_job(replacement.id)).status.value == "CANCELLED"
    fence = await postgres_store.file_fence_repo.get(partition=running.partition, file_id=running.file_id)
    assert fence.holder_id == "delete-operation"
    with pytest.raises(FileFenceLostError):
        await postgres_store.document_repo.add_file_to_partition(
            file_id=running.file_id,
            partition=running.partition,
            user_id=running.user_id,
            file_metadata={},
            chunk_count=1,
            quota_reservation_id=running.id,
            fence_holder_id=running.id,
            queue_attempt=running.attempt,
            queue_owner="worker",
        )
    assert await repository.settle_job(job_id=running.id, attempt=running.attempt, owner="worker", status="CANCELLED")
    assert (await repository.get_job(running.id)).status.value == "CANCELLED"
    with pytest.raises(ConflictError):
        await repository.enqueue(
            submission.model_copy(update={"id": "after-delete", "object_key": "uploads/after-delete"}),
            default_quota=-1,
        )


async def test_newest_waiting_replacement_is_claimed_after_running_holder_settles(postgres_store, submission):
    repository = postgres_store.job_repo
    await repository.enqueue(submission, default_quota=-1)
    [holder] = await repository.claim_jobs(lanes=["cpu"], limit=1, owner="holder", lease_seconds=90)
    assert await postgres_store.document_repo.add_file_to_partition(
        file_id=holder.file_id,
        partition=holder.partition,
        user_id=holder.user_id,
        file_metadata={},
        chunk_count=1,
        quota_reservation_id=holder.id,
        fence_holder_id=holder.id,
        queue_attempt=holder.attempt,
        queue_owner="holder",
    )
    first = submission.model_copy(update={"id": "replace-first", "object_key": "uploads/replace-first"})
    newest = submission.model_copy(update={"id": "replace-newest", "object_key": "uploads/replace-newest"})
    await repository.enqueue(first, default_quota=-1, replace=True)
    await repository.enqueue(newest, default_quota=-1, replace=True)

    assert (await repository.get_job(first.id)).status.value == "CANCELLED"
    assert await repository.settle_job(job_id=holder.id, attempt=holder.attempt, owner="holder", status="COMPLETED")
    [claimed] = await repository.claim_jobs(lanes=["cpu"], limit=1, owner="replacement-worker", lease_seconds=90)
    assert claimed.id == newest.id


async def test_replacement_keeps_its_callback_after_cancelled_holder_releases_fence(postgres_store, submission):
    repository = postgres_store.job_repo
    original = submission.model_copy(update={"payload": {"callback_url": "https://old.example/callback"}})
    await repository.enqueue(original, default_quota=-1)
    [running] = await repository.claim_jobs(lanes=["cpu"], limit=1, owner="holder", lease_seconds=90)
    replacement = submission.model_copy(
        update={"id": "callback-replacement", "payload": {"callback_url": "https://new.example/callback"}}
    )
    await repository.enqueue(replacement, default_quota=-1, replace=True)

    assert await repository.cancel_queue_job(running.id) == "requested"
    assert await repository.settle_job(job_id=running.id, attempt=running.attempt, owner="holder", status="CANCELLED")
    [claimed] = await repository.claim_jobs(lanes=["cpu"], limit=1, owner="replacement-worker", lease_seconds=90)

    assert claimed.id == replacement.id
    assert claimed.payload["callback_url"] == "https://new.example/callback"
    old_payload, replacement_payload = await postgres_store.pool.fetch(
        "SELECT id, payload FROM jobs WHERE id = ANY($1::text[])", [running.id, replacement.id]
    )
    payloads = {row["id"]: row["payload"] for row in [old_payload, replacement_payload]}
    assert payloads[running.id]["callback_url"] == "https://old.example/callback"
    assert payloads[replacement.id]["callback_url"] == "https://new.example/callback"
    assert (await repository.get_job(running.id)).status.value == "CANCELLED"


async def test_partition_delete_cancels_queue_jobs_and_keeps_running_attempt_fenced(postgres_store, submission):
    repository = postgres_store.job_repo
    queued = submission.model_copy(update={"id": "partition-queued", "file_id": "queued-file"})
    running_job = submission.model_copy(update={"id": "partition-running", "file_id": "running-file"})
    await repository.enqueue(queued, default_quota=-1)
    await repository.enqueue(running_job, default_quota=-1)
    await postgres_store.pool.execute(
        "UPDATE jobs SET available_at = clock_timestamp() + interval '1 minute' WHERE id = $1", queued.id
    )
    [running] = await repository.claim_jobs(lanes=["cpu"], limit=1, owner="worker", lease_seconds=90)
    assert running.id == running_job.id

    assert await postgres_store.partition_repo.delete_partition(submission.partition)

    assert (await repository.get_job(queued.id)).status.value == "CANCELLED"
    assert (await repository.get_job(running.id)).cancel_requested is True
    assert await repository.settle_job(job_id=running.id, attempt=running.attempt, owner="worker", status="CANCELLED")
    assert (await repository.get_job(running.id)).status.value == "CANCELLED"


async def test_settlement_holds_fence_and_unfinished_status_until_commit(postgres_store, submission, monkeypatch):
    repository = postgres_store.job_repo
    await repository.enqueue(submission, default_quota=-1)
    [running] = await repository.claim_jobs(lanes=["cpu"], limit=1, owner="worker", lease_seconds=90)
    entered, proceed = asyncio.Event(), asyncio.Event()
    release = repository._user_repo.release_file_slot

    async def pause_settlement(reservation_id, **kwargs):
        if reservation_id == running.id and kwargs.get("_connection") is not None:
            entered.set()
            await proceed.wait()
        return await release(reservation_id, **kwargs)

    monkeypatch.setattr(repository._user_repo, "release_file_slot", pause_settlement)
    settlement = asyncio.create_task(
        repository.settle_job(job_id=running.id, attempt=running.attempt, owner="worker", status="FAILED")
    )
    await asyncio.wait_for(entered.wait(), timeout=5)
    assert (await repository.get_job(running.id)).status.value == "SERIALIZING"
    assert (
        await postgres_store.file_fence_repo.get(partition=running.partition, file_id=running.file_id)
    ).holder_id == (running.id)
    assert await repository.claim_jobs(lanes=["cpu"], limit=1, owner="replacement-worker", lease_seconds=90) == []
    proceed.set()
    assert await settlement
    assert (await repository.get_job(running.id)).status.value == "FAILED"
    assert await postgres_store.file_fence_repo.get(partition=running.partition, file_id=running.file_id) is None


async def test_fence_release_requires_current_queue_attempt(postgres_store, submission):
    await postgres_store.job_repo.enqueue(submission, default_quota=-1)
    [job] = await postgres_store.job_repo.claim_jobs(lanes=["cpu"], limit=1, owner="worker", lease_seconds=90)

    assert not await postgres_store.file_fence_repo.release(
        partition=job.partition,
        file_id=job.file_id,
        holder_id=job.id,
        queue_attempt=job.attempt - 1,
        queue_owner="worker",
    )
    assert (await postgres_store.file_fence_repo.get(partition=job.partition, file_id=job.file_id)).holder_id == job.id
    assert await postgres_store.file_fence_repo.release(
        partition=job.partition,
        file_id=job.file_id,
        holder_id=job.id,
        queue_attempt=job.attempt,
        queue_owner="worker",
    )


async def test_fence_renewal_requires_current_queue_attempt(postgres_store, submission):
    await postgres_store.job_repo.enqueue(submission, default_quota=-1)
    [job] = await postgres_store.job_repo.claim_jobs(lanes=["cpu"], limit=1, owner="worker-a", lease_seconds=90)

    assert await postgres_store.file_fence_repo.renew(
        partition=job.partition,
        file_id=job.file_id,
        holder_id=job.id,
        ttl_seconds=90,
        queue_attempt=job.attempt,
        queue_owner="worker-a",
    )
    await postgres_store.pool.execute(
        "UPDATE jobs SET attempt = attempt + 1, lease_owner = 'worker-b' WHERE id = $1", job.id
    )

    assert not await postgres_store.file_fence_repo.renew(
        partition=job.partition,
        file_id=job.file_id,
        holder_id=job.id,
        ttl_seconds=90,
        queue_attempt=job.attempt,
        queue_owner="worker-a",
    )
    assert (
        await postgres_store.file_fence_repo.renew_all(
            [(job.partition, job.file_id, job.id, job.attempt + 1, "worker-b")],
            ttl_seconds=90,
        )
        == 1
    )


async def test_catalog_marker_is_written_with_queue_add_and_replace(postgres_store, submission):
    repository = postgres_store.job_repo
    await repository.enqueue(submission, default_quota=-1)
    [first] = await repository.claim_jobs(lanes=["cpu"], limit=1, owner="worker-a", lease_seconds=90)
    assert await postgres_store.document_repo.add_file_to_partition(
        file_id=first.file_id,
        partition=first.partition,
        user_id=first.user_id,
        file_metadata={"degraded_stages": []},
        chunk_count=2,
        quota_reservation_id=first.id,
        fence_holder_id=first.id,
        queue_attempt=first.attempt,
        queue_owner="worker-a",
        indexed_topic_tags=["finance", "risk"],
    )
    marker = await postgres_store.document_repo.get_queue_catalog_commit(first.file_id, first.partition)
    assert marker is not None
    assert (marker["indexed_by_job"], marker["indexed_by_attempt"], marker["chunk_count"]) == (first.id, 1, 2)
    assert marker["indexed_topic_tags"] == ["finance", "risk"]
    assert await repository.settle_job(job_id=first.id, attempt=first.attempt, owner="worker-a", status="COMPLETED")

    replacement = submission.model_copy(update={"id": "queue-admission-replacement"})
    await repository.enqueue(replacement, default_quota=-1, replace=True)
    [second] = await repository.claim_jobs(lanes=["cpu"], limit=1, owner="worker-b", lease_seconds=90)
    with pytest.raises(ValueError, match="requires a list of chunk IDs"):
        await postgres_store.document_repo.update_file_in_partition(
            file_id=second.file_id,
            partition=second.partition,
            file_metadata={"degraded_stages": ["not-committed"]},
            chunk_count=99,
            fence_holder_id=second.id,
            queue_attempt=second.attempt,
            queue_owner="worker-b",
            queue_vector_cleanup={"collection": "default", "chunk_ids": "malformed"},
            indexed_topic_tags=["not-committed"],
        )
    marker = await postgres_store.document_repo.get_queue_catalog_commit(second.file_id, second.partition)
    assert marker is not None
    assert (marker["indexed_by_job"], marker["indexed_by_attempt"], marker["chunk_count"]) == (first.id, 1, 2)
    assert (
        await postgres_store.document_repo.get_pending_queue_vector_cleanups(job_id=second.id, attempt=second.attempt)
        == []
    )

    assert await postgres_store.document_repo.update_file_in_partition(
        file_id=second.file_id,
        partition=second.partition,
        file_metadata={"degraded_stages": []},
        chunk_count=3,
        fence_holder_id=second.id,
        queue_attempt=second.attempt,
        queue_owner="worker-b",
        queue_vector_cleanup={"collection": "default", "chunk_ids": ["old-chunk-1", "old-chunk-2"]},
        indexed_topic_tags=["legal"],
    )
    marker = await postgres_store.document_repo.get_queue_catalog_commit(second.file_id, second.partition)
    assert marker is not None
    assert (marker["indexed_by_job"], marker["indexed_by_attempt"], marker["chunk_count"]) == (second.id, 1, 3)
    assert marker["indexed_topic_tags"] == ["legal"]
    assert (
        await postgres_store.pool.fetchval(
            "SELECT indexed_published FROM files WHERE partition_name = $1 AND file_id = $2",
            second.partition,
            second.file_id,
        )
        is False
    )
    [cleanup] = await postgres_store.document_repo.get_pending_queue_vector_cleanups(
        job_id=second.id, attempt=second.attempt
    )
    assert (cleanup["partition_name"], cleanup["file_id"]) == (second.partition, second.file_id)
    assert cleanup["collection_name"] == "default"
    assert cleanup["chunk_ids"] == ["old-chunk-1", "old-chunk-2"]
    assert not await repository.settle_job(
        job_id=second.id, attempt=second.attempt, owner="worker-b", status="COMPLETED"
    )
    await postgres_store.pool.execute(
        "UPDATE jobs SET status = 'FAILED', error_reason = 'poison', completed_at = now() - interval '1 day' WHERE id = $1",
        second.id,
    )
    await repository.sweep_queue_jobs(retention_seconds=0)
    terminal = await repository.get_job(second.id)
    assert terminal is not None
    assert terminal.status.value == "FAILED"
    assert terminal.error_reason == "poison"
    assert await postgres_store.file_fence_repo.get(partition=second.partition, file_id=second.file_id) is None
    assert (
        await postgres_store.pool.fetchval("SELECT 1 FROM jobs WHERE id = $1 AND status = 'QUEUED'", second.id) is None
    )

    class VectorStore:
        def __init__(self) -> None:
            self.deleted = []
            self.published = []

        async def collection_exists(self, collection: str) -> bool:
            return collection == "default"

        async def delete(self, chunk_ids, collection: str) -> int:
            self.deleted.append((list(chunk_ids), collection))
            return len(chunk_ids)

        async def publish_staged_attempt(self, **kwargs) -> int:
            self.published.append(kwargs)
            return 1

    vector_store = VectorStore()
    await QueueSweeper(
        repository,
        document_repo=postgres_store.document_repo,
        vector_store=vector_store,
    ).run_once()
    assert vector_store.published == [
        {
            "partition": second.partition,
            "file_id": second.file_id,
            "task_id": second.id,
            "attempt": second.attempt,
            "collection": "default",
        }
    ]
    assert vector_store.deleted == [(["old-chunk-1", "old-chunk-2"], "default")]
    assert (
        await postgres_store.document_repo.get_pending_queue_vector_cleanups(job_id=second.id, attempt=second.attempt)
        == []
    )
    await repository.sweep_queue_jobs(retention_seconds=0)
    assert await repository.get_job(second.id) is None


async def test_topic_tag_commit_rejects_a_stale_queue_attempt(postgres_store, submission):
    repository = postgres_store.job_repo
    await repository.enqueue(submission, default_quota=-1)
    [claim] = await repository.claim_jobs(lanes=["cpu"], limit=1, owner="worker-a", lease_seconds=90)
    assert await postgres_store.document_repo.add_file_to_partition(
        file_id=claim.file_id,
        partition=claim.partition,
        user_id=claim.user_id,
        file_metadata={},
        chunk_count=1,
        quota_reservation_id=claim.id,
        fence_holder_id=claim.id,
        queue_attempt=claim.attempt,
        queue_owner="worker-a",
    )
    tag_repo = postgres_store.topic_tag_repo

    assert await tag_repo.replace_for_queue_attempt(
        document_id=claim.file_id,
        partition=claim.partition,
        tags=["committed"],
        job_id=claim.id,
        attempt=claim.attempt,
        owner="worker-a",
    )
    await postgres_store.pool.execute(
        "UPDATE jobs SET attempt = attempt + 1, lease_owner = 'worker-b' WHERE id = $1",
        claim.id,
    )

    assert not await tag_repo.replace_for_queue_attempt(
        document_id=claim.file_id,
        partition=claim.partition,
        tags=["stale"],
        job_id=claim.id,
        attempt=claim.attempt,
        owner="worker-a",
    )
    assert [row["tag"] for row in await tag_repo.get_by_document(claim.file_id, claim.partition)] == ["committed"]


async def test_topic_tag_commit_rejects_an_attempt_that_lost_the_file_fence(postgres_store, submission):
    repository = postgres_store.job_repo
    await repository.enqueue(submission, default_quota=-1)
    [claim] = await repository.claim_jobs(lanes=["cpu"], limit=1, owner="worker-a", lease_seconds=90)
    assert await postgres_store.document_repo.add_file_to_partition(
        file_id=claim.file_id,
        partition=claim.partition,
        user_id=claim.user_id,
        file_metadata={},
        chunk_count=1,
        quota_reservation_id=claim.id,
        fence_holder_id=claim.id,
        queue_attempt=claim.attempt,
        queue_owner="worker-a",
    )
    tag_repo = postgres_store.topic_tag_repo
    assert await tag_repo.replace_for_queue_attempt(
        document_id=claim.file_id,
        partition=claim.partition,
        tags=["committed"],
        job_id=claim.id,
        attempt=claim.attempt,
        owner="worker-a",
    )
    await postgres_store.pool.execute(
        "UPDATE file_fences SET holder_id = 'delete-operation' WHERE partition_name = $1 AND file_id = $2",
        claim.partition,
        claim.file_id,
    )

    assert not await tag_repo.replace_for_queue_attempt(
        document_id=claim.file_id,
        partition=claim.partition,
        tags=["stale"],
        job_id=claim.id,
        attempt=claim.attempt,
        owner="worker-a",
    )
    assert [row["tag"] for row in await tag_repo.get_by_document(claim.file_id, claim.partition)] == ["committed"]


async def test_stage_progress_requires_the_exact_live_queue_attempt_owner(postgres_store, submission):
    from core.models.stage_progress import StageProgressSummary, StageTaskPhase

    await postgres_store.job_repo.enqueue(submission, default_quota=-1)
    [claim] = await postgres_store.job_repo.claim_jobs(lanes=["cpu"], limit=1, owner="worker-a", lease_seconds=90)
    summary = StageProgressSummary(task_id=claim.id, attempt=claim.attempt, phase=StageTaskPhase.PREPARING)

    rejected = await postgres_store.job_repo.write_stage_progress(
        events=[],
        summaries=[summary],
        worker_attempt_owners={(claim.id, claim.attempt): "worker-b"},
    )
    assert rejected.coverage == []
    assert rejected.conflicted_attempts == [(claim.id, claim.attempt)]
    assert await postgres_store.job_repo.get_stage_progress_summaries([claim.id]) == {}

    accepted = await postgres_store.job_repo.write_stage_progress(
        events=[],
        summaries=[summary],
        worker_attempt_owners={(claim.id, claim.attempt): "worker-a"},
    )
    assert [(row.task_id, row.attempt) for row in accepted.coverage] == [(claim.id, claim.attempt)]

    await postgres_store.pool.execute(
        "UPDATE file_fences SET holder_id = 'delete-operation' WHERE partition_name = $1 AND file_id = $2",
        claim.partition,
        claim.file_id,
    )
    stale_after_fence_transfer = await postgres_store.job_repo.write_stage_progress(
        events=[],
        summaries=[summary.model_copy(update={"snapshot_revision": 1})],
        worker_attempt_owners={(claim.id, claim.attempt): "worker-a"},
    )

    assert stale_after_fence_transfer.coverage == []
    assert stale_after_fence_transfer.conflicted_attempts == [(claim.id, claim.attempt)]
    assert (await postgres_store.job_repo.get_stage_progress_summaries([claim.id]))[claim.id].snapshot_revision == 0


async def test_sweeper_requeues_expired_lease_without_releasing_its_fence(postgres_store, submission):
    repository = postgres_store.job_repo
    await repository.enqueue(submission, default_quota=-1)
    [first_attempt] = await repository.claim_jobs(lanes=["cpu"], limit=1, owner="worker-a", lease_seconds=90)
    await postgres_store.pool.execute(
        "UPDATE jobs SET lease_expires_at = now() - interval '1 second' WHERE id = $1", first_attempt.id
    )

    result = await QueueSweeper(repository).run_once()

    assert result.lock_acquired is True
    assert result.requeued == 1
    recovered = await repository.get_job(first_attempt.id)
    assert recovered.status.value == "QUEUED"
    assert recovered.attempt == first_attempt.attempt
    assert recovered.retries_used == 1
    assert recovered.lease_owner is None
    fence = await postgres_store.file_fence_repo.get(partition=submission.partition, file_id=submission.file_id)
    assert fence.holder_id == first_attempt.id

    await postgres_store.pool.execute(
        "UPDATE jobs SET available_at = now() - interval '1 second' WHERE id = $1", first_attempt.id
    )
    [second_attempt] = await repository.claim_jobs(lanes=["cpu"], limit=1, owner="worker-b", lease_seconds=90)
    assert second_attempt.attempt == first_attempt.attempt + 1


async def test_sweeper_skips_an_expired_job_while_its_fence_is_locked(postgres_store, submission):
    repository = postgres_store.job_repo
    await repository.enqueue(submission, default_quota=-1)
    [claim] = await repository.claim_jobs(lanes=["cpu"], limit=1, owner="worker", lease_seconds=90)
    await postgres_store.pool.execute(
        "UPDATE jobs SET lease_expires_at = now() - interval '1 second' WHERE id = $1", claim.id
    )

    async with postgres_store.pool.acquire() as connection, connection.transaction():
        await connection.fetchrow(
            "SELECT holder_id FROM file_fences WHERE partition_name = $1 AND file_id = $2 FOR UPDATE",
            claim.partition,
            claim.file_id,
        )
        contended = await repository.sweep_queue_jobs()
        assert contended.requeued == contended.cancelled == contended.poisoned == 0
        assert (await repository.get_job(claim.id)).status.value == "SERIALIZING"

    recovered = await repository.sweep_queue_jobs()
    assert recovered.requeued == 1
    assert (await repository.get_job(claim.id)).status.value == "QUEUED"


async def test_sweeper_terminalizes_expired_job_when_its_partition_was_deleted(postgres_store, submission):
    repository = postgres_store.job_repo
    await repository.enqueue(submission, default_quota=-1)
    [claim] = await repository.claim_jobs(lanes=["cpu"], limit=1, owner="worker", lease_seconds=90)
    await postgres_store.pool.execute(
        "UPDATE jobs SET lease_expires_at = clock_timestamp() - interval '1 second' WHERE id = $1", claim.id
    )
    assert await postgres_store.partition_repo.delete_partition(submission.partition)

    result = await repository.sweep_queue_jobs()

    recovered = await repository.get_job(claim.id)
    assert result.cancelled == 1
    assert recovered.status.value == "CANCELLED"
    assert recovered.error_reason == "fence_lost"
    assert await _reservations(postgres_store, submission.user_id) == 0
    assert (
        await postgres_store.pool.fetchval("SELECT 1 FROM jobs WHERE id = $1 AND status = 'SERIALIZING'", claim.id)
        is None
    )


async def test_fence_lost_job_with_cleanup_journal_stays_terminal_and_drains(postgres_store, submission):
    repository = postgres_store.job_repo
    await repository.enqueue(submission, default_quota=-1)
    [claim] = await repository.claim_jobs(lanes=["cpu"], limit=1, owner="worker", lease_seconds=90)
    await postgres_store.pool.execute(
        """
        INSERT INTO queue_vector_cleanups (
            job_id, attempt, partition_name, file_id, collection_name, chunk_ids
        ) VALUES ($1, $2, $3, $4, 'default', jsonb_build_array($5::text))
        """,
        claim.id,
        claim.attempt,
        claim.partition,
        claim.file_id,
        "superseded-chunk",
    )
    await postgres_store.pool.execute(
        "DELETE FROM file_fences WHERE partition_name = $1 AND file_id = $2 AND holder_id = $3",
        claim.partition,
        claim.file_id,
        claim.id,
    )
    await postgres_store.pool.execute(
        "UPDATE jobs SET lease_expires_at = clock_timestamp() - interval '1 second' WHERE id = $1", claim.id
    )

    class VectorStore:
        def __init__(self) -> None:
            self.deleted = []

        async def collection_exists(self, collection):
            return collection == "default"

        async def delete(self, chunk_ids, collection):
            self.deleted.append((list(chunk_ids), collection))
            return len(chunk_ids)

    vectors = VectorStore()
    result = await QueueSweeper(
        repository,
        document_repo=postgres_store.document_repo,
        vector_store=vectors,
    ).run_once()

    terminal = await repository.get_job(claim.id)
    assert result.cancelled == 1
    assert terminal.status.value == "CANCELLED"
    assert terminal.error_reason == "fence_lost"
    assert vectors.deleted == [(["superseded-chunk"], "default")]
    assert (
        await postgres_store.document_repo.get_pending_queue_vector_cleanups(job_id=claim.id, attempt=claim.attempt)
        == []
    )
    assert (
        await postgres_store.pool.fetchval("SELECT 1 FROM jobs WHERE id = $1 AND status = 'QUEUED'", claim.id) is None
    )


async def test_sweeper_poison_and_cancel_release_file_resources(postgres_store, submission):
    repository = postgres_store.job_repo
    poison = submission.model_copy(update={"max_attempts": 1, "file_id": "poison-file"})
    await repository.enqueue(poison, default_quota=-1)
    [poison_claim] = await repository.claim_jobs(lanes=["cpu"], limit=1, owner="poison-worker", lease_seconds=90)
    await postgres_store.pool.execute(
        "INSERT INTO file_content_claims (partition_name, content_sha256, file_id, claim_token) VALUES ($1, $2, $3, $4)",
        poison.partition,
        "a" * 64,
        poison.file_id,
        f"task:{poison.id}",
    )
    await postgres_store.pool.execute(
        "UPDATE jobs SET lease_expires_at = now() - interval '1 second' WHERE id = $1", poison.id
    )

    poison_result = await repository.sweep_queue_jobs()
    failed = await repository.get_job(poison.id)
    assert poison_result.poisoned == 1
    assert failed.status.value == "FAILED"
    assert failed.error_reason == "poison"
    assert await postgres_store.file_fence_repo.get(partition=poison.partition, file_id=poison.file_id) is None
    assert (
        await postgres_store.pool.fetchval(
            "SELECT 1 FROM file_content_claims WHERE claim_token = $1", f"task:{poison.id}"
        )
        is None
    )
    assert await _reservations(postgres_store, poison.user_id) == 0

    cancelled = submission.model_copy(update={"id": "cancel-expired-queue-job", "file_id": "cancel-file"})
    await repository.enqueue(cancelled, default_quota=-1)
    [cancel_claim] = await repository.claim_jobs(lanes=["cpu"], limit=1, owner="cancel-worker", lease_seconds=90)
    await postgres_store.pool.execute(
        "UPDATE jobs SET cancel_requested = true, lease_expires_at = now() - interval '1 second' WHERE id = $1",
        cancel_claim.id,
    )
    cancel_result = await repository.sweep_queue_jobs()

    assert cancel_result.cancelled == 1
    assert (await repository.get_job(cancel_claim.id)).status.value == "CANCELLED"
    assert await postgres_store.file_fence_repo.get(partition=cancelled.partition, file_id=cancelled.file_id) is None
    assert await _reservations(postgres_store, cancelled.user_id) == 0


async def test_committed_recovery_exhaustion_is_terminal_and_retains_its_callback(
    postgres_store, submission, monkeypatch
):
    from cryptography.fernet import Fernet
    from services.workers import queue_sweeper as queue_sweeper_module

    monkeypatch.setenv("INDEXING_SECRETS_KEY", Fernet.generate_key().decode())
    job = submission.model_copy(update={"id": "committed-recovery-exhausted", "max_attempts": 2})
    repository = postgres_store.job_repo
    await repository.enqueue(
        job,
        default_quota=-1,
        callback_url="https://callback.example/indexed",
        callback_token="callback-secret",
        callback_metadata={"filename": "report.pdf"},
    )
    [first] = await repository.claim_jobs(lanes=["cpu"], limit=1, owner="worker-a", lease_seconds=90)
    assert await postgres_store.document_repo.add_file_to_partition(
        file_id=first.file_id,
        partition=first.partition,
        user_id=first.user_id,
        file_metadata={"filename": "report.pdf"},
        chunk_count=1,
        quota_reservation_id=first.id,
        fence_holder_id=first.id,
        queue_attempt=first.attempt,
        queue_owner="worker-a",
    )
    await postgres_store.pool.execute(
        "UPDATE jobs SET lease_expires_at = clock_timestamp() - interval '1 second' WHERE id = $1", first.id
    )
    assert (await repository.sweep_queue_jobs()).requeued == 1
    assert (await repository.get_job(first.id)).retries_used == 1

    await postgres_store.pool.execute("UPDATE jobs SET available_at = clock_timestamp() WHERE id = $1", first.id)
    [second] = await repository.claim_jobs(lanes=["cpu"], limit=1, owner="worker-b", lease_seconds=90)
    assert second.attempt == first.attempt + 1
    await postgres_store.pool.execute(
        "UPDATE jobs SET lease_expires_at = clock_timestamp() - interval '1 second' WHERE id = $1", second.id
    )
    exhausted = await repository.sweep_queue_jobs(retention_seconds=0)

    failed = await repository.get_job(job.id)
    assert exhausted.poisoned == 1
    assert failed is not None
    assert failed.status.value == "FAILED"
    assert failed.error_reason == "finalization_exhausted"
    assert failed.retries_used == 2
    assert (
        await postgres_store.pool.fetchval("SELECT queue_callback_state FROM jobs WHERE id = $1", job.id) == "PENDING"
    )
    retained = await repository.sweep_queue_jobs(retention_seconds=0)
    assert retained.purged == 0

    callbacks = []

    async def send_callback(*args, **kwargs):
        callbacks.append((args, kwargs))
        return True

    monkeypatch.setattr(queue_sweeper_module, "send_indexing_callback", send_callback)

    class VectorStore:
        def __init__(self) -> None:
            self.published = []

        async def collection_exists(self, collection: str) -> bool:
            return collection == "default"

        async def publish_staged_attempt(self, **kwargs) -> int:
            self.published.append(kwargs)
            return 1

        async def delete(self, _chunk_ids, _collection: str) -> int:
            return 0

    vector_store = VectorStore()
    sweeper = QueueSweeper(
        repository,
        document_repo=postgres_store.document_repo,
        vector_store=vector_store,
        retention_seconds=0,
    )
    await sweeper.run_once()
    assert vector_store.published == [
        {
            "partition": job.partition,
            "file_id": job.file_id,
            "task_id": job.id,
            "attempt": 1,
            "collection": "default",
        }
    ]
    assert (
        await postgres_store.pool.fetchval(
            "SELECT indexed_published FROM files WHERE partition_name = $1 AND file_id = $2",
            job.partition,
            job.file_id,
        )
        is True
    )
    assert callbacks[0][0][:4] == (
        "https://callback.example/indexed",
        job.partition,
        job.file_id,
        "error",
    )
    assert callbacks[0][1]["callback_token"] == "callback-secret"
    assert callbacks[0][1]["idempotency_key"] == f"queue-job-terminal:{job.id}"
    assert (
        await postgres_store.pool.fetchval("SELECT queue_callback_state FROM jobs WHERE id = $1", job.id) == "DELIVERED"
    )
    purged = await repository.sweep_queue_jobs(retention_seconds=0)
    assert purged.purged == 1
    assert await repository.get_job(job.id) is None


@pytest.mark.parametrize("cancel_requested", [False, True])
async def test_terminal_handoff_holds_fence_until_waiting_replacement_has_slot(
    postgres_store, submission, monkeypatch, cancel_requested
):
    await postgres_store.pool.execute("UPDATE users SET file_quota = 1 WHERE id = $1", submission.user_id)
    original = submission.model_copy(update={"max_attempts": 1})
    repo = postgres_store.job_repo
    await repo.enqueue(original, default_quota=-1)
    [running] = await repo.claim_jobs(lanes=["cpu"], limit=1, owner="worker", lease_seconds=90)
    replacement = submission.model_copy(update={"id": "recovery-replacement", "object_key": "uploads/replacement"})
    await repo.enqueue(replacement, default_quota=-1, replace=True)
    await postgres_store.pool.execute(
        "UPDATE jobs SET lease_expires_at = now() - interval '1 second', cancel_requested = $2 WHERE id = $1",
        running.id,
        cancel_requested,
    )
    entered, proceed = asyncio.Event(), asyncio.Event()
    release = repo._user_repo.release_file_slot

    async def pause_handoff(reservation_id, **kwargs):
        if reservation_id == original.id and kwargs.get("_connection") is not None:
            entered.set()
            await proceed.wait()
        return await release(reservation_id, **kwargs)

    monkeypatch.setattr(repo._user_repo, "release_file_slot", pause_handoff)
    sweeping = asyncio.create_task(repo.sweep_queue_jobs())
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        assert (
            await asyncio.wait_for(repo.claim_jobs(lanes=["cpu"], limit=1, owner="other", lease_seconds=90), timeout=5)
            == []
        )
    finally:
        proceed.set()
        await sweeping
    assert await postgres_store.pool.fetchval("SELECT id FROM file_quota_reservations") == replacement.id
    [claimed] = await repo.claim_jobs(lanes=["cpu"], limit=1, owner="other", lease_seconds=90)
    assert claimed.id == replacement.id


async def test_concurrent_sweepers_handoff_running_upload_slot_once(postgres_store, submission):
    await postgres_store.pool.execute("UPDATE users SET file_quota = 1 WHERE id = $1", submission.user_id)
    original = submission.model_copy(update={"max_attempts": 1})
    repo = postgres_store.job_repo
    await repo.enqueue(original, default_quota=-1)
    [running] = await repo.claim_jobs(lanes=["cpu"], limit=1, owner="worker", lease_seconds=90)
    replacement = submission.model_copy(
        update={"id": "concurrent-recovery-replacement", "object_key": "uploads/replacement"}
    )
    await repo.enqueue(replacement, default_quota=-1, replace=True)
    await postgres_store.pool.execute(
        "UPDATE jobs SET lease_expires_at = now() - interval '1 second' WHERE id = $1", running.id
    )

    async with postgres_store.pool.acquire() as connection, connection.transaction():
        await connection.execute("SELECT pg_advisory_xact_lock(hashtext('openrag.indexing.queue.sweeper'))")
        contenders = await asyncio.gather(repo.sweep_queue_jobs(), repo.sweep_queue_jobs())

    assert all(result.lock_acquired is False for result in contenders)
    result = await repo.sweep_queue_jobs()
    assert result.lock_acquired is True
    assert result.poisoned == 1
    assert (await repo.get_job(original.id)).status.value == "FAILED"
    assert await postgres_store.pool.fetchval("SELECT id FROM file_quota_reservations") == replacement.id
    assert await _reservations(postgres_store, submission.user_id) == 1
    assert await postgres_store.pool.fetchval("SELECT file_count FROM users WHERE id = $1", submission.user_id) == 1


@pytest.mark.parametrize("fence_state", ["missing", "transferred"])
async def test_sweeper_terminalizes_expired_attempt_that_lost_its_fence(postgres_store, submission, fence_state):
    repository = postgres_store.job_repo
    job = submission.model_copy(update={"max_attempts": 4})
    await repository.enqueue(job, default_quota=-1)
    [claim] = await repository.claim_jobs(lanes=["cpu"], limit=1, owner="worker", lease_seconds=90)
    await postgres_store.pool.execute(
        "UPDATE jobs SET lease_expires_at = now() - interval '1 second' WHERE id = $1", claim.id
    )
    if fence_state == "missing":
        await postgres_store.pool.execute(
            "DELETE FROM file_fences WHERE partition_name = $1 AND file_id = $2",
            claim.partition,
            claim.file_id,
        )
    else:
        await postgres_store.pool.execute(
            "UPDATE file_fences SET holder_id = 'successor' WHERE partition_name = $1 AND file_id = $2",
            claim.partition,
            claim.file_id,
        )

    result = await repository.sweep_queue_jobs()

    recovered = await repository.get_job(claim.id)
    assert result.lock_acquired is True
    assert result.cancelled == 1
    assert result.requeued == result.poisoned == 0
    assert recovered.status.value == "CANCELLED"
    assert recovered.retries_used == 0
    assert recovered.error_reason == "fence_lost"
    assert await postgres_store.pool.fetchval("SELECT file_count FROM users WHERE id = $1", submission.user_id) == 0
    if fence_state == "missing":
        assert await postgres_store.file_fence_repo.get(partition=claim.partition, file_id=claim.file_id) is None
    else:
        fence = await postgres_store.file_fence_repo.get(partition=claim.partition, file_id=claim.file_id)
        assert fence.holder_id == "successor"


async def test_sweeper_reconciles_terminal_reservation_before_retention(postgres_store, submission):
    await postgres_store.job_repo.enqueue(submission, default_quota=-1)
    await postgres_store.pool.execute(
        "UPDATE jobs SET status = 'FAILED', completed_at = now() - interval '2 days' WHERE id = $1", submission.id
    )
    await postgres_store.pool.execute(
        "INSERT INTO file_content_claims (partition_name, content_sha256, file_id, claim_token) VALUES ($1, $2, $3, $4)",
        submission.partition,
        "b" * 64,
        submission.file_id,
        f"task:{submission.id}",
    )

    result = await postgres_store.job_repo.sweep_queue_jobs(retention_seconds=0)

    assert result.released_slots == 1
    assert result.purged == 1
    assert await postgres_store.job_repo.get_job(submission.id) is None
    assert await postgres_store.file_fence_repo.get(partition=submission.partition, file_id=submission.file_id) is None


async def test_sweeper_terminal_batch_skips_jobs_without_resources(postgres_store, submission):
    repo = postgres_store.job_repo
    await repo.enqueue(submission, default_quota=-1)
    await postgres_store.pool.execute("UPDATE jobs SET status = 'FAILED' WHERE id = $1", submission.id)
    await postgres_store.pool.execute(
        """
        INSERT INTO jobs (id, partition, status, lane, completed_at)
        VALUES ('already-clean', $1, 'FAILED', 'cpu', clock_timestamp() - interval '1 day')
        """,
        submission.partition,
    )

    result = await repo.sweep_queue_jobs(batch_size=1)

    assert result.released_slots == 1
    assert await _reservations(postgres_store, submission.user_id) == 0


async def test_sweeper_skips_when_another_process_holds_the_advisory_lock(postgres_store, submission):
    await postgres_store.job_repo.enqueue(submission, default_quota=-1)
    async with postgres_store.pool.acquire() as connection, connection.transaction():
        await connection.execute("SELECT pg_advisory_xact_lock(hashtext('openrag.indexing.queue.sweeper'))")
        result = await postgres_store.job_repo.sweep_queue_jobs()

    assert result.lock_acquired is False


async def test_sweeper_advances_past_a_full_scan_of_locked_candidates(postgres_store, submission):
    repo = postgres_store.job_repo
    user_id = await _create_user(postgres_store)
    submission = submission.model_copy(update={"user_id": user_id})
    await postgres_store.partition_repo.create_partition("queue-recovery-unlocked")
    unlocked = submission.model_copy(update={"id": "unlocked", "partition": "queue-recovery-unlocked"})
    for index in range(4):
        job = submission.model_copy(update={"id": f"locked-{index}", "file_id": f"file-{index}"})
        await repo.enqueue(job, default_quota=-1)
    await repo.enqueue(unlocked, default_quota=-1)
    claims = await repo.claim_jobs(lanes=["cpu"], limit=5, owner="worker", lease_seconds=90)
    assert len(claims) == 5
    await postgres_store.pool.execute(
        """
        UPDATE jobs SET lease_expires_at = clock_timestamp() - CASE
            WHEN id = 'unlocked' THEN interval '1 minute' ELSE interval '2 minutes' END
        WHERE id = 'unlocked' OR id LIKE 'locked-%'
        """
    )

    async with postgres_store.pool.acquire() as connection, connection.transaction():
        await connection.execute("SELECT 1 FROM partitions WHERE partition = $1 FOR UPDATE", submission.partition)
        assert (await repo.sweep_queue_jobs(batch_size=1)).requeued == 0
        assert (await repo.sweep_queue_jobs(batch_size=1)).requeued == 1
        assert (await repo.get_job(unlocked.id)).status.value == "QUEUED"

    assert (await repo.sweep_queue_jobs(batch_size=1)).requeued == 1


async def test_terminal_sweep_continues_past_a_locked_fence(postgres_store, submission):
    repo = postgres_store.job_repo
    second = submission.model_copy(update={"id": "second-terminal", "file_id": "second"})
    for job in (submission, second):
        await repo.enqueue(job, default_quota=-1)
    await postgres_store.pool.execute(
        """
        UPDATE jobs
           SET status = 'FAILED',
               completed_at = now() - CASE WHEN id = $1 THEN interval '2 minutes' ELSE interval '1 minute' END
         WHERE id = ANY($2::text[])
        """,
        submission.id,
        [submission.id, second.id],
    )

    async with postgres_store.pool.acquire() as connection, connection.transaction():
        await connection.execute("SELECT 1 FROM file_fences WHERE holder_id = $1 FOR UPDATE", submission.id)
        assert (await repo.sweep_queue_jobs(batch_size=1)).released_slots == 1
        assert await postgres_store.file_fence_repo.get(partition=second.partition, file_id=second.file_id) is None

    assert (await repo.sweep_queue_jobs(batch_size=1)).released_slots == 1
    assert await _reservations(postgres_store, submission.user_id) == 0


async def test_cancellation_before_catalog_commit_prevents_publication(postgres_store, submission):
    from core.utils.exceptions import FileFenceLostError

    repo = postgres_store.job_repo
    await repo.enqueue(submission, default_quota=-1)
    [claim] = await repo.claim_jobs(lanes=["cpu"], limit=1, owner="worker", lease_seconds=90)
    await postgres_store.pool.execute("UPDATE jobs SET cancel_requested = true WHERE id = $1", claim.id)

    with pytest.raises(FileFenceLostError):
        await postgres_store.document_repo.add_file_to_partition(
            file_id=claim.file_id,
            partition=claim.partition,
            user_id=claim.user_id,
            file_metadata={},
            chunk_count=1,
            quota_reservation_id=claim.id,
            fence_holder_id=claim.id,
            queue_attempt=claim.attempt,
            queue_owner="worker",
        )
    assert await postgres_store.document_repo.get_queue_catalog_commit(claim.file_id, claim.partition) is None
    assert await repo.settle_job(job_id=claim.id, attempt=claim.attempt, owner="worker", status="CANCELLED")
