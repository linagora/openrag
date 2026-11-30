from __future__ import annotations

import asyncio

import pytest
from core.ports.job_repo import QueueSweepResult
from services.workers.queue_sweeper import QueueSweeper


class _JobRepo:
    def __init__(self) -> None:
        self.calls = []

    async def sweep_queue_jobs(self, *, batch_size, retention_seconds):
        self.calls.append((batch_size, retention_seconds))
        return QueueSweepResult(lock_acquired=True, requeued=1)


@pytest.mark.asyncio
async def test_run_once_calls_the_bounded_repository_sweep() -> None:
    repo = _JobRepo()
    sweeper = QueueSweeper(repo, batch_size=17, retention_seconds=1234)

    result = await sweeper.run_once()

    assert result.requeued == 1
    assert repo.calls == [(17, 1234)]


@pytest.mark.asyncio
async def test_background_sweeper_retries_until_closed() -> None:
    repo = _JobRepo()
    round_finished = asyncio.Event()

    async def pause(_seconds: float) -> None:
        round_finished.set()
        await asyncio.Future()

    sweeper = QueueSweeper(repo, sleep=pause)
    await sweeper.start()
    await asyncio.wait_for(round_finished.wait(), timeout=1)
    await sweeper.close()

    assert repo.calls == [(100, 30 * 24 * 60 * 60)]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"interval_seconds": 0},
        {"batch_size": 0},
        {"retention_seconds": -1},
    ],
)
def test_invalid_sweeper_limits_are_rejected(kwargs) -> None:
    with pytest.raises(ValueError, match="Invalid queue sweeper"):
        QueueSweeper(_JobRepo(), **kwargs)
