"""R1 (IDX_03B_SPEC section 9): 20 workers claim from one lane at once; every job is claimed at most once (I1)."""

from __future__ import annotations

import asyncio
from collections import Counter

import asyncpg
import pytest
import pytest_asyncio
from core.config.infrastructure import RDBConfig
from core.models.catalog import IndexationJob
from services.persistence.connection import _init_connection
from services.persistence.job_repo import PgJobRepository

from .test_file_quota_reservations import _create_user

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="session")]

_WORKERS = 20
_PARTITIONS = 4
_JOBS_PER_PARTITION = 15  # 60 jobs: more than one claim round per worker


@pytest_asyncio.fixture(loop_scope="session")
async def wide_job_repo(test_rdb_config: RDBConfig, postgres_store):
    """A job repository whose pool holds every worker's claim at once.

    The shared store's pool is capped at four connections, which would queue
    most claims in the pool instead of racing them on the row locks.
    """
    pool = await asyncpg.create_pool(
        host=test_rdb_config.host,
        port=test_rdb_config.port,
        user=test_rdb_config.user,
        password=test_rdb_config.password,
        database=test_rdb_config.database,
        min_size=_WORKERS,
        max_size=_WORKERS,
        init=_init_connection,
    )
    try:
        yield PgJobRepository(lambda: pool)
    finally:
        await pool.close()


@pytest.mark.parametrize("limit", [1, 4])
async def test_r1_twenty_workers_claim_each_job_at_most_once(postgres_store, wide_job_repo, limit):
    user_id = await _create_user(postgres_store, file_quota=-1)
    expected: set[str] = set()
    for p in range(_PARTITIONS):
        partition = f"r1-{limit}-{p}"
        await postgres_store.partition_repo.create_partition(partition)
        for i in range(_JOBS_PER_PARTITION):
            job = IndexationJob(
                partition=partition,
                file_id=f"f{i}",
                user_id=user_id,
                lane="cpu",
                object_key=f"uploads/{partition}/f{i}",
            )
            expected.add((await postgres_store.job_repo.enqueue(job, default_quota=-1)).id)

    start = asyncio.Event()

    async def worker(index: int) -> list[IndexationJob]:
        await start.wait()
        taken: list[IndexationJob] = []
        while True:
            batch = await wide_job_repo.claim_jobs(
                lanes=["cpu"], limit=limit, owner=f"r1-worker-{index}", lease_seconds=90
            )
            if not batch:
                return taken
            taken.extend(batch)

    tasks = [asyncio.create_task(worker(index)) for index in range(_WORKERS)]
    start.set()
    results = await asyncio.wait_for(asyncio.gather(*tasks), timeout=120)

    claims = [job for batch in results for job in batch]
    counts = Counter(job.id for job in claims)
    assert [job_id for job_id, n in counts.items() if n > 1] == []  # I1: never twice
    assert set(counts) == expected  # and nothing left behind
    assert all(job.attempt == 1 for job in claims)

    rows = await postgres_store.pool.fetch(
        """
        SELECT j.id, j.status, j.lease_owner, f.holder_id
          FROM jobs j LEFT JOIN file_fences f ON f.partition_name = j.partition AND f.file_id = j.file_id
         WHERE j.id = ANY($1::text[])
        """,
        list(expected),
    )
    owner_of = {job.id: job.lease_owner for job in claims}
    for row in rows:
        assert row["status"] == "SERIALIZING"
        assert row["lease_owner"] == owner_of[row["id"]]
        assert row["holder_id"] == row["id"]  # the fence follows the claim
