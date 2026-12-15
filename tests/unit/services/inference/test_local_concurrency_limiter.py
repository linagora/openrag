"""The in-process ConcurrencyLimiter: the conformance suite, then what only it does."""

import pytest
from concurrency_limiter_conformance import ConcurrencyLimiterConformance, budgets, enters_now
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


async def test_a_permit_given_back_twice_never_grows_the_budget():
    limiter = LocalConcurrencyLimiter(budgets(llm_indexing=1))
    permit = limiter.permit("llm_indexing")
    await permit.__aenter__()
    await permit.__aexit__(None, None, None)

    with pytest.raises(ValueError):
        await permit.__aexit__(None, None, None)
    async with limiter.permit("llm_indexing"):
        assert not await enters_now(limiter, "llm_indexing", ConcurrencyLimiterConformance.SETTLE)
