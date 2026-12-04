"""Classify indexing failures for queue settlement and callbacks."""

from __future__ import annotations

import errno
import socket
from dataclasses import dataclass

from core.utils.exceptions import (
    CircuitBreakerOpenError,
    ContextWindowExceededError,
    DocumentNotFoundError,
    EmbeddingConnectionError,
    EmbeddingTimeoutError,
    FileFenceLostError,
    InferenceConnectionError,
    InferenceTimeoutError,
    NoIndexableContentError,
    ObjectNotFoundError,
    PartitionNotFoundError,
    PostgresError,
    QuotaExceededError,
    ServiceUnavailableError,
    ValidationError,
    VDBConnectionError,
    VDBUnavailableError,
)


@dataclass(frozen=True)
class Failure:
    kind: str
    error_code: str
    retryable: bool


class ParseTimeoutError(TimeoutError):
    """A whole-file deadline, including time waiting for shared slots."""


class ChunkTimeoutError(TimeoutError):
    """A single chunk exceeded its own deadline."""


def _chain(exc: BaseException):
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


def _lost_socket(exc: BaseException) -> bool:
    socket_errors = {
        errno.ECONNREFUSED,
        errno.ECONNRESET,
        errno.ECONNABORTED,
        errno.EHOSTUNREACH,
        errno.EHOSTDOWN,
        errno.ENETUNREACH,
        errno.ENETDOWN,
        errno.EPIPE,
    }
    return any(
        isinstance(item, socket.gaierror) or (isinstance(item, OSError) and item.errno in socket_errors)
        for item in _chain(exc)
    )


def classify_failure(exc: BaseException, *, run_alone: bool = False) -> Failure:
    """Classify by cause, preserving dependency and contention semantics."""
    for item in _chain(exc):
        if isinstance(item, (ObjectNotFoundError, DocumentNotFoundError, PartitionNotFoundError)):
            return Failure("fatal", "not_found", False)
        if isinstance(item, (NoIndexableContentError, MemoryError, QuotaExceededError)):
            code = (
                "parse_memory_limit"
                if isinstance(item, MemoryError)
                else {
                    NoIndexableContentError: "no_indexable_content",
                    QuotaExceededError: "quota_exceeded",
                }[type(item)]
            )
            return Failure("fatal", code, False)
        if isinstance(item, (ValidationError, ContextWindowExceededError)):
            return Failure("fatal", "validation", False)
        if isinstance(item, ChunkTimeoutError):
            return Failure("fatal", "parse_timeout", False)
        if isinstance(item, ParseTimeoutError):
            return Failure("fatal" if run_alone else "contended", "parse_timeout", False)
        if isinstance(item, FileFenceLostError):
            return Failure("fatal", "unexpected", False)
        if isinstance(
            item,
            (
                ServiceUnavailableError,
                CircuitBreakerOpenError,
                InferenceConnectionError,
                InferenceTimeoutError,
                EmbeddingConnectionError,
                EmbeddingTimeoutError,
                VDBConnectionError,
                VDBUnavailableError,
            ),
        ):
            return Failure("dependency", "dependency_unavailable", True)
        if isinstance(item, PostgresError):
            return Failure("retryable", "transient", True)
        if getattr(item, "status_code", None) in {429, 502, 503, 504}:
            return Failure("dependency", "dependency_unavailable", True)
    if _lost_socket(exc):
        return Failure("dependency", "dependency_unavailable", True)
    return Failure("fatal", "unexpected", False)
