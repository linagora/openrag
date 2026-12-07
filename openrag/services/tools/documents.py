"""The agent's tools over the passages: search them all, read one passage.

- ``search_knowledge`` searches the passages of every document in scope.
- ``read_passage`` shows one ``[Source N]`` in full, with the passages just
  before and after it in its file. It never shows a whole file.

Searching *locates*: it returns passages, numbered ``[Source N]``, best match
first, the best-ranked in full (``ToolContext.full_passages``, the agent
profile's) and the others as excerpts, so a model that answers without reading
still answers from the best passages in full. Reading proves. The searches go
through chat retrieval, so the partition's retrieval preset (reranker,
``top_n``) applies as in ``classic``, and every tool stays within the request's
scope (``ToolContext.scope``), whatever the model asks for.
"""

from __future__ import annotations

from datetime import date
from typing import TYPE_CHECKING, Annotated

from core.chat.routing import Route
from core.models.chunk import Chunk
from core.models.query import DateOrder, Query, SearchQueries, TemporalPredicate
from core.retrieval.date_order import order_chunks_by_date
from core.tools import ToolContext, tool
from core.tools.passages import passage, passages
from core.utils.exceptions import PartitionNotFoundError, ToolError
from pydantic import Field

if TYPE_CHECKING:
    from core.chat.ports import DocumentRetrieval
    from services.capabilities.retrieve import SourceRetriever
    from services.chat.prompt_settings import PartitionPromptSettings

#: Characters of a chunk a search shows: enough to judge it, short enough to search widely.
DEFAULT_EXCERPT_CHARS = 400

#: Passages ``read_passage`` may add on each side of the one asked for.
MAX_NEIGHBOURS = 3

# What the model is shown of each tool, sent with every reply it makes: what the
# tool does and what only it needs. How the tools work together is the prompt's.
_SEARCH_KNOWLEDGE = (
    "Search the documents. Returns passages numbered [Source N], best match first; its first line says which "
    "are in full and which are excerpts. The queries of a call share its dates: parts of the question with "
    "different periods take separate calls."
)
_READ_PASSAGE = "Read a [Source N] in full, with the passages around it in its file, in reading order."

Queries = Annotated[
    list[Annotated[str, Field(min_length=1, max_length=500)]],
    Field(
        min_length=1,
        max_length=3,
        description=(
            "1 to 3 queries, one per distinct part of the question, not rephrasings of one. Each is a full "
            "question or sentence in the documents' language, not keywords: the search ranks passages by meaning. "
            "It doesn't see the conversation: keep the user's wording, pronouns replaced by what they name. "
            "Write every abbreviation or acronym with its full form in parentheses after it: the search misses "
            "documents that only use the other form. "
            'E.g. "How much is invested in AI (artificial intelligence)?", not "AI investment".'
        ),
    ),
]
CreatedAfter = Annotated[
    date | None, Field(description="Only documents created on or after this date (YYYY-MM-DD, UTC).")
]
CreatedBefore = Annotated[
    date | None, Field(description="Only documents created before this date, which is excluded (YYYY-MM-DD, UTC).")
]
Order = Annotated[
    DateOrder | None,
    Field(
        description='"newest" for "the last X", "oldest" for "the first X"; the query then names the kind '
        'of document, e.g. "meeting notes".'
    ),
]
Neighbours = Annotated[int, Field(ge=0, le=MAX_NEIGHBOURS)]


def created_between(after: date | None, before: date | None) -> list[TemporalPredicate]:
    """The search's filter on the documents' own date: on or after *after*, before *before*.

    The same ``created_at`` predicates the query contextualizer emits for ``classic``.
    """
    return [
        TemporalPredicate(operator=operator, value=day.isoformat())
        for operator, day in ((">=", after), ("<", before))
        if day is not None
    ]


class DocumentTools:
    """``search_knowledge`` and ``read_passage``.

    *retriever* and *prompt_settings* are ``classic``'s, so a search retrieves
    and cuts as a ``classic`` request does; *retrieval_service* reads the
    passages around one.
    """

    def __init__(
        self,
        *,
        retriever: SourceRetriever,
        retrieval_service: DocumentRetrieval,
        prompt_settings: PartitionPromptSettings,
        excerpt_chars: int = DEFAULT_EXCERPT_CHARS,
    ) -> None:
        self._retriever = retriever
        self._retrieval = retrieval_service
        self._prompt_settings = prompt_settings
        self._excerpt_chars = excerpt_chars

    @tool("search_knowledge", _SEARCH_KNOWLEDGE)
    async def search_knowledge(
        self,
        ctx: ToolContext,
        queries: Queries,
        created_after: CreatedAfter = None,
        created_before: CreatedBefore = None,
        order: Order = None,
    ) -> str:
        """The passages of the scope's documents that best match *queries*, each under its ``[Source N]``.

        One search of 1 to 3 queries, within the documents' own dates when
        given, cut to the partitions' ``top_n``. With *order*, the newest or the
        oldest document comes first. The ``full_passages`` best-ranked are
        shown in full, the others as excerpts.
        """
        if not ctx.scope.partitions:
            raise ToolError("This conversation has no documents to search.")
        if created_after and created_before and created_after >= created_before:
            raise ToolError("created_after must be earlier than created_before.")
        dates = created_between(created_after, created_before)
        search = SearchQueries(
            query_list=[Query(query=text, temporal_filters=dates or None, date_order=order) for text in queries]
        )
        chunks = await self._search(search, ctx)
        if not chunks:
            advice = "the question reworded, with the terms the documents would use and abbreviations spelled out"
            return f"No passage matched. Try {advice}{', or wider dates' if dates else ''}."
        # The best-ranked are shown in full whatever order they are shown in.
        return self._located(ctx, order_chunks_by_date(chunks, order), ranked=chunks, order=order)

    @tool("read_passage", _READ_PASSAGE)
    async def read_passage(
        self,
        ctx: ToolContext,
        source: Annotated[int, Field(ge=1, description="The N of a [Source N] a search returned.")],
        before: Annotated[Neighbours, Field(description="Passages to add before it.")] = 1,
        after: Annotated[Neighbours, Field(description="Passages to add after it.")] = 1,
    ) -> str:
        """``[Source source]`` in full, with up to *before* passages before it and *after* after it, in reading order.

        The neighbours are the passages next to it in its file, each under a
        ``[Source N]`` of its own. Only a document passage a tool already
        showed, within the scope, can be read; never a whole file.
        """
        chunk = self._document_source(ctx, source)
        earlier, later = await self._neighbours(chunk, before=before, after=after)
        blocks = [passage(ctx.sources.number(c, key=c.id), c) for c in [*earlier, chunk, *later]]
        return (
            f"[Source {source}] in full, with {len(earlier)} passage(s) before and {len(later)} after:\n\n"
            + passages(blocks)
        )

    def _document_source(self, ctx: ToolContext, number: int) -> Chunk:
        """The document chunk shown as ``[Source number]``, refused when it is missing, not a chunk or out of scope."""
        chunk = ctx.sources.get(number)
        if chunk is None:
            raise ToolError(f"There is no [Source {number}] yet: use the numbers a search returned.")
        if not isinstance(chunk, Chunk):
            raise ToolError(f"[Source {number}] is not a document passage.")
        if not ctx.allows_file(chunk.partition, chunk.document_id):
            raise ToolError(f"[Source {number}] is not among this conversation's documents.")
        return chunk

    async def _search(self, search: SearchQueries, ctx: ToolContext) -> list[Chunk]:
        """The chunks for *search* in the request's scope, cut to the ``top_n`` its partitions' presets set."""
        scope = ctx.scope
        try:
            chunks, _web = await self._retriever.retrieve(
                search,
                route=Route.DOCUMENTS,
                scope=scope,
                top_k=None,
                retrieval_top_k=None,
                overrides={},
                partition_configs=ctx.partition_configs,
            )
        except PartitionNotFoundError as e:
            raise ToolError(e.message) from e
        return chunks[: self._prompt_settings.top_n(scope.partitions, ctx.partition_configs)]

    def _located(self, ctx: ToolContext, chunks: list[Chunk], *, ranked: list[Chunk], order: str | None = None) -> str:
        """*chunks* as a search shows them: the ``ctx.full_passages`` best of *ranked* in full, the others as excerpts.

        The first line says which are which: after an *order* by date the ones
        in full aren't the first shown. Each call numbers its passages in one
        pass, with no ``await`` in between, so a call's new passages get
        consecutive numbers.
        """
        full = {chunk.id for chunk in ranked[: ctx.full_passages]}
        blocks = [
            passage(ctx.sources.number(c, key=c.id), c, excerpt_chars=None if c.id in full else self._excerpt_chars)
            for c in chunks
        ]
        shown = f"{order} document first" if order else "best match first"
        if not full:
            heading = f"{len(chunks)} excerpts, {shown}."
        elif len(full) == len(chunks):
            heading = f"{len(chunks)} passages in full, {shown}."
        else:
            if order:
                which = "the best match" if len(full) == 1 else f"the {len(full)} best matches"
            else:
                which = "the first" if len(full) == 1 else f"the first {len(full)}"
            rest = "the other as an excerpt" if len(chunks) - len(full) == 1 else "the others as excerpts"
            heading = f"{len(chunks)} passages, {shown}: {which} in full, {rest}."
        return f"{heading}\n\n{passages(blocks)}"

    async def _neighbours(self, chunk: Chunk, *, before: int, after: int) -> tuple[list[Chunk], list[Chunk]]:
        """Up to *before* passages preceding *chunk* in its file and *after* following it, in reading order.

        Each passage links to the next by its section ids, so the file is
        walked one step at a time on each side; a side ends at the file's edge
        or at a link that leads nowhere (a damaged or partly deleted file).
        A neighbour from another file is dropped.
        """
        earlier: list[Chunk] = []
        later: list[Chunk] = []
        left: Chunk | None = chunk
        right: Chunk | None = chunk
        for step in range(max(before, after)):
            left = left if step < before and left is not None and _link(left, "prev") is not None else None
            right = right if step < after and right is not None and _link(right, "next") is not None else None
            if left is None and right is None:
                break
            edges = list({c.id: c for c in (left, right) if c is not None}.values())
            found = {
                c.metadata.get("section_id"): c
                for c in await self._retrieval.surrounding_chunks(
                    edges, partition=chunk.partition, file_id=chunk.document_id
                )
                if c.document_id == chunk.document_id
            }
            if left is not None:
                left = found.get(_link(left, "prev"))
                if left is not None:
                    earlier.insert(0, left)
            if right is not None:
                right = found.get(_link(right, "next"))
                if right is not None:
                    later.append(right)
        return earlier, later


def _link(chunk: Chunk, side: str) -> object:
    return chunk.metadata.get(f"{side}_section_id")


__all__ = ["DEFAULT_EXCERPT_CHARS", "MAX_NEIGHBOURS", "DocumentTools", "created_between"]
