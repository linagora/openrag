"""The in-process ConcurrencyLimiter: the conformance suite, then what only it does."""

import pytest
from concurrency_limiter_conformance import ConcurrencyLimiterConformance, assert_budget_is, budgets
from services.inference.local_concurrency_limiter import LocalConcurrencyLimiter


class TestLocalConcurrencyLimiter(ConcurrencyLimiterConformance):
    @pytest.fixture
    def make_limiter(self):
        return LocalConcurrencyLimiter


@pytest.mark.parametrize("budget", [1, None], ids=["bounded", "unset"])
async def test_a_permit_entered_twice_is_refused(budget):
    """So a caller that keeps one permit fails here, not only with a limiter shared by pods."""
    permit = LocalConcurrencyLimiter(budgets(llm_indexing=budget)).permit("llm_indexing")
    async with permit:
        pass

    with pytest.raises(RuntimeError, match="entered once"):
        async with permit:
            pass


@pytest.mark.parametrize("entered", [True, False], ids=["given-back-twice", "never-entered"])
async def test_a_permit_that_holds_no_slot_never_grows_the_budget(entered):
    """With another permit held, which the bounded semaphore alone would not catch."""
    limiter = LocalConcurrencyLimiter(budgets(llm_indexing=2))
    other = limiter.permit("llm_indexing")
    await other.__aenter__()
    permit = limiter.permit("llm_indexing")
    if entered:
        await permit.__aenter__()
        await permit.__aexit__(None, None, None)

    with pytest.raises(RuntimeError, match="holds no slot"):
        await permit.__aexit__(None, None, None)
    await other.__aexit__(None, None, None)
    await assert_budget_is(limiter, "llm_indexing", 2, ConcurrencyLimiterConformance.SETTLE)
