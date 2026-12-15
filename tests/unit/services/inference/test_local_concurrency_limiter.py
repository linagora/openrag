"""The in-process ConcurrencyLimiter: the conformance suite, then how it reads its budgets."""

import pytest
from concurrency_limiter_conformance import ConcurrencyLimiterConformance, budgets
from services.inference.local_concurrency_limiter import LocalConcurrencyLimiter


class TestLocalConcurrencyLimiter(ConcurrencyLimiterConformance):
    @pytest.fixture
    def make_limiter(self):
        return LocalConcurrencyLimiter


def test_every_budget_must_be_named():
    given = budgets(llm_indexing=4)
    del given["stt"]

    with pytest.raises(ValueError, match=r"missing \['stt'\]"):
        LocalConcurrencyLimiter(given)


def test_a_name_that_is_no_limiter_is_refused():
    with pytest.raises(ValueError, match=r"unknown \['llm'\]"):
        LocalConcurrencyLimiter({**budgets(), "llm": 4})


@pytest.mark.parametrize("budget", [0, -1, 2.5, "4", True])
def test_a_budget_must_be_a_whole_number_of_at_least_one(budget):
    with pytest.raises(ValueError, match="concurrency budget vlm"):
        LocalConcurrencyLimiter(budgets(vlm=budget))
