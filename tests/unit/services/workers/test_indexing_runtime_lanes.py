"""IndexingRuntime: what a queue worker's lanes start, size and close."""

from __future__ import annotations

import pytest
from services.workers.indexer_pool import IndexingRuntime


class _Dispatcher:
    """Stands in for the ParserDispatcher: records the backends it is asked about."""

    def __init__(self) -> None:
        self.calls: list = []

    def allow_local_engines(self, backends):
        self.calls.append(("allow", list(backends)))

    async def start_engines(self, backends):
        self.calls.append(("start", list(backends)))

    async def close_engines(self, grace):
        self.calls.append(("close", grace))

    def engine_slots(self, backend):
        self.calls.append(("slots", backend))
        return {"marker": 2, "docling": 1}[backend]


def _runtime() -> tuple[IndexingRuntime, _Dispatcher]:
    runtime = IndexingRuntime.__new__(IndexingRuntime)
    dispatcher = _Dispatcher()
    runtime._parser = dispatcher
    return runtime, dispatcher


@pytest.mark.parametrize(
    ("lanes", "backends"),
    [
        (["gpu-marker"], ["marker"]),
        (["gpu-marker", "gpu-docling"], ["marker", "docling"]),
        (["cpu", "gpu-docling", "remote"], ["docling"]),
        (["cpu"], []),
    ],
)
async def test_start_starts_the_engines_of_the_gpu_lanes_only(lanes, backends):
    runtime, dispatcher = _runtime()

    await runtime.start(lanes)

    assert dispatcher.calls == [("allow", backends), ("start", backends)]


async def test_close_closes_the_engines_with_the_grace():
    runtime, dispatcher = _runtime()

    await runtime.close(12.5)

    assert dispatcher.calls == [("close", 12.5)]


def test_a_gpu_lane_s_capacity_is_its_engine_s_slots():
    runtime, dispatcher = _runtime()

    assert (runtime.capacity("gpu-marker"), runtime.capacity("gpu-docling")) == (2, 1)
    assert dispatcher.calls == [("slots", "marker"), ("slots", "docling")]


@pytest.mark.parametrize("lane", ["cpu", "remote"])
def test_the_other_lanes_have_no_capacity_of_their_own(lane):
    runtime, dispatcher = _runtime()

    assert runtime.capacity(lane) is None
    assert dispatcher.calls == []
