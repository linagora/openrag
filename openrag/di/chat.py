"""Builds the ``ChatService``: its capabilities, the agent's tools, both graphs' steps and the compiled graphs.

The graphs are compiled here, once, when the container first builds the
service, and run for every chat request. The capabilities are built once too
and shared: the graphs' steps, the agent's tools and the completions endpoint
read the same contextualizer, retriever and prompt settings. A profile naming
a tool the registry doesn't have fails this build with a ``ConfigError``.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from di.tools import create_tool_registry
from services.capabilities.contextualize import QueryContextualizer
from services.capabilities.retrieve import SourceRetriever
from services.capabilities.scope import ScopeResolver
from services.capabilities.summarize import Summarizer
from services.capabilities.web_search import WebSearch
from services.chat.agentic import AgenticChat, AgenticWorkflow, AgentSteps
from services.chat.classic import ClassicSteps, ClassicWorkflow
from services.chat.graphs.agentic import build_agent_graph
from services.chat.graphs.classic import build_classic_graph
from services.chat.prompt_settings import PartitionPromptSettings
from services.inference.runtime import detect_language, get_llm_semaphore
from services.orchestrators.answer_service import AnswerService
from services.orchestrators.chat_service import ChatService

if TYPE_CHECKING:
    from core.config.root import Settings
    from core.llm.llm import LLM
    from services.orchestrators.prompt_service import PromptService
    from services.orchestrators.retrieval_service import RetrievalService
    from services.orchestrators.workspace_service import WorkspaceService


def create_chat_service(
    *,
    config: Settings,
    llm: LLM,
    retrieval_service: RetrievalService,
    web_search_service: Any | None,
    workspace_service: WorkspaceService,
    prompt_service: PromptService,
    llm_factory: Callable[[str], LLM] | None = None,
) -> ChatService:
    """A ``ChatService`` running the ``classic`` and ``agentic`` graphs over these services.

    *llm* is the static LLM built from ``settings.llm``: the last resort when
    no catalog endpoint answers, and the one map-reduce runs on. *llm_factory*
    resolves the catalog's endpoints by name (a partition's ``chat_llm``, the
    ``"default"`` alias); ``None`` in unit tests. *web_search_service* is
    ``None`` when no provider is configured.
    """
    contextualizer = QueryContextualizer(
        config=config,
        prompt_service=prompt_service,
        llm=llm,
        detect_language=detect_language,
        clock=lambda: datetime.now(UTC),
    )
    web_search = WebSearch(web_search_service)
    retriever = SourceRetriever(retrieval_service=retrieval_service, web_search=web_search)
    prompt_settings = PartitionPromptSettings(config)
    scope_resolver = ScopeResolver(workspace_service)
    steps = ClassicSteps(
        config=config,
        retrieval_service=retrieval_service,
        prompt_service=prompt_service,
        contextualizer=contextualizer,
        scope_resolver=scope_resolver,
        retriever=retriever,
        web_search=web_search,
        summarizer=Summarizer(llm=llm, config=config, semaphore=get_llm_semaphore),
        prompt_settings=prompt_settings,
        clock=datetime.now,
        detect_language=detect_language,
    )
    agentic = AgenticChat(
        config=config,
        prompt_service=prompt_service,
        registry=create_tool_registry(
            retriever=retriever, retrieval_service=retrieval_service, prompt_settings=prompt_settings
        ),
        # AgentSteps keeps no state: one compiled graph serves every request.
        graph=build_agent_graph(AgentSteps()),
        clock=lambda: datetime.now(UTC),
    )
    return ChatService(
        config=config,
        llm=llm,
        llm_factory=llm_factory,
        retrieval_service=retrieval_service,
        prompt_service=prompt_service,
        contextualizer=contextualizer,
        retriever=retriever,
        prompt_settings=prompt_settings,
        classic=ClassicWorkflow(build_classic_graph(steps)),
        agentic=AgenticWorkflow(agentic=agentic, scope_resolver=scope_resolver, prompt_settings=prompt_settings),
        answer_service=AnswerService(detect_language=detect_language),
    )


__all__ = ["create_chat_service"]
