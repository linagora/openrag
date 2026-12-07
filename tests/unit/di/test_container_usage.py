"""The container starts the usage recording in the API process, and only there."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Sequence
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from core.config.infrastructure import RDBConfig, VectorDBConfig
from core.config.root import Settings
from core.config.usage import UsageConfig
from core.ports.usage_repo import UsageRepository
from core.usage import UsageContext, UsageDelta, bind_usage_context, install_usage_sink, record_pages
from di.container import ServiceContainer

CONTEXT = UsageContext(user_id=3, operation="indexing", partition="p", end_user="partition:p")


class FakeUsageRepo(UsageRepository):
    def __init__(self) -> None:
        self.added: list[UsageDelta] = []
        self.purged: list[int] = []

    async def add(self, deltas: Sequence[UsageDelta]) -> None:
        self.added.extend(deltas)

    async def list_closed(self, *, user_id, after, since, limit):  # pragma: no cover - not used here
        raise NotImplementedError

    async def purge(self, *, retention_days: int) -> int:
        self.purged.append(retention_days)
        return 0


async def _nothing() -> None:
    return None


def container(*, usage: UsageConfig | None = None, repo: FakeUsageRepo | None = None) -> ServiceContainer:
    settings = Settings(
        rdb=RDBConfig(password="x"),
        vectordb=VectorDBConfig(collection_name="vdb_test"),
        usage=usage or UsageConfig(),
    )

    class FakeCatalogStore:
        usage_repo = repo or FakeUsageRepo()
        user_repo = SimpleNamespace(
            ensure_admin_user=lambda token: _nothing(), ensure_seed_users=lambda seeds: _nothing()
        )

        async def initialize(self):
            return None

        async def shutdown(self):
            return None

    c = ServiceContainer(settings)
    c._catalog_store = FakeCatalogStore()
    c._model_endpoint_service = SimpleNamespace(seed_defaults=_nothing, load_all=_nothing)
    c._preset_service = SimpleNamespace(seed_defaults=_nothing, load_all=_nothing)
    c._prompt_service = SimpleNamespace(seed_defaults=_nothing)
    c._partition_service = SimpleNamespace(seed_default_partition=_nothing, load_partitions=_nothing)
    c._embedder_swap_service = SimpleNamespace(watch=_nothing, shutdown=_nothing)
    return c


@pytest.fixture(autouse=True)
def _stub_milvus_clients(monkeypatch):
    """``ServiceContainer(settings)`` builds a Milvus store at once, and the real client dials out."""
    import services.storage.milvus_store as milvus_store

    monkeypatch.setattr(milvus_store, "MilvusClient", MagicMock())
    monkeypatch.setattr(milvus_store, "AsyncMilvusClient", MagicMock())


@pytest.fixture(autouse=True)
def _no_sink_left_behind():
    yield
    install_usage_sink(None)


async def test_the_api_process_records_usage_and_writes_it_when_it_stops():
    repo = FakeUsageRepo()
    c = container(repo=repo)

    await c.initialize(record_usage=True)
    with bind_usage_context(CONTEXT):
        record_pages("marker", 12)
    await c.shutdown()

    (delta,) = repo.added
    assert (delta.key.user_id, delta.key.model, delta.totals.units) == (3, "marker", 12)
    with bind_usage_context(CONTEXT):
        record_pages("marker", 3)
    assert len(repo.added) == 1


async def test_the_api_process_purges_what_is_older_than_the_retention():
    repo = FakeUsageRepo()
    c = container(usage=UsageConfig(retention_days=21), repo=repo)

    await c.initialize(record_usage=True)
    # As long as a machine under load may need: the loop ends the moment it purged.
    deadline = time.monotonic() + 20
    while not repo.purged and time.monotonic() < deadline:
        await asyncio.sleep(0.01)
    await c.shutdown()

    assert repo.purged == [21]


async def test_a_process_that_was_not_asked_to_record_does_not():
    repo = FakeUsageRepo()
    c = container(repo=repo)

    await c.initialize()
    with bind_usage_context(CONTEXT):
        record_pages("marker", 12)
    await c.shutdown()

    assert repo.added == []
    assert repo.purged == []


async def test_usage_tracking_can_be_switched_off():
    repo = FakeUsageRepo()
    c = container(usage=UsageConfig(enabled=False), repo=repo)

    await c.initialize(record_usage=True)
    with bind_usage_context(CONTEXT):
        record_pages("marker", 12)
    await c.shutdown()

    assert repo.added == []
    assert repo.purged == []


def test_the_usage_service_reads_from_the_catalog_usage_repo():
    repo = FakeUsageRepo()
    c = container(repo=repo)

    service = c.usage_service

    assert service is c.usage_service
    assert service._usage_repo is repo
