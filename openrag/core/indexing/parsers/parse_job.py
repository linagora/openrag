"""The queue job a parse runs for, as a parser that keeps state outside OpenRAG sees it.

``DocumentParser.parse`` takes only the document. A parser whose work runs
elsewhere and outlives a worker, the remote-parsing engine, also needs the job
it runs for: its id and attempt (for an idempotency key), the remote job a
previous attempt stored on it (to resume instead of submitting again), and
whether a cancel was asked for while it waits. The queue worker binds a
:class:`ParseJob` around the parse with :func:`bind_parse_job`; the parser
reads it with :func:`current_parse_job`. Outside a queue job (the Ray path,
a parse outside indexing) there is none.
"""

from __future__ import annotations

import contextvars
from abc import ABC, abstractmethod
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True, slots=True)
class RemoteRef:
    """A remote job stored on the queue job's row: enough to find it again after a crash.

    ``attempt`` is the attempt that submitted it; a later attempt resumes it
    as it is. ``submitted_at`` is aware (UTC): the wait's deadline counts from it,
    across attempts.
    """

    provider: str
    remote_id: str
    submitted_at: datetime
    attempt: int

    def __post_init__(self) -> None:
        if self.submitted_at.tzinfo is None:
            raise ValueError("RemoteRef.submitted_at must be timezone-aware.")


class ParseJob(ABC):
    """The queue job a parse runs for. Implemented by the queue worker."""

    @property
    @abstractmethod
    def job_id(self) -> str:
        """The job's id, the same for every attempt."""

    @property
    @abstractmethod
    def attempt(self) -> int:
        """This attempt's fencing token, from its claim."""

    @abstractmethod
    def remote_ref(self) -> RemoteRef | None:
        """The remote job stored on the row, as last saved or claimed; ``None`` if there is none."""

    @abstractmethod
    async def save_remote_ref(self, ref: RemoteRef | None) -> None:
        """Store ``ref`` on the job's row, or clear it with ``None``.

        Fenced by :attr:`attempt`: raises when this attempt no longer holds the
        job, and then stores nothing.
        """

    @abstractmethod
    def cancel_requested(self) -> bool:
        """Whether a cancel of the job was seen since the claim."""


_current_job: contextvars.ContextVar[ParseJob | None] = contextvars.ContextVar("current_parse_job", default=None)


@contextmanager
def bind_parse_job(job: ParseJob | None) -> Iterator[None]:
    """Make ``job`` the current parse job for the block; ``None`` binds nothing."""
    if job is None:
        yield
        return
    token = _current_job.set(job)
    try:
        yield
    finally:
        _current_job.reset(token)


def current_parse_job() -> ParseJob | None:
    """The job bound around this parse, or ``None`` outside a queue job."""
    return _current_job.get()
