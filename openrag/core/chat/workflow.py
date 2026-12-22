"""What ``ChatService`` asks of a chat workflow, whatever finds the sources.

A workflow gets a ``ChatRequest`` and returns the ``PreparedAnswer``
``AnswerService`` answers from. ``ChatService`` resolves the answering LLM,
picks the workflow and hands the result to ``AnswerService``; it knows nothing
of how the workflow finds the sources. The ``classic`` graph
(``services.chat.classic.ClassicWorkflow``) runs by default; the ``agentic``
one (``services.chat.agentic.AgenticWorkflow``) runs a request with
documents that sets ``metadata.rag_mode: agentic``, and has already answered
when it returns (``PreparedAnswer.response``).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from core.llm.llm import LLM
    from core.models.chat import ChatOptions
    from core.models.preset import PartitionConfig

#: Builds the client's source entries from the documents and the web results
#: the answer is given (``api.routers.user.chat``: request-bound links, a
#: download link only for an original the catalog and the store still have).
PrepareSources = Callable[[list, list], Awaitable[list]]


@dataclass(frozen=True)
class ChatRequest:
    """A chat request as a workflow gets it.

    *partitions* is the request's scope as the router resolved it (``None``
    for none); *options* its ``metadata`` flags, read once; *llm* the model
    that answers. *max_prompt_tokens* is what that model's window leaves for
    the prompt, ``None`` when the window is unknown. *started* is when the
    request reached the service (``time.perf_counter``), for the trace's total.
    *partition_configs* is the partition cache as it stood when the request
    arrived (``ChatService.resolve_chat_request``): a workflow reads every
    partition setting from it, never from the live cache, so the whole request
    runs on one version of them.
    """

    partitions: list[str] | None
    payload: dict
    options: ChatOptions
    llm: LLM
    prepare_sources: PrepareSources
    started: float
    partition_configs: Mapping[str, PartitionConfig]
    request_id: str | None = None
    max_prompt_tokens: int | None = None


@dataclass
class PreparedAnswer:
    """What the answering step (``AnswerService``) needs once the sources are known."""

    #: The request body as the model gets it: ``messages`` for chat, ``prompt`` for completions.
    payload: dict
    #: The source links presented to the model, numbered as in the prompt.
    sources: list
    #: Every retrieved source, when the request asked for ``include_all_retrieved_sources``.
    all_sources: list | None = None
    include_all_retrieved: bool = False
    #: The prompt asked the model to report its sources with a ``[Sources: N]`` tag.
    citation_protocol_active: bool = False
    retry_empty_response: bool = True
    #: Added to ``extra`` as they are, e.g. ``{"attachments": [...]}``.
    extra_fields: dict = field(default_factory=dict)
    #: Called once the answer is complete; its result is added to ``extra`` (the retrieval trace).
    finish_trace: Callable[[], dict] | None = None
    #: The model's reply when it is already made (the agent's last turn, ``agentic``):
    #: ``AnswerService.chat`` shapes it as it would its own call's. ``None`` everywhere else.
    response: dict | None = None


class ChatWorkflow(Protocol):
    """Finds a chat request's sources and prepares what ``AnswerService`` answers from."""

    async def prepare(self, request: ChatRequest) -> PreparedAnswer: ...


__all__ = ["ChatRequest", "ChatWorkflow", "PrepareSources", "PreparedAnswer"]
