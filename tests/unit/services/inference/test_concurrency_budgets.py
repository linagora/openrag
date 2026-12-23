"""Each process's budgets: its share of each deployment total (#1588, per-pod budgets)."""

from types import SimpleNamespace

import pytest
from core.config.endpoints import SemaphoreConfig
from core.ports.concurrency_limiter import LIMITER_NAMES
from core.utils.exceptions import ConfigError
from services.inference import concurrency_budgets as budgets_module
from services.inference.concurrency_budgets import concurrency_budgets, pod_share, total_budgets
from services.inference.local_concurrency_limiter import LocalConcurrencyLimiter


def _settings(*, stt: int = 20, **semaphore):
    return SimpleNamespace(
        semaphore=SemaphoreConfig(**semaphore),
        loader=SimpleNamespace(transcriber=SimpleNamespace(max_concurrent_chunks=stt)),
    )


def test_the_defaults_keep_todays_numbers():
    assert total_budgets(_settings()) == {
        # Indexing takes LLM_SEMAPHORE's number on a budget of its own.
        "llm_indexing": 10,
        "llm_chat": 10,
        "vlm": 10,
        # No global bound on the embedder unless set, as with Ray.
        "embed_indexing": None,
        # Each speech-to-text endpoint keeps its own bound only, as with Ray.
        "stt": None,
    }


def test_llm_indexing_concurrency_sets_indexings_budget_only():
    totals = total_budgets(_settings(llm_semaphore=4, llm_indexing_concurrency=40, embedder_global_concurrency=16))

    assert totals["llm_indexing"] == 40
    assert totals["llm_chat"] == 4
    assert totals["embed_indexing"] == 16


@pytest.mark.parametrize(
    ("total", "pods", "share"),
    [(10, 1, 10), (10, 3, 3), (50, 10, 5), (10, 10, 1), (3, 10, 1), (None, 4, None)],
)
def test_a_pods_share(total, pods, share):
    assert pod_share(total, pods) == share


def test_each_process_takes_its_share_of_every_budget():
    budgets = concurrency_budgets(
        _settings(llm_semaphore=10, vlm_semaphore=7, llm_indexing_concurrency=40, limiter_pods=4, stt=20)
    )

    assert budgets == {"llm_indexing": 10, "llm_chat": 2, "vlm": 1, "embed_indexing": None, "stt": None}
    # Every budget named, so the limiter accepts them as they are.
    assert set(budgets) == set(LIMITER_NAMES)
    LocalConcurrencyLimiter(budgets)


def test_more_pods_than_permits_warns(monkeypatch):
    warned: list[str] = []

    class _Logger:
        def bind(self, **fields):
            warned.append(fields["limiter"])
            return self

        def warning(self, *args, **kwargs):
            pass

    monkeypatch.setattr(budgets_module, "logger", _Logger())

    budgets = concurrency_budgets(_settings(llm_semaphore=10, vlm_semaphore=2, limiter_pods=5, stt=20))

    # 2 VLM permits for 5 pods: each still takes 1, so up to 5 at full scale.
    assert budgets["vlm"] == 1
    assert warned == ["vlm"]


def test_limiter_pods_is_at_least_one():
    with pytest.raises(ValueError):
        SemaphoreConfig(limiter_pods=0)
    with pytest.raises(ValueError):
        SemaphoreConfig(llm_indexing_concurrency=0)


@pytest.mark.parametrize(
    ("settings", "setting"),
    [
        ({"vlm_semaphore": -1}, "VLM_SEMAPHORE"),
        ({"vlm_semaphore": 0}, "VLM_SEMAPHORE"),
        # LLM_SEMAPHORE sets both LLM budgets: the first one named is indexing's.
        ({"llm_semaphore": 0}, "LLM_SEMAPHORE"),
        ({"llm_semaphore": 0, "llm_indexing_concurrency": 4}, "LLM_SEMAPHORE"),
    ],
)
@pytest.mark.parametrize("pods", [1, 4])
def test_a_total_below_one_is_refused_before_it_is_divided(settings, setting, pods):
    """A share is at least 1, but only for a valid total: 0 or -1 permits stops the process."""
    with pytest.raises(ConfigError, match=setting):
        concurrency_budgets(_settings(limiter_pods=pods, **settings))


def test_a_valid_total_spread_over_more_pods_still_gives_each_one_permit():
    budgets = concurrency_budgets(_settings(llm_semaphore=1, vlm_semaphore=1, limiter_pods=8))

    assert budgets["llm_chat"] == budgets["vlm"] == 1
