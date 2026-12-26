"""Abstract embedder interface."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager, nullcontext
from contextvars import ContextVar
from typing import Any

#: Permits for each request an embedder sends, in the current context: set
#: by indexing around its embed calls (``embed_stage``), so its batches take
#: the shared embedding budget, and left unset by everything else (chat and
#: search query embeddings), whose requests take none. An embedder that splits
#: its input sends each batch under :func:`embedding_request_permit`.
embedding_permits: ContextVar[Callable[[], AbstractAsyncContextManager[Any]] | None] = ContextVar(
    "embedding_permits", default=None
)


def embedding_request_permit() -> AbstractAsyncContextManager[Any]:
    """A permit for one embedding request, from :data:`embedding_permits`; none when it is unset."""
    permits = embedding_permits.get()
    return permits() if permits is not None else nullcontext()


class Embedder(ABC):
    """Base class for all embedding providers."""

    #: ``embedder_fingerprint`` of the endpoint config this client was built
    #: from, stamped by the factory that built it; ``None`` when unknown. It
    #: travels with the client rather than being looked up again, because the
    #: registry can reload while a file is still embedding (#958).
    vector_fingerprint: dict[str, str | None] | None = None

    @abstractmethod
    async def embed(self, texts: list[str]) -> list[list[float]]:
        """Embed a batch of texts, returning vectors."""
        ...

    async def embed_query(self, texts: list[str]) -> list[list[float]]:
        """Embed search queries, which a user is waiting on.

        A client with a query budget of its own (a shorter timeout, fewer
        retries) overrides this; the default is :meth:`embed`.
        """
        return await self.embed(texts)

    @abstractmethod
    async def embed_single(self, text: str) -> list[float]:
        """Embed a single text."""
        ...

    @property
    @abstractmethod
    def dimension(self) -> int:
        """Return the embedding dimension."""
        ...

    # Concrete rather than abstract: the shipped clients already store these
    # under these names, and one that doesn't reports ``None`` instead of
    # failing to instantiate. Override if yours keeps them elsewhere.

    @property
    def model_name(self) -> str | None:
        """Model this client asks the endpoint to run, if known."""
        return getattr(self, "_model", None)

    @property
    def endpoint(self) -> str | None:
        """Base URL this client embeds against, if known."""
        return getattr(self, "_endpoint", None)

    async def served_window(self) -> int | None:
        """Context window the endpoint itself serves, in tokens, if it reports one.

        It can be smaller than the configured window, and then it is what
        bounds the embedded text, so indexing sizes chunks for the smaller of
        the two. ``None`` means unknown: the configured window stands.
        """
        return None
