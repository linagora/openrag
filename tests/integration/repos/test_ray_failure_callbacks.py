"""The callbacks of Ray tasks failed for want of a worker (#1535).

Against Postgres. The dispatch keeps a Ray task's callback on its row
(``record_ray_callback``); a restart's ``fail_orphaned_jobs`` and a switch's
``fail_abandoned_ray_jobs`` mark it owed, and so does the settle of a failure the
task-state actor decided itself; ``claim_ray_failure_callbacks`` hands each to
one caller, once, and drops what is stale or superseded unsent. A task its
worker settles drops it in ``upsert_job``.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from core.models.catalog import DocumentStatus, IndexationJob
from core.utils.exceptions import ConfigError
from cryptography.fernet import Fernet

from .test_backend_switch import _five_minutes_ago, _ray_job
from .test_file_quota_reservations import _create_user
from .test_job_recovery import PARTITION, _enqueue

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="session")]

CALLBACK_URL = "https://client.example/callback?sig=abc"


@pytest.fixture
def callback_key(monkeypatch):
    monkeypatch.setenv("INDEXING_SECRETS_KEY", Fernet.generate_key().decode())


async def _payload(store, job_id: str):
    return await store.pool.fetchval("SELECT payload FROM jobs WHERE id = $1", job_id)


async def _kept_ray_job(store, job_id: str, *, token: str | None = "client-secret", **kwargs) -> None:
    await _ray_job(store, job_id, **kwargs)
    assert await store.job_repo.record_ray_callback(
        job_id, callback_url=CALLBACK_URL, callback_token=token, metadata={"doc_rev": "7"}
    )


async def _orphan_all(store) -> int:
    return await store.job_repo.fail_orphaned_jobs(active_ids=[], error="restart", before=_five_minutes_ago())


async def _claim_callbacks(store, **kwargs) -> list:
    return (await store.job_repo.claim_ray_failure_callbacks(**kwargs)).callbacks


async def _settle_failed(store, job_id: str, *, owed: bool) -> None:
    """The completion tracker's settle; ``owed`` for a failure the task-state actor decided."""
    # Stamped as the tracker stamps a settle (completed_at=now): the claim ages a callback from it.
    await store.job_repo.upsert_job(
        IndexationJob(id=job_id, partition=PARTITION, status=DocumentStatus.FAILED, completed_at=datetime.now(UTC)),
        owes_failure_callback=owed,
    )


async def _age_failure(store, job_id: str, age: timedelta) -> None:
    await store.pool.execute("UPDATE jobs SET completed_at = now() - $2::interval WHERE id = $1", job_id, age)


async def test_a_restarts_orphan_owes_its_callback_once_with_its_token(postgres_store, callback_key):
    await postgres_store.partition_repo.create_partition(PARTITION)
    await _kept_ray_job(postgres_store, "ray-1")
    stored = await _payload(postgres_store, "ray-1")
    # Only encrypted at rest.
    assert "client-secret" not in str(stored) and stored["callback_token_encrypted"]

    assert await _orphan_all(postgres_store) == 1
    row = await postgres_store.pool.fetchrow("SELECT status, error_code FROM jobs WHERE id = 'ray-1'")
    assert (row["status"], row["error_code"]) == ("FAILED", "unexpected")

    (callback,) = await _claim_callbacks(postgres_store)
    assert (callback.job_id, callback.callback_url, callback.partition, callback.file_id, callback.status) == (
        "ray-1",
        CALLBACK_URL,
        PARTITION,
        "file-ray-1",
        "error",
    )
    assert callback.callback_token == "client-secret"
    assert callback.metadata == {"doc_rev": "7"}
    assert (callback.failure.error_code, callback.failure.retryable) == ("unexpected", False)

    # The claim took the URL and the token with it: nothing is owed any more.
    assert await _payload(postgres_store, "ray-1") == {"callback_done": True}
    assert await _claim_callbacks(postgres_store) == []


async def test_a_url_kept_without_a_token_is_sent_without_one(postgres_store, callback_key):
    await postgres_store.partition_repo.create_partition(PARTITION)
    await _kept_ray_job(postgres_store, "ray-1", token=None)
    await _orphan_all(postgres_store)

    (callback,) = await _claim_callbacks(postgres_store)

    assert (callback.callback_url, callback.callback_token) == (CALLBACK_URL, None)


async def test_a_token_whose_key_is_gone_is_sent_without_it(postgres_store, callback_key, monkeypatch):
    await postgres_store.partition_repo.create_partition(PARTITION)
    await _kept_ray_job(postgres_store, "ray-1")
    await _orphan_all(postgres_store)
    monkeypatch.delenv("INDEXING_SECRETS_KEY")

    (callback,) = await _claim_callbacks(postgres_store)

    assert (callback.callback_url, callback.callback_token) == (CALLBACK_URL, None)
    assert await _payload(postgres_store, "ray-1") == {"callback_done": True}


@pytest.mark.parametrize("status", [DocumentStatus.COMPLETED, DocumentStatus.FAILED, DocumentStatus.CANCELLED])
async def test_the_write_that_settles_a_task_drops_its_kept_callback(postgres_store, callback_key, status):
    """Its worker sent its own: a row it settled, FAILED included, never owes one."""
    await postgres_store.partition_repo.create_partition(PARTITION)
    await _kept_ray_job(postgres_store, "ray-1")

    await postgres_store.job_repo.upsert_job(IndexationJob(id="ray-1", partition=PARTITION, status=status))

    assert await _payload(postgres_store, "ray-1") == {}
    assert await _orphan_all(postgres_store) == 0
    assert await _claim_callbacks(postgres_store) == []


async def test_a_non_terminal_write_keeps_the_callback(postgres_store, callback_key):
    await postgres_store.partition_repo.create_partition(PARTITION)
    await _kept_ray_job(postgres_store, "ray-1", status=DocumentStatus.QUEUED)

    await postgres_store.job_repo.upsert_job(
        IndexationJob(id="ray-1", partition=PARTITION, status=DocumentStatus.SERIALIZING)
    )

    assert set(await _payload(postgres_store, "ray-1")) == {
        "callback_url",
        "callback_token_encrypted",
        "callback_metadata",
    }


@pytest.mark.parametrize("status", [DocumentStatus.COMPLETED, DocumentStatus.CANCELLED])
async def test_a_late_success_or_cancel_on_an_orphan_drops_the_error_it_owed(postgres_store, callback_key, status):
    """The worker was alive after all: an error callback not yet sent would contradict what it reported."""
    await postgres_store.partition_repo.create_partition(PARTITION)
    await _kept_ray_job(postgres_store, "ray-1")
    await _orphan_all(postgres_store)

    await postgres_store.job_repo.upsert_job(IndexationJob(id="ray-1", partition=PARTITION, status=status))

    # A settled row never moves: it stays FAILED, but owes nothing.
    assert (await postgres_store.job_repo.get_job("ray-1")).status is DocumentStatus.FAILED
    assert await _payload(postgres_store, "ray-1") == {}
    assert await _claim_callbacks(postgres_store) == []


async def test_a_late_failure_report_on_an_orphan_keeps_the_error_it_owed(postgres_store, callback_key):
    """A FAILED write doesn't show a callback went out: a worker that sent one dropped it first."""
    await postgres_store.partition_repo.create_partition(PARTITION)
    await _kept_ray_job(postgres_store, "ray-1")
    await _orphan_all(postgres_store)

    await postgres_store.job_repo.upsert_job(
        IndexationJob(id="ray-1", partition=PARTITION, status=DocumentStatus.FAILED)
    )

    assert [callback.job_id for callback in await _claim_callbacks(postgres_store)] == ["ray-1"]


@pytest.mark.parametrize("orphaned", [False, True])
async def test_a_worker_about_to_send_its_callback_drops_the_kept_one(postgres_store, callback_key, orphaned):
    """Else a restart before the settle's write would send a second; on an orphan, the error not yet sent."""
    await postgres_store.partition_repo.create_partition(PARTITION)
    await _kept_ray_job(postgres_store, "ray-1")
    if orphaned:
        await _orphan_all(postgres_store)

    assert await postgres_store.job_repo.drop_ray_callback("ray-1")

    assert await _payload(postgres_store, "ray-1") == {}
    # A row still unsettled is failed by a later sweep all the same, but owes nothing.
    assert await _orphan_all(postgres_store) == (0 if orphaned else 1)
    assert await _claim_callbacks(postgres_store) == []
    assert not await postgres_store.job_repo.drop_ray_callback("ray-1")  # nothing left


async def test_a_task_still_queued_at_the_restart_is_interrupted_and_retryable(postgres_store, callback_key):
    """Still queued: as far as OpenRAG knows no worker had started it, so the same request can be sent again."""
    await postgres_store.partition_repo.create_partition(PARTITION)
    await _kept_ray_job(postgres_store, "ray-queued", status=DocumentStatus.QUEUED)
    await _kept_ray_job(postgres_store, "ray-running", status=DocumentStatus.SERIALIZING)

    assert await _orphan_all(postgres_store) == 2

    callbacks = {callback.job_id: callback for callback in await _claim_callbacks(postgres_store)}
    queued, running = callbacks["ray-queued"].failure, callbacks["ray-running"].failure
    assert (queued.error_code, queued.retryable) == ("interrupted", True)
    # A worker had started it: the file may be what killed it.
    assert (running.error_code, running.retryable) == ("unexpected", False)


async def test_a_token_with_no_key_is_refused_and_nothing_is_kept(postgres_store, monkeypatch):
    await postgres_store.partition_repo.create_partition(PARTITION)
    await _ray_job(postgres_store, "ray-1")
    monkeypatch.delenv("INDEXING_SECRETS_KEY", raising=False)

    with pytest.raises(ConfigError):
        await postgres_store.job_repo.record_ray_callback(
            "ray-1", callback_url=CALLBACK_URL, callback_token="x", metadata={}
        )

    assert await _payload(postgres_store, "ray-1") is None


async def test_a_new_row_has_no_payload(postgres_store):
    await postgres_store.partition_repo.create_partition(PARTITION)
    await postgres_store.job_repo.upsert_job(
        IndexationJob(id="ray-1", partition=PARTITION, status=DocumentStatus.FAILED)
    )

    assert await _payload(postgres_store, "ray-1") is None


async def test_an_orphan_without_a_callback_owes_none(postgres_store):
    await postgres_store.partition_repo.create_partition(PARTITION)
    await _ray_job(postgres_store, "ray-1")

    assert await _orphan_all(postgres_store) == 1

    assert await _payload(postgres_store, "ray-1") is None
    assert await _claim_callbacks(postgres_store) == []


async def test_nothing_is_kept_on_a_settled_task_a_queue_job_or_a_missing_row(postgres_store, callback_key):
    await postgres_store.partition_repo.create_partition(PARTITION)
    await _ray_job(postgres_store, "ray-done", status=DocumentStatus.COMPLETED)
    user_id = await _create_user(postgres_store, file_quota=50)
    submission = IndexationJob(
        id="job-1", partition=PARTITION, file_id="file-1", user_id=user_id, lane="cpu", object_key="uploads/file-1"
    )
    queued = await _enqueue(postgres_store, submission)
    before = await _payload(postgres_store, queued.id)

    for job_id in ("ray-done", queued.id, "missing"):
        assert not await postgres_store.job_repo.record_ray_callback(
            job_id, callback_url=CALLBACK_URL, callback_token="client-secret", metadata={}
        )

    assert await _payload(postgres_store, "ray-done") is None
    assert await _payload(postgres_store, queued.id) == before


async def test_a_task_a_switch_to_the_queue_failed_owes_its_callback(postgres_store, callback_key):
    await postgres_store.partition_repo.create_partition(PARTITION)
    await _kept_ray_job(postgres_store, "ray-1")

    assert await postgres_store.job_repo.fail_abandoned_ray_jobs(error="switched", before=_five_minutes_ago()) == 1

    (callback,) = await _claim_callbacks(postgres_store)
    assert (callback.job_id, callback.callback_token) == ("ray-1", "client-secret")
    assert (callback.failure.error_code, callback.failure.retryable) == ("dependency_unavailable", True)


async def test_concurrent_claims_hand_each_callback_to_one_caller(postgres_store, callback_key):
    """Every API process's sweeper may claim at once (SKIP LOCKED)."""
    await postgres_store.partition_repo.create_partition(PARTITION)
    for index in range(6):
        await _kept_ray_job(postgres_store, f"ray-{index}")
    assert await _orphan_all(postgres_store) == 6

    batches = await asyncio.gather(
        *(_claim_callbacks(postgres_store, limit=2) for _ in range(4)),
    )
    claimed = [callback.job_id for batch in batches for callback in batch]
    claimed += [callback.job_id for callback in await _claim_callbacks(postgres_store)]

    assert sorted(claimed) == [f"ray-{index}" for index in range(6)]


async def test_claims_go_oldest_failure_first(postgres_store, callback_key):
    await postgres_store.partition_repo.create_partition(PARTITION)
    for job_id in ("ray-b", "ray-a"):
        await _kept_ray_job(postgres_store, job_id)
    await _orphan_all(postgres_store)
    old = datetime.now(UTC) - timedelta(minutes=10)  # within the hour a callback may still go out
    await postgres_store.pool.execute("UPDATE jobs SET completed_at = $1 WHERE id = 'ray-b'", old)

    (first,) = await _claim_callbacks(postgres_store, limit=1)

    assert first.job_id == "ray-b"


@pytest.mark.parametrize(
    ("status", "error_code", "retryable"),
    [(DocumentStatus.QUEUED, "interrupted", True), (DocumentStatus.SERIALIZING, "unexpected", False)],
)
async def test_a_failure_the_task_state_actor_decided_owes_the_kept_callback(
    postgres_store, callback_key, status, error_code, retryable
):
    """A stale submission or a worker lost before starting: no worker was left to send a callback."""
    await postgres_store.partition_repo.create_partition(PARTITION)
    await _kept_ray_job(postgres_store, "ray-1", status=status)

    await _settle_failed(postgres_store, "ray-1", owed=True)

    row = await postgres_store.pool.fetchrow("SELECT status, error_code FROM jobs WHERE id = 'ray-1'")
    assert (row["status"], row["error_code"]) == ("FAILED", error_code)
    (callback,) = await _claim_callbacks(postgres_store)
    assert (callback.job_id, callback.callback_token) == ("ray-1", "client-secret")
    assert (callback.failure.error_code, callback.failure.retryable) == (error_code, retryable)


async def test_a_failure_owed_on_an_already_settled_task_changes_nothing(postgres_store, callback_key):
    await postgres_store.partition_repo.create_partition(PARTITION)
    await _kept_ray_job(postgres_store, "ray-1")
    await postgres_store.job_repo.upsert_job(
        IndexationJob(id="ray-1", partition=PARTITION, status=DocumentStatus.COMPLETED)
    )

    await _settle_failed(postgres_store, "ray-1", owed=True)

    row = await postgres_store.pool.fetchrow("SELECT status, error_code, payload FROM jobs WHERE id = 'ray-1'")
    assert (row["status"], row["error_code"], row["payload"]) == ("COMPLETED", None, {})
    assert await _claim_callbacks(postgres_store) == []


async def test_a_file_uploaded_again_since_is_not_sent_the_older_tasks_error(postgres_store, callback_key):
    """The newer task tells the client how the file ended; an error now would read as that one's."""
    await postgres_store.partition_repo.create_partition(PARTITION)
    await _kept_ray_job(postgres_store, "ray-old")
    await postgres_store.pool.execute("UPDATE jobs SET created_at = now() - interval '1 minute' WHERE id = 'ray-old'")
    await _orphan_all(postgres_store)
    await postgres_store.job_repo.upsert_job(
        IndexationJob(id="ray-new", partition=PARTITION, file_id="file-ray-old", status=DocumentStatus.QUEUED)
    )

    claim = await postgres_store.job_repo.claim_ray_failure_callbacks()

    assert (claim.claimed, claim.callbacks) == (1, [])
    # Dropped all the same: the URL and the token go with the claim.
    assert await _payload(postgres_store, "ray-old") == {"callback_done": True}


async def test_an_older_task_of_the_same_file_does_not_stop_the_callback(postgres_store, callback_key):
    await postgres_store.partition_repo.create_partition(PARTITION)
    await postgres_store.job_repo.upsert_job(
        IndexationJob(id="ray-before", partition=PARTITION, file_id="file-ray-1", status=DocumentStatus.COMPLETED)
    )
    await postgres_store.pool.execute(
        "UPDATE jobs SET created_at = now() - interval '1 minute' WHERE id = 'ray-before'"
    )
    await _kept_ray_job(postgres_store, "ray-1")
    await _orphan_all(postgres_store)

    assert [callback.job_id for callback in await _claim_callbacks(postgres_store)] == ["ray-1"]


@pytest.mark.parametrize(("age", "sent"), [(timedelta(minutes=50), True), (timedelta(hours=2), False)])
async def test_a_callback_owed_for_over_an_hour_is_dropped_not_sent(postgres_store, callback_key, age, sent):
    """Sent that late, an error would only mislead a client that has most likely moved on."""
    await postgres_store.partition_repo.create_partition(PARTITION)
    await _kept_ray_job(postgres_store, "ray-1")
    await _orphan_all(postgres_store)
    await _age_failure(postgres_store, "ray-1", age)

    claim = await postgres_store.job_repo.claim_ray_failure_callbacks()

    assert claim.claimed == 1
    assert [callback.job_id for callback in claim.callbacks] == (["ray-1"] if sent else [])
    assert await _payload(postgres_store, "ray-1") == {"callback_done": True}


@pytest.mark.parametrize(("age", "stripped"), [(timedelta(minutes=10), False), (timedelta(hours=2), True)])
async def test_a_url_and_token_a_settle_left_behind_go_once_stale(postgres_store, callback_key, age, stripped):
    """An earlier release's settle, after a rollback, keeps them: never sent, dropped past the hour."""
    await postgres_store.partition_repo.create_partition(PARTITION)
    await _kept_ray_job(postgres_store, "ray-1")
    kept = await _payload(postgres_store, "ray-1")
    # What an earlier release's settle leaves: the status moves, the payload stays.
    await postgres_store.pool.execute(
        "UPDATE jobs SET status = 'COMPLETED', completed_at = now() - $2::interval WHERE id = $1", "ray-1", age
    )

    claim = await postgres_store.job_repo.claim_ray_failure_callbacks()

    assert (claim.claimed, claim.callbacks) == ((1 if stripped else 0), [])
    assert await _payload(postgres_store, "ray-1") == ({"callback_done": True} if stripped else kept)


async def test_an_unsettled_task_keeps_its_callback_however_old(postgres_store, callback_key):
    """Only a settled row's is stale: a long task still needs its own."""
    await postgres_store.partition_repo.create_partition(PARTITION)
    await _kept_ray_job(postgres_store, "ray-1", status=DocumentStatus.SERIALIZING, age=timedelta(days=1))
    kept = await _payload(postgres_store, "ray-1")

    assert (await postgres_store.job_repo.claim_ray_failure_callbacks()).claimed == 0
    assert await _payload(postgres_store, "ray-1") == kept


async def test_the_claims_index_is_built_with_the_claims_predicate(postgres_store):
    definition = await postgres_store.pool.fetchval(
        "SELECT indexdef FROM pg_indexes WHERE tablename = 'jobs' AND indexname = 'ix_jobs_ray_callback'"
    )

    assert "(completed_at, id)" in definition
    assert "WHERE ((lane IS NULL) AND (payload ? 'callback_url'::text))" in definition


_CALLBACK_KEYS = {"callback_url", "callback_token_encrypted", "callback_metadata", "callback_due"}


async def test_a_deleted_files_task_settled_as_owing_its_callback_after_the_delete_sends_nothing(
    postgres_store, callback_key
):
    """The delete drops the kept callback, so the settle it then causes has none to owe.

    As when the delete's own cancel failed a stale ref-less task without
    recording why: the tracker settles it with ``owes_failure_callback``, its row
    still ``QUEUED``. Another file of the partition keeps its own.
    """
    await postgres_store.partition_repo.create_partition(PARTITION)
    await _kept_ray_job(postgres_store, "ray-1", status=DocumentStatus.QUEUED)
    await _kept_ray_job(postgres_store, "ray-2", status=DocumentStatus.QUEUED)
    before = await _payload(postgres_store, "ray-2")

    assert await postgres_store.job_repo.drop_ray_callbacks_for(PARTITION, "file-ray-1") == 1
    assert not _CALLBACK_KEYS & set(await _payload(postgres_store, "ray-1"))
    assert await _payload(postgres_store, "ray-2") == before

    await _settle_failed(postgres_store, "ray-1", owed=True)
    await _settle_failed(postgres_store, "ray-2", owed=True)

    row = await postgres_store.pool.fetchrow("SELECT status, payload FROM jobs WHERE id = 'ray-1'")
    assert row["status"] == "FAILED" and not _CALLBACK_KEYS & set(row["payload"])
    assert [callback.job_id for callback in await _claim_callbacks(postgres_store)] == ["ray-2"]
    # Nothing left to drop, nothing to claim.
    assert await postgres_store.job_repo.drop_ray_callbacks_for(PARTITION, "file-ray-1") == 0
    assert await _claim_callbacks(postgres_store) == []


async def test_a_deleted_partition_drops_its_ray_callbacks_owed_or_not_and_no_one_elses(postgres_store, callback_key):
    await postgres_store.partition_repo.create_partition(PARTITION)
    await _kept_ray_job(postgres_store, "ray-1")
    await _kept_ray_job(postgres_store, "ray-owed")
    await _orphan_all(postgres_store)  # both owed now
    await _kept_ray_job(postgres_store, "ray-running")
    user_id = await _create_user(postgres_store, file_quota=50)
    queued = await _enqueue(
        postgres_store,
        IndexationJob(id="job-1", partition=PARTITION, user_id=user_id, lane="cpu", object_key="uploads/file-1"),
        callback=True,
    )
    queued_before = await _payload(postgres_store, queued.id)
    await postgres_store.job_repo.upsert_job(
        IndexationJob(id="ray-other", partition="other", file_id="file-ray-1", status=DocumentStatus.SERIALIZING)
    )
    assert await postgres_store.job_repo.record_ray_callback(
        "ray-other", callback_url=CALLBACK_URL, callback_token=None, metadata={}
    )

    assert await postgres_store.job_repo.drop_ray_callbacks_for(PARTITION) == 3

    for job_id in ("ray-1", "ray-owed", "ray-running"):
        assert not _CALLBACK_KEYS & set(await _payload(postgres_store, job_id))
    # A queue job's callback is its own (its cancel sends nothing), and another partition's file is another file.
    assert await _payload(postgres_store, queued.id) == queued_before
    assert (await _payload(postgres_store, "ray-other"))["callback_url"] == CALLBACK_URL
    assert await _claim_callbacks(postgres_store) == []


async def test_a_partition_delete_drops_its_callbacks_on_the_connection_its_lock_holds(postgres_store, callback_key):
    """With every other pool connection taken, the drop still runs: it waits for none."""
    await postgres_store.partition_repo.create_partition(PARTITION)
    await _kept_ray_job(postgres_store, "ray-1")
    pool = postgres_store.pool

    async with postgres_store.partition_repo.partition_operation_lock(PARTITION) as operation:
        held = [await pool.acquire() for _ in range(pool.get_max_size() - 1)]
        try:
            assert await asyncio.wait_for(operation.drop_ray_callbacks(PARTITION), timeout=5) == 1
        finally:
            for conn in held:
                await pool.release(conn)

    assert not _CALLBACK_KEYS & set(await _payload(postgres_store, "ray-1"))
