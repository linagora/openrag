"""The budgets of a process's ``ConcurrencyLimiter``, read from the settings once (#1588).

Each budget is the total a deployment allows on one endpoint use. Until the
limiter shared by every pod (on Postgres) lands, each process runs its own
:class:`~services.inference.local_concurrency_limiter.LocalConcurrencyLimiter`
with its share of each total: ``max(1, total // semaphore.limiter_pods)``.
With every pod of the Deployment running, they send at most the total; with
fewer, less of it is used. Three cases exceed it, which only the shared limiter
removes: the ``max(1, ...)`` when there are more pods than permits (which
:func:`concurrency_budgets` warns about); more pods running than the divisor
counts, as in a rolling update; and a budget two Deployments both use (``vlm``:
the API's ``extractText`` and the workers), each dividing its own.

``stt`` has no limit: each speech-to-text endpoint keeps only its own bound
(its Concurrency per worker, or ``loader.transcriber.max_concurrent_chunks``),
as with Ray. One budget for every endpoint would let a busy server hold the
permits a separately provisioned one waits for, and cut an endpoint's own
concurrency without a word; a budget per endpoint needs the shared limiter.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from core.ports.concurrency_limiter import LimiterName
from core.utils.exceptions import ConfigError
from core.utils.logging import get_logger

if TYPE_CHECKING:
    from core.config.root import Settings

logger = get_logger()

#: Where each limited budget's total comes from, for the messages.
_SETTING: dict[LimiterName, str] = {
    "llm_indexing": "LLM_INDEXING_CONCURRENCY (or LLM_SEMAPHORE)",
    "llm_chat": "LLM_SEMAPHORE",
    "vlm": "VLM_SEMAPHORE",
    "embed_indexing": "EMBEDDER_GLOBAL_CONCURRENCY",
}


def total_budgets(settings: Settings) -> dict[LimiterName, int | None]:
    """The deployment's total of each budget: ``None`` for no limit.

    Raises :class:`~core.utils.exceptions.ConfigError` for a total below 1:
    no permit at all would stop every call, and the share's minimum of one
    must not turn such a setting into a working one.
    """
    semaphore = settings.semaphore
    llm_indexing = semaphore.llm_indexing_concurrency
    totals: dict[LimiterName, int | None] = {
        "llm_indexing": llm_indexing if llm_indexing is not None else semaphore.llm_semaphore,
        "llm_chat": semaphore.llm_semaphore,
        "vlm": semaphore.vlm_semaphore,
        "embed_indexing": semaphore.embedder_global_concurrency,
        # No shared budget: see the module docstring.
        "stt": None,
    }
    for name, total in totals.items():
        if total is not None and total < 1:
            raise ConfigError(f"{_SETTING[name]} is {total}: it must be at least 1")
    return totals


def pod_share(total: int | None, pods: int) -> int | None:
    """One pod's share of *total* (at least 1) among *pods*: at least 1, ``None`` for no limit."""
    if total is None:
        return None
    return max(1, total // pods)


def concurrency_budgets(settings: Settings) -> dict[LimiterName, int | None]:
    """This process's budgets: its share of each total among ``semaphore.limiter_pods`` pods.

    Warns once per budget whose share, times the pods, exceeds its total: the
    endpoint can then see more than the total at full scale.
    """
    pods = settings.semaphore.limiter_pods
    budgets: dict[LimiterName, int | None] = {}
    for name, total in total_budgets(settings).items():
        share = pod_share(total, pods)
        if total is not None and share is not None and share * pods > total:
            logger.bind(limiter=name, total=total, pods=pods, share=share).warning(
                "{setting} is {total} for {pods} pods (CONCURRENCY_LIMITER_PODS): each pod takes 1, "
                "so the endpoint can see up to {pods} calls at full scale",
                setting=_SETTING[name],
                total=total,
                pods=pods,
            )
        budgets[name] = share
    return budgets


__all__ = ["concurrency_budgets", "pod_share", "total_budgets"]
