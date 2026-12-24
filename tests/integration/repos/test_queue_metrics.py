"""The queue's metrics against a real ``jobs`` table: the gauges' queries and the event counters."""

from __future__ import annotations

import asyncpg
import pytest
from core.models.catalog import DocumentStatus
from core.observability import queue_metrics
from core.ports.job_repo import QueueLaneHealth
from core.utils.exceptions import ConflictError, VDBUnavailableError
from services.persistence.job_repo import _TERMINAL_STATUSES

from .test_job_recovery import (
    _RETRYABLE,
    _claim,
    _commit,
    _enqueue,
    _expire,
    _fail,
    _sweep,
    submission,  # noqa: F401 - a fixture
)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="session")]


@pytest.fixture
def counted():
    """What each counter gained since the test began, zeros left out."""
    counters = {
        "claimed": queue_metrics.JOBS_CLAIMED_TOTAL,
        "reclaimed": queue_metrics.JOBS_RECLAIMED_TOTAL,
        "poison": queue_metrics.JOBS_POISON_TOTAL,
        "superseded": queue_metrics.JOBS_SUPERSEDED_TOTAL,
    }

    def read() -> dict[tuple[str, str | None], float]:
        return {
            (name, sample.labels.get("lane")): sample.value
            for name, counter in counters.items()
            for metric in counter.collect()
            for sample in metric.samples
            if sample.name.endswith("_total")
        }

    before = read()
    return lambda: {key: value - before[key] for key, value in read().items() if value != before[key]}


async def _age(store, job_id: str, seconds: int) -> None:
    await store.pool.execute(
        "UPDATE jobs SET available_at = clock_timestamp() - make_interval(secs => $2) WHERE id = $1",
        job_id,
        float(seconds),
    )


# --- The age, walked in order (#1703) -------------------------------------------


async def test_the_age_is_the_oldest_across_priorities_and_lanes(postgres_store, submission):  # noqa: F811
    """The walk goes one priority at a time: the oldest job may have any of them."""
    for index, (priority, lane, age) in enumerate(
        [(5, "cpu", 10), (0, "cpu", 300), (-3, "cpu", 200), (0, "remote", 50), (2, "remote", 70)]
    ):
        job = await _enqueue(postgres_store, submission, index, priority=priority, lane=lane)
        await _age(postgres_store, job.id, age)

    stats = await postgres_store.job_repo.queue_lane_stats()

    assert {lane: s.queued for lane, s in stats.items()} == {"cpu": 3, "remote": 2}
    assert 299 <= stats["cpu"].oldest_waiting_seconds < 330
    assert 69 <= stats["remote"].oldest_waiting_seconds < 100


async def test_the_age_does_not_read_the_queue_behind_the_oldest_claimable_job(
    postgres_store,
    submission,  # noqa: F811
    monkeypatch,
):
    """#1703: the fence and payload conditions, on every queued job, took seconds on a deep queue."""
    first = await _enqueue(postgres_store, submission, "first")
    await postgres_store.pool.execute(
        """
        INSERT INTO jobs (id, partition, file_id, status, lane, payload, partition_id, available_at)
        SELECT 'deep-' || g, partition, 'deep-' || g, 'QUEUED', 'cpu', '{"replace": true}', partition_id,
               clock_timestamp() - interval '1 minute'
          FROM jobs, generate_series(1, 5000) g WHERE id = $1
        """,
        first.id,
    )
    await _age(postgres_store, first.id, 600)
    await postgres_store.pool.execute("ANALYZE jobs")
    queries: list[tuple[str, tuple]] = []

    async def recorded(query, *args):
        queries.append((query, args))
        return []

    repo = postgres_store.job_repo
    with monkeypatch.context() as patched:
        patched.setattr(repo, "_fetch_without_jit", recorded)
        await repo.queue_lane_stats()
    [(query, args)] = queries
    assert args[0] == _TERMINAL_STATUSES
    plan = "\n".join(
        row[0] for row in await postgres_store.pool.fetch(f"EXPLAIN (ANALYZE, TIMING OFF, COSTS OFF) {query}", *args)
    )

    # One fence probe at most: the walk stopped at the first claimable job.
    probes = [line for line in plan.splitlines() if "file_fences" in line]
    assert probes and all("loops=1)" in line or "never executed" in line for line in probes), plan


# --- Leases, outage waits, unfinished commits ------------------------------------


async def test_an_idle_queue_has_no_lane_to_report(postgres_store, submission):  # noqa: F811
    await _enqueue(postgres_store, submission)

    assert await postgres_store.job_repo.queue_lane_health() == {}


async def test_an_expired_lease_counts_until_it_is_swept(postgres_store, submission):  # noqa: F811
    for index in (1, 2):
        await _enqueue(postgres_store, submission, index)
    expired, live = await _claim(postgres_store, limit=2)
    await _expire(postgres_store, expired.id)
    await postgres_store.pool.execute(
        "UPDATE jobs SET heartbeat_at = clock_timestamp() - interval '91 seconds' WHERE id = $1", expired.id
    )

    health = (await postgres_store.job_repo.queue_lane_health())["cpu"]
    assert health.expired_leases == 1
    assert 90 <= health.heartbeat_lag_seconds < 120

    await _sweep(postgres_store)
    health = (await postgres_store.job_repo.queue_lane_health())["cpu"]
    assert health.expired_leases == 0
    assert health.heartbeat_lag_seconds < 30


async def _shift_failures(store, job_id: str, *, first: int, last: int) -> None:
    """The job as if its first and last dependency failures were that many seconds ago, its delay kept."""
    await store.pool.execute(
        """
        UPDATE jobs SET first_failed_at = clock_timestamp() - make_interval(secs => $2),
                        available_at = available_at - make_interval(secs => $3),
                        updated_at = updated_at - make_interval(secs => $3)
         WHERE id = $1
        """,
        job_id,
        float(first),
        float(last),
    )


async def test_a_job_waiting_on_a_dependency_is_aged_from_its_first_failure_to_its_last(postgres_store, submission):  # noqa: F811
    job = await _enqueue(postgres_store, submission)
    [running] = await _claim(postgres_store)
    assert await _fail(postgres_store, running, VDBUnavailableError("down")) == "requeued"
    await _shift_failures(postgres_store, job.id, first=1000, last=0)

    health = (await postgres_store.job_repo.queue_lane_health())["cpu"]

    assert health.waiting_on_dependency == 1
    assert 990 <= health.oldest_dependency_wait_seconds <= 1000
    assert health.committed_unfinished == 0


async def test_a_job_that_only_waits_for_a_worker_since_a_short_outage_adds_no_age(postgres_store, submission):  # noqa: F811
    """The service may be back for long: the job failed once, 18 minutes ago, and is due since."""
    job = await _enqueue(postgres_store, submission)
    [running] = await _claim(postgres_store)
    assert await _fail(postgres_store, running, VDBUnavailableError("down")) == "requeued"
    await _shift_failures(postgres_store, job.id, first=1080, last=1080)

    health = (await postgres_store.job_repo.queue_lane_health())["cpu"]

    assert health.waiting_on_dependency == 1
    assert health.oldest_dependency_wait_seconds < 5


async def test_a_worker_that_shuts_down_is_not_one_more_dependency_failure(postgres_store, submission):  # noqa: F811
    """It gives the job back with its last error, long after the outage that caused it."""
    job = await _enqueue(postgres_store, submission)
    [running] = await _claim(postgres_store)
    assert await _fail(postgres_store, running, VDBUnavailableError("down")) == "requeued"
    await _shift_failures(postgres_store, job.id, first=1080, last=1080)
    [running] = await _claim(postgres_store)
    await postgres_store.job_repo.give_back_job(job_id=job.id, attempt=running.attempt, owner=running.lease_owner)

    assert (await postgres_store.job_repo.queue_lane_health())["cpu"] == QueueLaneHealth()


async def test_a_job_sent_to_another_lane_is_not_one_more_dependency_failure(postgres_store, submission):  # noqa: F811
    """Its give-back waits a few seconds on the new lane, long after the outage."""
    job = await _enqueue(postgres_store, submission)
    [running] = await _claim(postgres_store)
    assert await _fail(postgres_store, running, VDBUnavailableError("down")) == "requeued"
    await _shift_failures(postgres_store, job.id, first=1080, last=1080)
    first_failed_at = await postgres_store.pool.fetchval("SELECT first_failed_at FROM jobs WHERE id = $1", job.id)
    [running] = await _claim(postgres_store)

    assert (
        await postgres_store.job_repo.give_back_job(
            job_id=job.id, attempt=running.attempt, owner=running.lease_owner, lane="gpu-marker", delay_seconds=5
        )
        == DocumentStatus.QUEUED
    )

    health = await postgres_store.job_repo.queue_lane_health()
    assert health.get("gpu-marker", QueueLaneHealth()).waiting_on_dependency == 0
    row = await postgres_store.pool.fetchrow(
        "SELECT lane, error, error_code, first_failed_at FROM jobs WHERE id = $1", job.id
    )
    assert (row["lane"], row["error_code"], row["first_failed_at"]) == ("gpu-marker", None, first_failed_at)
    assert row["error"] is not None


async def test_a_crash_in_a_solo_run_is_not_one_more_dependency_failure(postgres_store, submission):  # noqa: F811
    """The sweeper requeues it with a delay, as a failure does, long after the outage."""
    job = await _enqueue(postgres_store, submission)
    [running] = await _claim(postgres_store)
    assert await _fail(postgres_store, running, VDBUnavailableError("down")) == "requeued"
    await _shift_failures(postgres_store, job.id, first=7200, last=7200)
    first_failed_at = await postgres_store.pool.fetchval("SELECT first_failed_at FROM jobs WHERE id = $1", job.id)
    [running] = await _claim(postgres_store)
    await postgres_store.pool.execute("UPDATE jobs SET run_alone = true WHERE id = $1", job.id)
    await _expire(postgres_store, running.id)

    assert (await _sweep(postgres_store)).reclaimed == 1

    assert (await postgres_store.job_repo.queue_lane_health())["cpu"] == QueueLaneHealth()
    row = await postgres_store.pool.fetchrow("SELECT error, first_failed_at FROM jobs WHERE id = $1", job.id)
    assert row["error"] is not None and row["first_failed_at"] == first_failed_at


async def test_a_lanes_age_is_its_longest_outage(postgres_store, submission):  # noqa: F811
    ages = {}
    for index, age in ((1, 100), (2, 1000), (3, 500)):
        ages[(await _enqueue(postgres_store, submission, index)).id] = age
    for running in await _claim(postgres_store, limit=3):
        assert await _fail(postgres_store, running, VDBUnavailableError("down")) == "requeued"
        await _shift_failures(postgres_store, running.id, first=ages[running.id], last=0)

    health = (await postgres_store.job_repo.queue_lane_health())["cpu"]

    assert health.waiting_on_dependency == 3
    assert 990 <= health.oldest_dependency_wait_seconds <= 1000


async def test_the_scrapes_queries_are_not_compiled(postgres_store, monkeypatch):
    """Compiling them can cost 400 ms at each scrape, when ``partitions`` was never analyzed."""
    settings = []
    fetch = asyncpg.Connection.fetch

    async def with_its_jit_setting(connection, query, *args, **kwargs):
        settings.append(await connection.fetchval("SHOW jit"))
        return await fetch(connection, query, *args, **kwargs)

    monkeypatch.setattr(asyncpg.Connection, "fetch", with_its_jit_setting)
    await postgres_store.job_repo.queue_lane_stats()
    await postgres_store.job_repo.queue_lane_health()

    assert settings == ["off", "off"]
    assert await postgres_store.pool.fetchval("SHOW jit") == "on"


async def test_a_retry_for_another_reason_after_an_outage_is_not_waiting_on_it(postgres_store, submission):  # noqa: F811
    """``first_failed_at`` stays set after the service came back: alone, it would hold the alert up."""
    job = await _enqueue(postgres_store, submission)
    [running] = await _claim(postgres_store)
    await postgres_store.pool.execute(
        "UPDATE jobs SET first_failed_at = clock_timestamp() - interval '1 hour' WHERE id = $1", job.id
    )
    outcome = await postgres_store.job_repo.fail_job(
        job_id=job.id,
        attempt=running.attempt,
        owner=running.lease_owner,
        error="e",
        error_reason="e",
        failure=_RETRYABLE,
    )

    assert outcome == "requeued"
    assert (await postgres_store.job_repo.queue_lane_health())["cpu"] == QueueLaneHealth()


async def test_a_committed_job_counts_until_it_completes(postgres_store, submission):  # noqa: F811
    """Running or queued again, it is counted from its commit, and as nothing else."""
    job = await _enqueue(postgres_store, submission)
    [running] = await _claim(postgres_store)
    assert await _commit(postgres_store, running)
    await postgres_store.pool.execute(
        "UPDATE files SET indexed_at = clock_timestamp() - interval '2000 seconds' WHERE file_id = $1", job.file_id
    )
    health = (await postgres_store.job_repo.queue_lane_health())["cpu"]
    assert health.committed_unfinished == 1
    assert 1999 <= health.oldest_committed_unfinished_seconds < 2030

    # The step after the commit fails on a service that is down: requeued, still one committed job.
    assert await _fail(postgres_store, running, VDBUnavailableError("down")) == "requeued"
    health = (await postgres_store.job_repo.queue_lane_health())["cpu"]
    assert (health.committed_unfinished, health.waiting_on_dependency) == (1, 0)

    await _age(postgres_store, job.id, 1)
    [running] = await _claim(postgres_store)
    await postgres_store.job_repo.settle_job(
        job_id=job.id, attempt=running.attempt, owner=running.lease_owner, status=DocumentStatus.COMPLETED
    )
    assert await postgres_store.job_repo.queue_lane_health() == {}


async def test_a_file_indexed_by_an_earlier_job_is_not_this_ones_commit(postgres_store, submission):  # noqa: F811
    job = await _enqueue(postgres_store, submission)
    [running] = await _claim(postgres_store)
    assert await _commit(postgres_store, running)
    await postgres_store.pool.execute("UPDATE files SET indexed_by_job = 'earlier' WHERE file_id = $1", job.file_id)

    assert (await postgres_store.job_repo.queue_lane_health())["cpu"].committed_unfinished == 0


# --- The counters ----------------------------------------------------------------


async def test_every_claim_is_counted_in_its_lane(postgres_store, submission, counted):  # noqa: F811
    for index, lane in enumerate(("cpu", "cpu", "remote")):
        await _enqueue(postgres_store, submission, index, lane=lane)

    await _claim(postgres_store, limit=5, lanes=("cpu", "remote"))
    await _claim(postgres_store, limit=5, lanes=("cpu", "remote"))  # nothing left

    assert counted() == {("claimed", "cpu"): 2, ("claimed", "remote"): 1}


async def test_an_expired_lease_is_counted_once_when_swept(postgres_store, submission, counted):  # noqa: F811
    await _enqueue(postgres_store, submission)
    [running] = await _claim(postgres_store)
    await _expire(postgres_store, running.id)

    await _sweep(postgres_store)
    await _sweep(postgres_store)

    assert counted() == {("claimed", "cpu"): 1, ("reclaimed", "cpu"): 1}


async def test_the_sweepers_poison_is_not_a_reclaim(postgres_store, submission, counted):  # noqa: F811
    await _enqueue(postgres_store, submission, max_attempts=1)
    [running] = await _claim(postgres_store)
    await postgres_store.pool.execute("UPDATE jobs SET run_alone = true WHERE id = $1", running.id)
    await _expire(postgres_store, running.id)

    assert (await _sweep(postgres_store)).poisoned == (running.id,)

    assert counted() == {("claimed", "cpu"): 1, ("poison", "cpu"): 1}


async def test_a_workers_poison_is_counted_and_a_stale_report_is_not(postgres_store, submission, counted):  # noqa: F811
    await _enqueue(postgres_store, submission, max_attempts=1)
    [running] = await _claim(postgres_store)

    async def fail() -> str:
        return await postgres_store.job_repo.fail_job(
            job_id=running.id,
            attempt=running.attempt,
            owner=running.lease_owner,
            error="e",
            error_reason="e",
            failure=_RETRYABLE,
        )

    assert [await fail(), await fail()] == ["poisoned", "stale"]
    assert counted() == {("claimed", "cpu"): 1, ("poison", "cpu"): 1}


async def test_a_supersession_is_counted_only_if_the_replace_is_accepted(postgres_store, submission, counted):  # noqa: F811
    """A refused replace rolls its supersession back, so it must not be counted."""
    repo = postgres_store.job_repo
    first = await _enqueue(postgres_store, submission)

    def replace(job_id: str, **update):
        return first.model_copy(update={"id": job_id, "object_key": f"uploads/{job_id}", **update})

    # Its content was never claimed, which is checked last: the older job was already superseded.
    unclaimed = {"metadata": {"content_sha256": "a" * 64}}
    with pytest.raises(ConflictError, match="already claimed"):
        await repo.enqueue(replace("refused", payload=unclaimed), default_quota=50, replace=True)
    assert counted() == {}
    assert (await repo.get_job(first.id)).status is DocumentStatus.QUEUED

    await repo.enqueue(replace("accepted"), default_quota=50, replace=True)

    assert counted() == {("superseded", None): 1}
