"""What an indexing failure was, and whether trying again later can help (#1536).

Pure: no infrastructure imports. The indexing callback reports it today; the
Postgres queue's retry decision is meant to use the same function, so the two
never disagree about what is transient.
"""

from __future__ import annotations

from dataclasses import dataclass

from core.utils.exceptions import OpenRAGError

#: Statuses that mean "the service is busy or away, not that the request is
#: wrong". The inference clients retry on them (``services/inference/_retry``).
RETRYABLE_STATUS_CODES = frozenset({429, 502, 503, 504})

OUT_OF_MEMORY = "OUT_OF_MEMORY"
UNEXPECTED_ERROR = "UNEXPECTED_ERROR"

# openrag's Ray wrapper (call_ray_actor_with_timeout) re-raises a remote failure
# as a RuntimeError whose __cause__ is the original error (as Ray's RayTaskError
# subclass of it), sometimes through more than one hop: look that far for it.
_MAX_CAUSE_DEPTH = 8


@dataclass(frozen=True, slots=True)
class FailureKind:
    """``error_reason``: a stable code (``VDB_INSERT_ERROR``, ``NO_INDEXABLE_CONTENT``…).
    ``retryable``: the cause looked transient, so sending the file again later can
    succeed. False unless the failure is known to be transient."""

    error_reason: str
    retryable: bool


def classify_failure(exc: BaseException) -> FailureKind:
    """Classify an indexing failure from its exception.

    - An ``OpenRAGError`` (the first one down the cause chain) gives its
      ``code``, and is retryable when its ``status_code`` says the service was
      busy or away (429, 502, 503, 504): a Milvus write refused by its rate
      limit, an embedder restarting, a lost connection.
    - A ``MemoryError`` (a parse over its memory ceiling) is ``OUT_OF_MEMORY``:
      the same file runs out again.
    - Anything else is ``UNEXPECTED_ERROR``, not retryable: nothing says
      another try would go differently.
    """
    error = _first_in_cause_chain(exc, OpenRAGError)
    if error is not None:
        return FailureKind(error_reason=error.code, retryable=error.status_code in RETRYABLE_STATUS_CODES)
    if _first_in_cause_chain(exc, MemoryError) is not None:
        return FailureKind(error_reason=OUT_OF_MEMORY, retryable=False)
    return FailureKind(error_reason=UNEXPECTED_ERROR, retryable=False)


def _first_in_cause_chain[E: BaseException](exc: BaseException, kind: type[E]) -> E | None:
    seen: set[int] = set()
    current: BaseException | None = exc
    for _ in range(_MAX_CAUSE_DEPTH):
        if current is None or id(current) in seen:
            return None
        if isinstance(current, kind):
            return current
        seen.add(id(current))
        current = current.__cause__
    return None
