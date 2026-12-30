import pytest
from api.dependencies.llm import get_partition_name
from core.utils.consts import LEGACY_PARTITION_PREFIX, PARTITION_PREFIX
from fastapi import HTTPException


class FakePartitionService:
    def __init__(self, existing: set[str] | None = None) -> None:
        self.existing = existing or set()

    async def partition_exists(self, partition: str) -> bool:
        return partition in self.existing


@pytest.mark.asyncio
async def test_get_partition_name_all_is_no_partition_for_user_without_partitions():
    partitions = await get_partition_name(
        "openrag-all",
        [],
        partition_service=FakePartitionService({"legal"}),
        is_admin=False,
    )

    # Neither ["all"] (every partition) nor None (no search at all).
    assert partitions == []


@pytest.mark.asyncio
async def test_get_partition_name_refuses_a_partition_to_a_user_without_partitions():
    with pytest.raises(HTTPException) as exc:
        await get_partition_name("openrag-legal", [], partition_service=FakePartitionService({"legal"}))

    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_get_partition_name_all_uses_accessible_partitions():
    partitions = await get_partition_name(
        "openrag-all",
        ["legal", "finance"],
        partition_service=FakePartitionService(),
        is_admin=False,
    )

    assert partitions == ["legal", "finance"]


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", [PARTITION_PREFIX, LEGACY_PARTITION_PREFIX])
async def test_get_partition_name_retains_prefix_in_partition_name(prefix):
    partition = f"finance-{prefix}archive"
    partitions = await get_partition_name(
        f"{prefix}{partition}",
        [partition],
        partition_service=FakePartitionService({partition}),
    )

    assert partitions == [partition]
