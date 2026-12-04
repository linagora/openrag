"""PostgreSQL coverage for retry, recovery, and attempt fencing."""

import asyncio

import pytest
import pytest_asyncio
from core.models.catalog import IndexationJob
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


async def test_settlement_can_share_partition_lock_across_files(postgres_store, submission):
    repository = postgres_store.job_repo
    sibling = submission.model_copy(update={"id": "settlement-sibling", "file_id": "sibling"})
    for job in (submission, sibling):
        await repository.enqueue(job, default_quota=-1)
    jobs = await repository.claim_jobs(lanes=["cpu"], limit=2, owner="worker", lease_seconds=90)
    assert len(jobs) == 2

    async with postgres_store.pool.acquire() as connection, connection.transaction():
        await connection.execute("SELECT 1 FROM partitions WHERE partition = $1 FOR SHARE", submission.partition)
        outcomes = await asyncio.wait_for(
            asyncio.gather(
                *(
                    repository.settle_job(job_id=job.id, attempt=job.attempt, owner="worker", status="FAILED")
                    for job in jobs
                )
            ),
            timeout=5,
        )

    assert outcomes == [True, True]
    assert await _reservations(postgres_store, submission.user_id) == 0


async def test_solo_crash_then_dependency_retry_uses_fresh_budget(postgres_store, submission):
    repository = postgres_store.job_repo
    await repository.enqueue(submission, default_quota=-1)
    [job] = await repository.claim_jobs(lanes=["cpu"], limit=1, owner="worker", lease_seconds=90)
    await postgres_store.pool.execute(
        "UPDATE jobs SET run_alone = true, lease_expires_at = now() - interval '1 second' WHERE id = $1",
        job.id,
    )

    assert (await repository.sweep_queue_jobs()).requeued == 1
    recovered = await repository.get_job(job.id)
    assert recovered.failures == 1
    assert recovered.first_failed_at is None
    assert recovered.run_alone
    delay = (recovered.available_at - recovered.updated_at).total_seconds()
    assert 24 <= delay <= 37

    await postgres_store.pool.execute("UPDATE jobs SET available_at = now() WHERE id = $1", job.id)
    [job] = await repository.claim_jobs(lanes=["cpu"], limit=1, owner="worker", lease_seconds=90)
    assert (
        await repository.retry_job(
            job_id=job.id,
            attempt=job.attempt,
            owner="worker",
            error="dependency unavailable",
            error_code="dependency_unavailable",
            kind="dependency",
        )
        == "requeued"
    )
    retried = await repository.get_job(job.id)
    assert retried.first_failed_at is not None
    assert retried.failures == 1
    assert retried.run_alone

    await postgres_store.pool.execute("UPDATE jobs SET available_at = now() WHERE id = $1", job.id)
    [job] = await repository.claim_jobs(lanes=["cpu"], limit=1, owner="worker", lease_seconds=90)
    assert await repository.settle_job(job_id=job.id, attempt=job.attempt, owner="worker", status="FAILED")
    assert not (await repository.get_job(job.id)).run_alone


async def test_whole_file_timeout_retries_once_in_solo_mode(postgres_store, submission):
    repository = postgres_store.job_repo
    await repository.enqueue(submission, default_quota=-1)
    [shared] = await repository.claim_jobs(lanes=["cpu"], limit=1, owner="worker", lease_seconds=90)
    await postgres_store.pool.execute("UPDATE jobs SET run_alone = false WHERE id = $1", shared.id)

    async def report_timeout(job):
        return await repository.retry_job(
            job_id=job.id,
            attempt=job.attempt,
            owner="worker",
            error="whole-file parse deadline",
            error_code="parse_timeout",
            kind="contended",
        )

    assert await report_timeout(shared) == "requeued"
    [solo] = await repository.claim_jobs(lanes=["cpu"], limit=1, owner="worker", lease_seconds=90)
    assert solo.run_alone
    assert solo.failures == 0
    assert await report_timeout(solo) == "failed"
    failed = await repository.get_job(solo.id)
    assert failed.error_code == "parse_timeout"
    assert failed.failures == 1
    assert not failed.run_alone


async def test_worker_retry_keeps_dependency_uncharged_and_marks_shared_run_solo(postgres_store, submission):
    await postgres_store.job_repo.enqueue(submission, default_quota=-1)
    [job] = await postgres_store.job_repo.claim_jobs(lanes=["cpu"], limit=1, owner="worker", lease_seconds=90)

    outcome = await postgres_store.job_repo.retry_job(
        job_id=job.id,
        attempt=job.attempt,
        owner="worker",
        error="dependency unavailable",
        error_code="dependency_unavailable",
        kind="dependency",
        dependency_budget_seconds=24 * 60 * 60,
    )
    assert outcome == "requeued"
    queued = await postgres_store.job_repo.get_job(job.id)
    assert queued is not None
    assert queued.status.value == "QUEUED"
    assert queued.failures == 0
    assert queued.first_failed_at is not None
    assert queued.error_code == "dependency_unavailable"

    await postgres_store.pool.execute("UPDATE jobs SET available_at = clock_timestamp() WHERE id = $1", job.id)
    [retried] = await postgres_store.job_repo.claim_jobs(lanes=["cpu"], limit=1, owner="worker", lease_seconds=90)
    assert retried.attempt == job.attempt + 1


async def test_claim_drains_solo_jobs_and_blocks_workers_with_active_work(postgres_store, submission):
    anchor_user = await _create_user(postgres_store, file_quota=1)
    anchor = submission.model_copy(
        update={"id": "solo-drain-anchor", "file_id": "solo-drain-anchor-file", "user_id": anchor_user}
    )
    first = submission.model_copy(update={"id": "solo-drain-first", "file_id": "solo-drain-first-file"})
    second = submission.model_copy(update={"id": "solo-drain-second", "file_id": "solo-drain-second-file"})
    for job in (anchor, first, second):
        await postgres_store.job_repo.enqueue(job, default_quota=-1)

    [active] = await postgres_store.job_repo.claim_jobs(lanes=["cpu"], limit=1, owner="worker-a", lease_seconds=90)
    assert active.id == anchor.id
    [shared] = await postgres_store.job_repo.claim_jobs(lanes=["cpu"], limit=1, owner="worker-a", lease_seconds=90)
    assert shared.id == first.id
    assert shared.run_alone is False

    await postgres_store.pool.execute("UPDATE jobs SET status = 'QUEUED', run_alone = true WHERE id = $1", second.id)
    assert await postgres_store.job_repo.claim_jobs(lanes=["cpu"], limit=2, owner="worker-a", lease_seconds=90) == []

    claimed = await postgres_store.job_repo.claim_jobs(lanes=["cpu"], limit=2, owner="worker-b", lease_seconds=90)
    assert [job.id for job in claimed] == [second.id]
    assert claimed[0].run_alone is True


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


@pytest.mark.parametrize("delivered", [True, False])
async def test_committed_recovery_exhaustion_is_terminal_and_retains_its_callback(
    postgres_store, submission, monkeypatch, delivered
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
        return delivered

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
    state = await postgres_store.pool.fetchrow(
        "SELECT queue_callback_state, payload ? 'callback_token_encrypted' AS has_token FROM jobs WHERE id = $1",
        job.id,
    )
    assert state["queue_callback_state"] == ("DELIVERED" if delivered else "ABANDONED")
    assert not state["has_token"]
    assert await repository.claim_terminal_queue_callbacks(owner="other-sender", limit=1) == []
    purged = await repository.sweep_queue_jobs(retention_seconds=0)
    assert purged.purged == 1
    assert await repository.get_job(job.id) is None


async def test_abandoned_callback_claim_expires_without_a_second_send(postgres_store, submission, monkeypatch):
    from cryptography.fernet import Fernet

    monkeypatch.setenv("INDEXING_SECRETS_KEY", Fernet.generate_key().decode())
    repository = postgres_store.job_repo
    await repository.enqueue(
        submission,
        default_quota=-1,
        callback_url="https://callback.example/indexed",
        callback_token="callback-secret",
    )
    [job] = await repository.claim_jobs(lanes=["cpu"], limit=1, owner="worker", lease_seconds=90)
    assert await repository.settle_job(job_id=job.id, attempt=job.attempt, owner="worker", status="FAILED")
    [delivery] = await repository.claim_terminal_queue_callbacks(owner="first-sender", limit=1)
    assert delivery.callback_token == "callback-secret"
    await postgres_store.pool.execute(
        "UPDATE jobs SET queue_callback_lease_expires_at = now() - interval '1 second' WHERE id = $1", job.id
    )
    assert await repository.claim_terminal_queue_callbacks(owner="other-sender", limit=1) == []

    await postgres_store.pool.execute(
        "UPDATE jobs SET completed_at = now() - interval '1 hour 1 second' WHERE id = $1", job.id
    )
    await repository.sweep_queue_jobs()
    state = await postgres_store.pool.fetchrow(
        "SELECT queue_callback_state, payload ? 'callback_token_encrypted' AS has_token FROM jobs WHERE id = $1",
        job.id,
    )
    assert state["queue_callback_state"] == "ABANDONED"
    assert not state["has_token"]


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
