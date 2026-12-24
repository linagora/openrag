"""Runtime inference helpers that depend on infrastructure services."""

import asyncio
import functools
import os
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractAsyncContextManager, nullcontext
from typing import TYPE_CHECKING, Any

from core.config import load_config
from core.ports.concurrency_limiter import ConcurrencyLimiter
from core.utils.logging import get_logger
from fast_langdetect import LangDetectConfig, LangDetector
from services.inference.distributed_semaphore import DistributedSemaphore

if TYPE_CHECKING:
    from core.config.root import Settings

logger = get_logger()

_LANG_DETECT_CACHE_DIR = "/app/model_weights/"
# Built on first use, with the model from ``language_detection.model``.
_lang_detector: LangDetector | None = None
# Detection runs in worker threads: only one of them builds the detector and
# attempts the first model load, the others wait for its outcome.
_lang_detector_lock = threading.Lock()
# Set once the bundled model fails too: detection then answers None at once.
_lang_detector_unavailable = False
# Callers fall back to a default language, so a broken detector is otherwise
# silent: report its first failure once per process.
_detector_failure_logged = False
# Detections wait here for the first model load, which can block for minutes:
# a dedicated thread keeps them off the event loop's default executor, shared
# with the other CPU-bound stages.
_lang_detect_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="lang-detect")


def _build_lang_detector(model: str) -> LangDetector:
    # fast-langdetect refuses a cache_dir that doesn't exist, so outside the
    # images (which create /app/model_weights) let it use its own temp cache.
    return LangDetector(
        config=LangDetectConfig(
            max_input_length=1024,
            model=model,
            cache_dir=_LANG_DETECT_CACHE_DIR if os.path.isdir(_LANG_DETECT_CACHE_DIR) else None,
        )
    )


def _load_lang_detector() -> None:
    # ``full`` and ``auto`` download the full model on first use and cache it
    # only once the download succeeds: without network access, every attempt
    # would retry it and block for minutes. A failed load is paid once per
    # process, then the bundled ``lite`` model (shipped inside the
    # fast-langdetect package) takes over. Any exception counts as a failed
    # load (a download error, but also MemoryError or an unreadable cache).
    global _lang_detector, _lang_detector_unavailable
    model = load_config().language_detection.model
    try:
        detector = _build_lang_detector(model)
        # Loads the model now rather than on the first detection.
        detector.detect("warm up", k=1)
    except Exception as exc:
        if model != "lite":
            logger.warning(
                "Language detection model '{}' (LANGDETECT_MODEL / language_detection.model) could not be loaded, "
                "using the bundled 'lite' model instead: {}",
                model,
                exc,
            )
            try:
                detector = _build_lang_detector("lite")
                detector.detect("warm up", k=1)
            except Exception as lite_exc:
                exc = lite_exc
            else:
                _lang_detector = detector
                return
        _lang_detector_unavailable = True
        logger.error(
            "Language detection is disabled for this process: the bundled 'lite' model could not be loaded. "
            "Files fall back to the default language: {}",
            exc,
        )
        return
    _lang_detector = detector


def _get_lang_detector() -> LangDetector | None:
    if _lang_detector is not None:
        return _lang_detector
    if _lang_detector_unavailable:
        return None
    with _lang_detector_lock:
        if _lang_detector_unavailable:
            return None
        if _lang_detector is None:
            _load_lang_detector()
    return _lang_detector


def detect_language(text: str, *, min_confidence: float = 0.0):
    """Detect the primary language of ``text`` above an optional confidence floor."""
    normalized = text.strip() if isinstance(text, str) else ""
    if not normalized:
        return None
    try:
        detector = _get_lang_detector()
        if detector is None:
            return None
        outputs = detector.detect(normalized, k=1, threshold=min_confidence)
    except Exception as exc:
        global _detector_failure_logged
        if not _detector_failure_logged:
            _detector_failure_logged = True
            logger.warning("Language detection failed, falling back to the default language: {}", exc)
        return None
    if not outputs:
        return None
    first = outputs[0]
    return first.get("lang") if isinstance(first, dict) else None


async def detect_language_off_loop(text: str, *, min_confidence: float = 0.0):
    """Run ``detect_language`` on the dedicated detection thread."""
    return await asyncio.get_running_loop().run_in_executor(
        _lang_detect_executor, functools.partial(detect_language, text, min_confidence=min_confidence)
    )


#: Set by :func:`use_concurrency_limiter`: the limiter of a process that runs
#: without Ray. ``None``: the Ray semaphore actors.
_concurrency_limiter: ConcurrencyLimiter | None = None

#: A factory of permits: called once for each block that needs one.
PermitFactory = Callable[[], AbstractAsyncContextManager[Any]]


def use_concurrency_limiter(settings: "Settings") -> ConcurrencyLimiter:
    """Take this process's permits from a ``ConcurrencyLimiter``, instead of the Ray actors.

    For a process that runs without Ray: a queue worker, and the API with
    ``INDEXING_BACKEND=queue``. The limiter is local to the process, with its
    share of each budget among ``semaphore.limiter_pods`` pods
    (:func:`~services.inference.concurrency_budgets.concurrency_budgets`).
    Called before the first inference call, so every caller takes its permits
    from it. Again, it keeps the first limiter and returns it: permits held on
    one limiter can't be given back to another.
    """
    global _concurrency_limiter
    if _concurrency_limiter is None:
        from services.inference.concurrency_budgets import concurrency_budgets
        from services.inference.local_concurrency_limiter import LocalConcurrencyLimiter

        budgets = concurrency_budgets(settings)
        _concurrency_limiter = LocalConcurrencyLimiter(budgets)
        logger.bind(pods=settings.semaphore.limiter_pods, **budgets).info(
            "Inference calls are bounded by this process's concurrency limiter"
        )
    return _concurrency_limiter


def concurrency_limiter() -> ConcurrencyLimiter | None:
    """This process's limiter, ``None`` when its permits come from the Ray actors."""
    return _concurrency_limiter


def _ray_semaphore(name: str, max_concurrent_ops: int) -> DistributedSemaphore:
    """The cluster's semaphore actor named ``name``, created with ``max_concurrent_ops`` if absent."""
    return DistributedSemaphore(name=name, max_concurrent_ops=max_concurrent_ops)


def llm_indexing_permits(settings: "Settings") -> PermitFactory:
    """Permits for indexing's LLM calls (contextualization, topic tags).

    ``llm_indexing`` of the limiter, or the Ray ``llmSemaphore``, created with
    ``settings``' limit: ``load_config()`` may be another configuration.
    """
    limiter = _concurrency_limiter
    if limiter is not None:
        return lambda: limiter.permit("llm_indexing")
    semaphore = _ray_semaphore("llmSemaphore", settings.semaphore.llm_semaphore)
    return lambda: semaphore


def embed_indexing_permit() -> AbstractAsyncContextManager[Any]:
    """A permit for one of indexing's embedding batches: ``embed_indexing`` of the limiter.

    With Ray, none (a ``nullcontext``): there is no bound across files.
    Read at each call, so an embedder built before the limiter was installed
    still takes its permits.
    """
    limiter = _concurrency_limiter
    return limiter.permit("embed_indexing") if limiter is not None else nullcontext()


def get_llm_semaphore() -> AbstractAsyncContextManager[Any]:
    """A permit for one of chat's map-reduce LLM calls.

    ``llm_chat`` of the limiter, its own budget, so an indexing batch never
    holds the permits chat waits for. With Ray, the ``llmSemaphore`` that
    indexing shares.
    """
    if _concurrency_limiter is not None:
        return _concurrency_limiter.permit("llm_chat")
    config = load_config()
    return _ray_semaphore("llmSemaphore", config.semaphore.llm_semaphore)


def get_vlm_semaphore() -> AbstractAsyncContextManager[Any]:
    """A permit for one image caption: ``vlm`` of the limiter, or the Ray ``vlmSemaphore``."""
    if _concurrency_limiter is not None:
        return _concurrency_limiter.permit("vlm")
    config = load_config()
    return _ray_semaphore("vlmSemaphore", config.semaphore.vlm_semaphore)
