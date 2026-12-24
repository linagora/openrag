"""The deleted partitions job rows still name (``list_deleted_partitions``), against a real Postgres."""

from __future__ import annotations

import random
import uuid

import pytest
from core.models.catalog import DocumentStatus

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="session")]


async def _job(store, partition, status=DocumentStatus.COMPLETED, lane=None):
    await store.pool.execute(
        "INSERT INTO jobs (id, status, partition, file_id, lane) VALUES ($1, $2, $3, 'f', $4)",
        uuid.uuid4().hex,
        status.value,
        partition,
        lane,
    )


async def _deleted(store, **kwargs):
    return await store.job_repo.list_deleted_partitions(**kwargs)


async def test_only_partitions_that_no_longer_exist_are_listed_once_each(postgres_store):
    await postgres_store.partition_repo.create_partition("live")
    await _job(postgres_store, "live")
    for status, lane in (
        (DocumentStatus.COMPLETED, None),
        (DocumentStatus.FAILED, "cpu"),
        (DocumentStatus.QUEUED, "cpu"),
    ):
        await _job(postgres_store, "gone", status, lane)

    assert await _deleted(postgres_store) == ["gone"]


async def test_no_jobs_no_names(postgres_store):
    await postgres_store.partition_repo.create_partition("live")

    assert await _deleted(postgres_store) == []


async def test_a_partition_deleted_then_created_again_is_live(postgres_store):
    await postgres_store.partition_repo.create_partition("back")
    await _job(postgres_store, "back")
    await postgres_store.partition_repo.delete_partition("back")
    assert await _deleted(postgres_store) == ["back"]

    await postgres_store.partition_repo.create_partition("back")

    assert await _deleted(postgres_store) == []


async def test_names_come_in_order_one_keyset_page_at_a_time(postgres_store):
    """From PostgreSQL 16 the anti-join can hash the names and return them in any order: only the query sorts them."""
    names = [f"gone-{i:02d}" for i in range(20)]
    await postgres_store.partition_repo.create_partition("gone-07-live")
    for name in [*random.Random(7).sample(names, len(names)), "gone-07-live"]:
        await _job(postgres_store, name)

    assert await _deleted(postgres_store) == names
    pages, after = [], None
    # Bounded, so a query that ignores ``after`` fails here instead of paging forever.
    for _ in range(4):
        if not (page := await _deleted(postgres_store, after=after, limit=7)):
            break
        pages.append(page)
        after = page[-1]
    assert pages == [names[:7], names[7:14], names[14:]]


@pytest.mark.parametrize("limit", [0, 10_001])
async def test_the_page_size_is_bounded(postgres_store, limit):
    with pytest.raises(ValueError):
        await _deleted(postgres_store, limit=limit)
