"""What the chat steps need from outside: retrieval, the prompt library, workspaces and web search.

The ``classic`` graph's steps (``services.chat.classic``), the capabilities
(``services.capabilities``) and ``ChatService`` are typed against these ports,
not against the services behind them. ``di.chat`` passes the services, which
match them as they are; a test passes fakes. Each port declares only what the
chat calls. The model is the core ``LLM``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from core.models.chunk import Chunk
    from core.models.preset import PartitionConfig
    from core.models.prompt import ResolvedPrompt
    from core.models.query import SearchQueries
    from core.models.workspace import WorkspaceScope
    from core.retrieval.plan import ResolvedRetrievalPlan
    from core.retrieval.trace import RetrievalTraceBuilder
    from core.websearch import WebResult


class DocumentRetrieval(Protocol):
    """Searches the partitions' documents (``RetrievalService``).

    With a trace, the steps resolve the retrieval plan and the configuration
    fingerprint only when the service has those methods, so a fake may leave
    them out.
    """

    async def refresh_partition_configs(self) -> None:
        """Reload the partition settings another process changed."""
        ...

    async def retrieve_multi(
        self,
        *,
        partitions: list[str],
        search_queries: SearchQueries,
        top_k: int | None = None,
        retrieval_top_k: int | None = None,
        filter_params: dict | None = None,
        trace: RetrievalTraceBuilder | None = None,
        similarity_threshold: float | None = None,
        disable_reranker: bool = False,
        disable_expansion: bool = False,
        resolved_plan: ResolvedRetrievalPlan | None = None,
        partition_configs: Mapping[str, PartitionConfig] | None = None,
    ) -> list[Chunk]:
        """Every sub-query searched over *partitions*, the results fused with RRF.

        From *resolved_plan*'s pipelines when given, else from
        *partition_configs*, the request's snapshot of the partition settings
        (``None``: the cache, refreshed first).
        """
        ...

    async def resolve_retrieval_plan(
        self,
        partitions: Sequence[str],
        *,
        top_k: int | None = None,
        similarity_threshold: float | None = None,
        disable_reranker: bool = False,
        disable_expansion: bool = False,
        contextualizer_prompt: object | None = None,
        partition_configs: Mapping[str, PartitionConfig] | None = None,
    ) -> ResolvedRetrievalPlan:
        """The pipelines *partitions* are searched with, and the fingerprint of their settings."""
        ...

    async def resolved_configuration_fingerprint(
        self, partitions: Sequence[str], *, contextualizer_prompt: object | None = None
    ) -> str:
        """The fingerprint of the settings *partitions* are searched with, the prompt's identity included."""
        ...

    def configuration_fingerprint(self, partitions: Sequence[str]) -> str:
        """The fingerprint of the public settings of *partitions*."""
        ...


class PromptLibrary(Protocol):
    """The prompt library (``PromptService``): a prompt's text, a named prompt first, else the type's default.

    The contextualizer falls back to ``resolve_prompt`` when the library has
    no ``resolve_prompt_with_identity``, so a fake may leave it out.
    """

    async def resolve_prompt(self, prompt_type: str, names: Sequence[str | None] | None = None) -> str:
        """The text of the first of *names* the library holds for *prompt_type*, else of the type's default."""
        ...

    async def resolve_prompt_with_identity(
        self, prompt_type: str, names: Sequence[str | None] | None = None
    ) -> ResolvedPrompt:
        """The same prompt, with the name, source and content hash the trace records."""
        ...


class WorkspaceLookup(Protocol):
    """Workspaces, and the files indexed in the partitions (``WorkspaceService``)."""

    async def resolve_scope(self, workspace_id: str, allowed_partitions: list[str]) -> WorkspaceScope | None:
        """The workspace's partition and files; ``None`` when none of *allowed_partitions* has it."""
        ...

    async def get_existing_file_ids(self, partition: str, file_ids: list[str]) -> list[str]:
        """Those of *file_ids* indexed in *partition*."""
        ...

    async def get_existing_file_ids_any_partition(self, file_ids: list[str]) -> list[str]:
        """Those of *file_ids* indexed in any partition."""
        ...


class WebSearchBackend(Protocol):
    """Web search (``WebSearchService``). It never raises: a failed or unconfigured search finds nothing."""

    #: The most tokens the web results may take in a prompt.
    max_tokens: int

    async def search(self, query: str) -> list[WebResult]:
        """The web results for *query*."""
        ...


class ChunkReader(Protocol):
    """Reads a file's chunks without searching (``PartitionService``)."""

    async def list_partitions(self) -> list[dict]:
        """Every partition, as rows keyed by ``partition``."""
        ...

    async def list_all_chunks(
        self,
        partition: str,
        include_embedding: bool = True,
        file_id: str | None = None,
        limit: int | None = None,
    ) -> list[dict]:
        """``{"content", "metadata"}`` for the chunks of *file_id* in *partition*, in no set order."""
        ...


__all__ = ["ChunkReader", "DocumentRetrieval", "PromptLibrary", "WebSearchBackend", "WorkspaceLookup"]
