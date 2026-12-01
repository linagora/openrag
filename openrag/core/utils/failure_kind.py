"""What an indexing failure was, and whether trying again later can help (#1536).

The specification is IDX_03B_SPEC section 6 ("Retries") and its error-code
table ("Error codes and the callback"): the Ray path's callback uses it today,
and the Postgres queue's ``fail()`` is to use the same function, so the two
never disagree about what is transient.

Pure: no infrastructure imports. An adapter translates its driver's errors
into ours (Milvus's rate limit into ``VDBUnavailableError``); this module sees
only our exceptions and the built-in ones.
"""

from __future__ import annotations

import errno
import socket
from dataclasses import dataclass
from typing import Literal

from core.utils.exceptions import (
    DocumentNotFoundError,
    EmbeddingConnectionError,
    EmbeddingTimeoutError,
    FileFenceLostError,
    InferenceConnectionError,
    InferenceTimeoutError,
    NoIndexableContentError,
    OpenRAGError,
    ParseTimeoutError,
    PartitionNotFoundError,
    PostgresError,
    QuotaExceededError,
    ServiceUnavailableError,
    ValidationError,
    VDBConnectionError,
    VDBUnavailableError,
    WorkerUnavailableError,
)

#: Statuses that mean "the service is busy or away, not that the request is
#: wrong". The inference clients retry on them (``services/inference/_retry``).
RETRYABLE_STATUS_CODES = frozenset({429, 502, 503, 504})

#: ``dependency``: a service the job needs is down or refusing work.
#: ``retryable``: transient, but not a known outage. ``fatal``: the rest.
FailureKind = Literal["dependency", "retryable", "fatal"]

# Public API: the callback carries these. The list only grows; a code is never
# renamed or reused (IDX_03B_SPEC, "Error codes and the callback").
DEPENDENCY_UNAVAILABLE = "dependency_unavailable"
TRANSIENT = "transient"
PARSE_TIMEOUT = "parse_timeout"
PARSE_MEMORY_LIMIT = "parse_memory_limit"
NO_INDEXABLE_CONTENT = "no_indexable_content"
VALIDATION = "validation"
QUOTA_EXCEEDED = "quota_exceeded"
NOT_FOUND = "not_found"
UNEXPECTED = "unexpected"

_DEPENDENCY_ERRORS: tuple[type[BaseException], ...] = (
    ServiceUnavailableError,  # CircuitBreakerOpenError included
    InferenceConnectionError,
    InferenceTimeoutError,
    EmbeddingConnectionError,
    EmbeddingTimeoutError,
    VDBConnectionError,
    VDBUnavailableError,
)

# An OSError on a socket that says the other end could not be reached. Only
# these numbers: a FileNotFoundError is an OSError too, and is the file's fault.
_NETWORK_ERRNOS = frozenset(
    {
        errno.ECONNREFUSED,
        errno.ECONNRESET,
        errno.ECONNABORTED,
        errno.EHOSTUNREACH,
        errno.EHOSTDOWN,
        errno.ENETUNREACH,
        errno.ENETDOWN,
        errno.EPIPE,
    }
)

# openrag's Ray wrapper (call_ray_actor_with_timeout) re-raises a remote failure
# as a RuntimeError whose __cause__ is the original error (as Ray's RayTaskError
# subclass of it), sometimes through more than one hop: look that far for it.
_MAX_CAUSE_DEPTH = 8


@dataclass(frozen=True, slots=True)
class Failure:
    """``kind`` decides the retry; ``error_code`` is the public code;
    ``retryable``: whether the same request, sent again later and unchanged,
    can succeed without anyone acting."""

    kind: FailureKind
    error_code: str
    retryable: bool


_DEPENDENCY = Failure("dependency", DEPENDENCY_UNAVAILABLE, retryable=True)
_UNEXPECTED = Failure("fatal", UNEXPECTED, retryable=False)


def classify_failure(exc: BaseException) -> Failure:
    """Classify an indexing failure from its exception (IDX_03B_SPEC section 6).

    Walks ``exc`` and its ``__cause__`` chain and stops at the first exception a
    rule names: a wrapper that says nothing of its own (Ray's ``RuntimeError``,
    an ``OpenRAGError`` outside every list) hands over to its cause. Named
    failures are tested before the status rule, so a ``QuotaExceededError``
    (429) stays ``quota_exceeded`` and not retryable. Nothing named anywhere in
    the chain is ``unexpected``, not retryable: nothing says another try would
    go differently.
    """
    chain = _cause_chain(exc)
    for error in chain:
        failure = _classify_one(error)
        if failure is not None:
            return failure
    return _UNEXPECTED


def _classify_one(error: BaseException) -> Failure | None:
    if isinstance(error, MemoryError):
        return Failure("fatal", PARSE_MEMORY_LIMIT, retryable=False)
    if isinstance(error, ParseTimeoutError):
        return Failure("fatal", PARSE_TIMEOUT, retryable=False)
    if isinstance(error, NoIndexableContentError):
        return Failure("fatal", NO_INDEXABLE_CONTENT, retryable=False)
    if isinstance(error, QuotaExceededError):
        return Failure("fatal", QUOTA_EXCEEDED, retryable=False)
    if isinstance(error, ValidationError):  # ContextWindowExceededError included
        return Failure("fatal", VALIDATION, retryable=False)
    if isinstance(error, (DocumentNotFoundError, PartitionNotFoundError)):
        return Failure("fatal", NOT_FOUND, retryable=False)
    if isinstance(error, (FileFenceLostError, WorkerUnavailableError)):
        # A dead worker may have been killed by this very file; the Ray path
        # cannot run it alone to find out, so a resend is not known to be safe.
        return _UNEXPECTED
    if isinstance(error, PostgresError):
        lost_connection = any(isinstance(cause, ConnectionError) for cause in _cause_chain(error))
        return _DEPENDENCY if lost_connection else Failure("retryable", TRANSIENT, retryable=True)
    if isinstance(error, _DEPENDENCY_ERRORS):
        return _DEPENDENCY
    if isinstance(error, OpenRAGError) and error.status_code in RETRYABLE_STATUS_CODES:
        return _DEPENDENCY
    if _is_network_error(error):  # a lost connection to Postgres or Milvus
        return _DEPENDENCY
    return None


def _is_network_error(error: BaseException) -> bool:
    """An OSError on a socket: refused, reset, unreachable, or a name that
    does not resolve (``socket.gaierror``, a stopped Compose service)."""
    if isinstance(error, (ConnectionError, socket.gaierror)):
        return True
    return isinstance(error, OSError) and error.errno in _NETWORK_ERRNOS


def _cause_chain(exc: BaseException) -> list[BaseException]:
    chain: list[BaseException] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen and len(chain) < _MAX_CAUSE_DEPTH:
        chain.append(current)
        seen.add(id(current))
        current = current.__cause__
    return chain
