"""Who a model call is for.

A request (a question) or a file (indexing) binds a :class:`UsageContext` once,
at its entry point, and every model call made below it reads it back: the
clients do not take the identity as an argument, so a call site that was never
written with usage in mind is attributed all the same.

The context lives in a :class:`~contextvars.ContextVar`, so it follows the
asyncio tasks and the threads (``asyncio.to_thread``) started inside the block
and nothing else: a request next to it keeps its own.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Literal

from core.utils.consts import is_reserved_partition_name

Operation = Literal["question", "indexing"]

# The ``end_user`` the usage API promises: a typed identifier, or nothing. A
# free-form ``user`` (any OpenAI client sends one) is not one, and must not
# reach a quota service as if it were.
_END_USER = re.compile(r"(?:email|instance|partition):\S{1,300}")


@dataclass(frozen=True, slots=True)
class UsageContext:
    """The identity of the model calls made for one request or one file."""

    #: The OpenRAG user whose key made the request, or uploaded the file.
    user_id: int
    operation: Operation
    #: The partition the work is for; ``None`` when it is for no single one.
    partition: str | None = None
    #: The person the work is for: a typed identifier, or ``None``.
    end_user: str | None = None


_current: ContextVar[UsageContext | None] = ContextVar("openrag_usage_context", default=None)


def current_usage_context() -> UsageContext | None:
    """The context of the request or file being worked on, if there is one."""
    return _current.get()


@contextmanager
def bind_usage_context(context: UsageContext | None) -> Iterator[None]:
    """Make *context* the identity of every model call made inside the block."""
    token = _current.set(context)
    try:
        yield
    finally:
        try:
            _current.reset(token)
        except ValueError:
            # Closed from a context that never saw the binding: an abandoned
            # stream is finalized by the event loop, not by the task that
            # opened it. The binding went away with its own context.
            pass


def normalize_end_user(value: object) -> str | None:
    """*value* when it is a typed identifier (``email:``, ``instance:``, ``partition:``), else ``None``."""
    if isinstance(value, str) and _END_USER.fullmatch(value):
        return value
    return None


def question_context(*, user_id: int, partitions: Sequence[str] | None, request_user: object) -> UsageContext:
    """The context of a question asked to a chat or completion endpoint.

    *partitions* are the ones the question searches (``None`` for a question
    to the model alone) and *request_user* is the ``user`` field of the request.
    A question names a partition only when it searches exactly one real one:
    several, or the reserved name that stands for all of them, are no partition.
    """
    partition = None
    if partitions is not None and len(partitions) == 1 and not is_reserved_partition_name(partitions[0]):
        partition = partitions[0]
    return UsageContext(
        user_id=user_id,
        operation="question",
        partition=partition,
        end_user=normalize_end_user(request_user),
    )


def indexing_context(*, user_id: int | None, partition: str) -> UsageContext | None:
    """The context of the indexing of one file; ``None`` when no user is behind it.

    The end user of indexing is its partition. Without a user no key could read
    what the work records, so it records nothing.
    """
    if user_id is None:
        return None
    return UsageContext(
        user_id=user_id,
        operation="indexing",
        partition=partition,
        end_user=normalize_end_user(f"partition:{partition}"),
    )
