"""A parser that runs outside OpenRAG, behind one adapter per provider.

A ``RemoteProvider`` adapter is the only provider-specific code: it speaks the
provider's API (submit, status, fetch, cancel) and maps its result onto
:class:`RemoteOutput`. Everything else, once for every provider, is the
remote-parsing engine's (``services.inference.parsers.remote.engine``): one
submission per attempt, resuming a stored remote job, the wait and its
deadline, cancellation, the checks a result must pass before anything is
indexed, image downloads, and failure classification.

Two kinds of provider:

- ``async``: a job API. ``submit`` returns the provider's job id, the engine
  polls ``status`` and then calls ``fetch_result``. The id is stored on the
  job's row, so a job whose worker died resumes the same remote job.
- ``sync``: one request, one answer. ``submit`` returns the result itself;
  there is nothing to resume, poll or cancel.

What an adapter raises:

- :class:`~core.utils.exceptions.RemoteProviderBusyError` for a ``429`` (with
  its ``Retry-After``): the engine waits and asks again, charging nothing.
- :class:`~core.utils.exceptions.InferenceConnectionError` or
  :class:`~core.utils.exceptions.InferenceTimeoutError` for a provider that
  can't be reached, a ``5xx`` or a cold start: the job is retried later as
  ``dependency_unavailable``, without counting against the file, and resumes
  the stored remote job.
- :class:`~core.utils.exceptions.RemoteInvalidResultError` from ``normalize``
  or ``fetch_result`` for a result it can't read, or one over ``max_bytes``.

A remote job that the provider reports as failed is a :class:`RemoteStatus`,
not an exception: the engine decides what it means for the job.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from typing import Any, Literal

#: How the file reaches the provider, in the engine's order of preference.
#:
#: - ``url``: a presigned GET URL of the upload, with a short lifetime. Needs
#:   a store that can sign one (S3); the filesystem store can't.
#: - ``upload``: the provider takes the bytes; the engine streams them.
#: - ``key``: the provider reads the upload's key from a bucket it shares
#:   with OpenRAG. Configuration only.
SourceMode = Literal["url", "upload", "key"]
SOURCE_MODE_ORDER: tuple[SourceMode, ...] = ("url", "upload", "key")

ProviderKind = Literal["async", "sync"]

#: ``gone``: the provider no longer knows the remote job (past its retention,
#: or lost); the engine submits the file again.
RemoteState = Literal["queued", "running", "succeeded", "failed", "gone"]

ByteStreamOpener = Callable[[], AbstractAsyncContextManager[AsyncIterator[bytes]]]


@dataclass(frozen=True, slots=True)
class Source:
    """The file to parse, in the one mode the engine picked for it.

    ``url`` is set for ``url``, ``key`` for ``key``, ``open_stream`` for
    ``upload``: ``async with source.open_stream() as chunks: async for chunk
    in chunks``. It can be opened more than once.

    ``size`` and ``sha256`` (hex), when known, let the provider check the copy
    it takes. A ``url`` source always has its size: a provider that copies the
    URL can't otherwise tell a cut transfer from the whole file.
    """

    mode: SourceMode
    filename: str
    mime_type: str | None = None
    size: int | None = None
    sha256: str | None = None
    url: str | None = None
    key: str | None = None
    open_stream: ByteStreamOpener | None = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        needed = {"url": "url", "key": "key", "upload": "open_stream"}[self.mode]
        if getattr(self, needed) is None:
            raise ValueError(f"A {self.mode!r} source needs its {needed}.")
        if self.mode == "url" and self.size is None:
            raise ValueError("A 'url' source needs its size.")


@dataclass(frozen=True, slots=True)
class RawResult:
    """A provider's result as fetched, before ``normalize``. Its shape is the adapter's."""

    data: Any = field(repr=False)
    size: int | None = None


@dataclass(frozen=True, slots=True)
class Submitted:
    """What ``submit`` returns: an ``async`` provider's job id, or a ``sync`` provider's result."""

    remote_id: str | None = None
    result: RawResult | None = None

    def __post_init__(self) -> None:
        if (self.remote_id is None) == (self.result is None):
            raise ValueError("A submission gives a remote id or a result, exactly one.")


@dataclass(frozen=True, slots=True)
class RemoteStatus:
    """A remote job's state. ``code``, ``message`` and ``retryable`` describe a ``failed`` one."""

    state: RemoteState
    code: str | None = None
    message: str | None = None
    retryable: bool = False


@dataclass(frozen=True, slots=True)
class RemotePage:
    """One page's text, as Markdown: tables as Markdown tables, headings as ``#``."""

    page_number: int
    text: str


@dataclass(frozen=True, slots=True)
class RemoteImage:
    """An image of the result.

    ``ref`` is the exact string written in the page text where the figure is,
    and must occur in exactly one page. The bytes come either inline
    (``data``) or from ``url``, which the engine downloads only from the hosts
    the deployment allows.
    """

    ref: str
    page_number: int | None = None
    url: str | None = None
    data: bytes | None = field(default=None, repr=False)
    mime_type: str = "image/png"
    alt: str = ""


@dataclass(frozen=True, slots=True)
class RemoteOutput:
    """A result mapped onto what indexing reads, before the engine checks it.

    ``pages`` holds every page, in order, from 1; a blank page is an empty
    text, not a missing one. ``page_count``, when the provider states one,
    must match.
    """

    pages: list[RemotePage]
    images: list[RemoteImage] = field(default_factory=list)
    page_count: int | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class RemoteModel:
    """A model the provider serves, and the file types (``DocumentType`` values) it takes."""

    name: str
    file_types: frozenset[str] = frozenset()


class RemoteProvider(ABC):
    """One provider's API. See the module docstring for the contract."""

    #: The provider's name in settings and on the job's ``remote_ref``.
    name: str
    kind: ProviderKind
    source_modes: frozenset[SourceMode]

    @abstractmethod
    async def submit(self, source: Source, model: str | None, idempotency_key: str, *, max_bytes: int) -> Submitted:
        """Start parsing ``source`` with ``model`` (``None``: the provider's default).

        ``idempotency_key`` names this submission: a provider that honours it
        answers a repeated key with the same remote job. ``max_bytes`` bounds a
        ``sync`` provider's result, as in :meth:`fetch_result`.
        """

    @abstractmethod
    async def status(self, remote_id: str) -> RemoteStatus:
        """The remote job's state. Only called for an ``async`` provider."""

    @abstractmethod
    async def fetch_result(self, remote_id: str, *, max_bytes: int) -> RawResult:
        """A succeeded job's result. Raises ``RemoteInvalidResultError`` past ``max_bytes``."""

    @abstractmethod
    async def cancel(self, remote_id: str) -> None:
        """Ask the provider to stop the remote job. A job it no longer knows is not an error."""

    @abstractmethod
    def normalize(self, raw: RawResult) -> RemoteOutput:
        """Map the provider's result onto :class:`RemoteOutput`. Raises ``RemoteInvalidResultError``."""

    async def models(self) -> list[RemoteModel] | None:
        """The models the provider serves, or ``None`` when it can't list them."""
        return None


__all__ = [
    "SOURCE_MODE_ORDER",
    "ByteStreamOpener",
    "ProviderKind",
    "RawResult",
    "RemoteImage",
    "RemoteModel",
    "RemoteOutput",
    "RemotePage",
    "RemoteProvider",
    "RemoteState",
    "RemoteStatus",
    "Source",
    "SourceMode",
    "Submitted",
]
