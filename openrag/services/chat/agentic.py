"""The ``agentic`` mode: what each node of its graph does, and running the agent for a chat request.

The graph (``services.chat.graphs.agentic``, the only module importing
LangGraph besides ``graphs.classic``) loops: the model is offered the
profile's tools; when it calls some, ``tools`` runs them and the model reads
their results; when it answers, that is the answer. When the profile's rounds
run out or the conversation no longer fits the window, ``finalize`` asks for
the answer once more, with no tools offered. The steps here are plain async
methods, testable without LangGraph.

``AgenticChat`` prepares a request for the graph: the profile, its prompt (a
prompt of type ``agent``, with the date and the calendar anchors for the
tools' date arguments), the tools it offers, and the ``ToolContext`` holding
the request's scope and the ``[Source N]`` numbers of the passages the tools
show. The answer is the model's last reply; ``AnswerService`` then shapes it
like any other, citations included.

``AgenticWorkflow`` is the agent behind ``ChatService``'s workflow interface
(``core.chat.workflow``): it settles the history and the scope as ``classic``
does, runs the agent, and hands its answer and sources to ``AnswerService``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from typing import TYPE_CHECKING, Protocol

from core.chat.agent import (
    FINALIZE_INSTRUCTION,
    MAX_CALLS_PER_ROUND,
    ROOM_TARGET,
    assistant_turn,
    call_signature,
    leave_out_old_results,
    make_room,
    skipped_search,
    tool_calls,
)
from core.chat.agent_profile import AgentProfile, AgentProfiles
from core.chat.answer import sampling_params
from core.chat.history import history_window, sanitize_messages, split_leading_system_prompt
from core.chat.workflow import PreparedAnswer
from core.models.prompt import PromptType
from core.prompts import calendar_anchors, custom_prompt_block, tool_definition_tokens
from core.tools import ToolCall, ToolContext, ToolRegistry, ToolResult, run_tool
from core.utils.exceptions import ConfigError, ContextWindowExceededError, InferenceError, ValidationError
from core.utils.logging import get_logger
from core.utils.text import get_num_tokens
from services.chat.classic import messages_tokens

if TYPE_CHECKING:
    from core.chat.ports import PromptLibrary
    from core.chat.scope import Scope
    from core.chat.state import AgentState
    from core.chat.workflow import ChatRequest
    from core.config.root import Settings
    from core.llm.llm import LLM
    from core.models.chunk import Chunk
    from core.models.preset import PartitionConfig
    from services.capabilities.scope import ScopeResolver
    from services.chat.prompt_settings import PartitionPromptSettings

logger = get_logger()

_DATE_FORMAT = "%A, %B %d, %Y, %H:%M:%S"


@dataclass(frozen=True)
class AgentContext:
    """What the agent runs with besides its state, settled before the graph starts; no step writes it.

    *tools* is the profile's subset of the registry. *sampling* is what every
    reply of the model is sent with: what the request asked (its ``metadata``
    too, for ``llm_override``), with the profile's temperature when it sent
    none. *tools_tokens* is what the tool definitions take in the prompt,
    counted once; *max_prompt_tokens* what the model's window leaves for the
    prompt, ``None`` when the window is unknown.
    """

    profile: AgentProfile
    llm: LLM
    tools: ToolRegistry
    tool_context: ToolContext
    sampling: dict
    tools_tokens: int = 0
    max_prompt_tokens: int | None = None


class AgentGraph(Protocol):
    """The compiled ``agentic`` graph (``services.chat.graphs.agentic``)."""

    async def run(self, state: AgentState, *, context: AgentContext) -> AgentState: ...


class AgentSteps:
    """The bodies of the ``agentic`` graph's nodes, and the tests its edges make.

    It keeps no state, so one compiled graph serves every request.
    """

    async def agent(self, state: AgentState, ctx: AgentContext) -> dict:
        """One reply of the model, offered the tools: calls to run, or the answer.

        The answer is not added to ``messages``: they stay the conversation
        the model last saw.

        The turn's first reply must search (``skipped_search``): a model shown
        earlier answers may answer from them, which are not sources. One that
        neither calls a tool nor ends with ``[Sources: none]`` is dropped and
        asked again with a tool call required.
        """
        response = await self._reply(state["messages"], ctx, with_tools=True)
        message = _message(response)
        if not state.get("rounds") and skipped_search(message):
            logger.bind(profile=ctx.profile.name).info(
                "The first reply skipped the search: asking again with a tool call required"
            )
            try:
                response = await self._reply(state["messages"], ctx, with_tools=True, tool_choice="required")
            except InferenceError as error:
                # A provider that refuses a required tool call keeps the reply it gave.
                logger.bind(error=str(error)).warning(
                    "A required tool call was refused: keeping the reply that skipped the search"
                )
            message = _message(response)
        calls = tool_calls(message)
        if calls:
            return {
                "response": response,
                "calls": calls,
                "messages": [*state["messages"], assistant_turn(message, calls)],
            }
        return {"response": response, "calls": []}

    async def tools(self, state: AgentState, ctx: AgentContext) -> dict:
        """Run the calls of the model's reply and add their results to the conversation.

        Calls run concurrently, and each gets a ``tool`` message under its id,
        in the calls' order. One already made this turn is answered with an
        error instead of running again, as are those past
        ``MAX_CALLS_PER_ROUND``. A call is recorded before it runs; one
        refused for the round's limit is not, so a later round can make it.
        A call that timed out or failed unexpectedly can be made once more.

        When the conversation outgrows the window with rounds left, the
        results are cut down, the earlier rounds' first, so that the agent
        can go on (``make_room``).
        """
        calls = state.get("calls", [])
        made = list(state.get("calls_made", []))
        failed = list(state.get("calls_failed", []))
        planned: list[ToolCall | ToolResult] = []
        for index, call in enumerate(calls):
            signature = call_signature(call)
            if index >= MAX_CALLS_PER_ROUND:
                planned.append(
                    _refused(
                        call,
                        f"only {MAX_CALLS_PER_ROUND} calls run in one round. Make this one again if you still need it.",
                    )
                )
            elif failed.count(signature) > 1:
                planned.append(_refused(call, "this call failed twice: go on without it."))
            elif signature in made:
                planned.append(_refused(call, "you already made this call: its result is above."))
            else:
                made.append(signature)
                planned.append(call)

        async def answer(item: ToolCall | ToolResult) -> ToolResult:
            if isinstance(item, ToolResult):
                return item
            return await run_tool(ctx.tools, item, ctx.tool_context)

        results = await asyncio.gather(*(answer(item) for item in planned))
        for index, result in enumerate(results):
            if result.may_retry:
                signature = call_signature(calls[index])
                failed.append(signature)
                if failed.count(signature) == 1:
                    made.remove(signature)
                    results[index] = replace(result, content=f"{result.content} You can make this call once more.")
        rounds = state.get("rounds", 0) + 1
        messages = [*state["messages"], *(result.as_message() for result in results)]
        kept = messages
        if rounds < ctx.profile.max_tool_rounds:
            kept, made = self._make_room(messages, made, ctx)
        logger.bind(
            profile=ctx.profile.name,
            round=rounds,
            tools=[result.name for result in results],
            errors=sum(result.is_error for result in results),
            results_cut_down=sum(old is not new for old, new in zip(messages, kept, strict=True)),
        ).debug("Agent tool round")
        return {
            "messages": kept,
            "rounds": rounds,
            "calls_made": made,
            "calls_failed": failed,
            "calls": [],
        }

    async def finalize(self, state: AgentState, ctx: AgentContext) -> dict:
        """The answer from what the tools found, with no tools offered.

        The model is told so after the tool results, as a user message, where
        it reads it last; the oldest results are cut down until the
        conversation fits.
        """
        messages = [*state["messages"], {"role": "user", "content": FINALIZE_INSTRUCTION}]
        if ctx.max_prompt_tokens is not None:
            messages = leave_out_old_results(messages, _message_size, ctx.max_prompt_tokens)
        response = await self._reply(messages, ctx, with_tools=False)
        return {"response": response, "messages": messages, "calls": [], "finalized": True}

    async def _reply(
        self, messages: list[dict], ctx: AgentContext, *, with_tools: bool, tool_choice: str | None = None
    ) -> dict:
        """The model's reply to *messages*, as a chat completion, offered the tools *with_tools*."""
        kwargs = {**ctx.sampling, "tools": ctx.tools.schemas()} if with_tools else dict(ctx.sampling)
        if tool_choice is not None:
            kwargs["tool_choice"] = tool_choice
        return await ctx.llm.chat(sanitize_messages(messages), **kwargs)

    @staticmethod
    def _make_room(messages: list[dict], made: list[str], ctx: AgentContext) -> tuple[list[dict], list[str]]:
        """``make_room`` for the next reply, which is offered the tools."""
        if ctx.max_prompt_tokens is None:
            return messages, made
        return make_room(
            messages,
            made,
            _message_size,
            window=ctx.max_prompt_tokens - ctx.tools_tokens,
            target=int(ctx.max_prompt_tokens * ROOM_TARGET) - ctx.tools_tokens,
        )

    def wants_tools(self, state: AgentState) -> bool:
        """Whether the model's reply calls tools, rather than answering."""
        return bool(state.get("calls"))

    def may_call_tools(self, state: AgentState, ctx: AgentContext) -> bool:
        """Whether the model gets another reply with tools: rounds left, and room for the conversation and the tools."""
        return state.get("rounds", 0) < ctx.profile.max_tool_rounds and self.fits(
            state["messages"], ctx, with_tools=True
        )

    def why_finalize(self, state: AgentState, ctx: AgentContext) -> str:
        """Why the model answers without tools: its rounds ran out, or the conversation outgrew the window."""
        return "no rounds left" if state.get("rounds", 0) >= ctx.profile.max_tool_rounds else "window full"

    @staticmethod
    def fits(messages: list[dict], ctx: AgentContext, *, with_tools: bool) -> bool:
        """Whether *messages*, and the tool definitions *with_tools*, fit the window.

        Counted as the router's preflight counts a request. Always ``True``
        when the window is unknown (a client's own endpoint): only the rounds
        end the loop then.
        """
        if ctx.max_prompt_tokens is None:
            return True
        return messages_tokens(messages) + (ctx.tools_tokens if with_tools else 0) <= ctx.max_prompt_tokens


@dataclass(frozen=True)
class AgentRequest:
    """A chat request as the agent takes it.

    *messages* is the history without its leading system prompt, which is
    the client's own instruction (*custom_prompt*). *payload* is the request
    as the client sent it: its sampling settings and ``metadata`` go to every
    call of the model; without a temperature, the profile's is used.
    *partition_configs* is the request's snapshot of the partition settings,
    which the tools' searches read.
    """

    profile: AgentProfile
    messages: list[dict]
    custom_prompt: str | None
    scope: Scope
    llm: LLM
    payload: dict
    partition_configs: Mapping[str, PartitionConfig]
    max_prompt_tokens: int | None = None


@dataclass(frozen=True)
class AgentRun:
    """What the agent did for a request."""

    #: The answer, a chat completion with no tool calls.
    response: dict
    #: The conversation the model last saw.
    messages: list[dict]
    #: Every passage the tools showed, in ``[Source N]`` order.
    sources: list[Chunk]
    #: What the model was sent with: the request's sampling, with the profile's fill-ins.
    sampling: dict
    rounds: int
    finalized: bool

    @classmethod
    def of(cls, state: AgentState, ctx: AgentContext) -> AgentRun:
        run = cls(
            response=_without_tool_calls(state["response"]),
            messages=state["messages"],
            sources=ctx.tool_context.sources.entries,
            sampling=dict(ctx.sampling),
            rounds=state.get("rounds", 0),
            finalized=state.get("finalized", False),
        )
        logger.bind(
            profile=ctx.profile.name, rounds=run.rounds, finalized=run.finalized, sources=len(run.sources)
        ).info("Agent answered")
        return run


class AgenticChat:
    """Runs the agent for a chat request: its profile, its prompt, its tools, the graph.

    Each profile's tools are taken from *registry* here, so a profile naming
    a tool that doesn't exist fails when the service is built (the first chat
    request), not later on a request that picks it.
    """

    def __init__(
        self,
        *,
        config: Settings,
        prompt_service: PromptLibrary,
        registry: ToolRegistry,
        graph: AgentGraph,
        clock: Callable[[], datetime],
    ) -> None:
        self._profiles = AgentProfiles(config.agentic)
        self._tools: dict[str, ToolRegistry] = {}
        for profile in self._profiles:
            try:
                self._tools[profile.name] = registry.subset(profile.tools)
            except KeyError as e:
                raise ConfigError(
                    f"Agent profile '{profile.name}': {e.args[0]}. The tools are: {', '.join(registry.names)}."
                ) from None
        self._prompt_service = prompt_service
        self._graph = graph
        self._clock = clock

    def profile(self, name: str | None) -> AgentProfile:
        """The profile named *name*, the default for ``None``; an unknown name is a 400."""
        return self._profiles.get(name)

    async def run(self, request: AgentRequest) -> AgentRun:
        """Let the agent answer *request*."""
        state, ctx = await self._start(request)
        return AgentRun.of(await self._graph.run(state, context=ctx), ctx)

    async def _start(self, request: AgentRequest) -> tuple[AgentState, AgentContext]:
        """The agent's first state, and the context it runs with.

        The prompt is resolved on every request, so an admin's edit applies to
        the next one; a ``prompt_name`` the library doesn't have falls back to
        the ``agent`` type's default.

        A conversation the window can't hold with the prompt and the tools is
        a 413, as in ``classic``, before the model is called: the agent could
        only answer it without searching.
        """
        profile = request.profile
        template = await self._prompt_service.resolve_prompt(PromptType.AGENT.value, names=[profile.prompt_name])
        now = self._clock()
        system_prompt = template.format(
            current_date=now.strftime(_DATE_FORMAT),
            calendar_anchors=calendar_anchors(now),
            custom_prompt=custom_prompt_block(request.custom_prompt),
        )
        sampling = sampling_params(request.payload)
        if sampling.get("temperature") is None and profile.temperature is not None:
            sampling["temperature"] = profile.temperature
        tools = self._tools[profile.name]
        tool_context = ToolContext(
            scope=request.scope,
            partition_configs=request.partition_configs,
            full_passages=profile.full_passages,
        )
        context = AgentContext(
            profile=profile,
            llm=request.llm,
            tools=tools,
            tool_context=tool_context,
            sampling=sampling,
            tools_tokens=tool_definition_tokens({"tools": tools.schemas()}, get_num_tokens()),
            max_prompt_tokens=request.max_prompt_tokens,
        )
        state: AgentState = {
            "messages": [{"role": "system", "content": system_prompt}, *request.messages],
            "rounds": 0,
            "calls_made": [],
            "calls_failed": [],
        }
        needed = messages_tokens(state["messages"]) + context.tools_tokens
        if context.max_prompt_tokens is not None and needed > context.max_prompt_tokens:
            raise ContextWindowExceededError(needed, context.max_prompt_tokens)
        return state, context


class AgenticWorkflow:
    """The agent behind ``ChatService``'s workflow interface, for a chat request with documents.

    *scope_resolver* and *prompt_settings* are ``classic``'s, so the agent
    starts from the conversation and the scope a ``classic`` request would
    search.
    """

    def __init__(
        self,
        *,
        agentic: AgenticChat,
        scope_resolver: ScopeResolver,
        prompt_settings: PartitionPromptSettings,
    ) -> None:
        self._agentic = agentic
        self._scope = scope_resolver
        self._prompt_settings = prompt_settings

    async def prepare(self, request: ChatRequest) -> PreparedAnswer:
        """Let the agent find the sources and answer; ``AnswerService`` then shapes its answer.

        The history is cut as for ``classic`` (the last ``chat_history_depth``
        messages, the client's leading system prompt as its own instruction),
        and a workspace or attachments narrow the scope. The sources are every
        passage the tools showed, in ``[Source N]`` order, so the model's
        citations map back to them. An unknown profile is a 400, a request
        with no non-system message a 422, before the model is called.
        """
        options = request.options
        payload = request.payload
        profile = self._agentic.profile(options.agent_profile)
        messages = history_window(
            payload["messages"],
            self._prompt_settings.chat_history_depth(request.partitions, request.partition_configs),
        )
        custom_prompt, messages = split_leading_system_prompt(payload["messages"], messages)
        if not messages:
            raise ValidationError("Request must contain at least one non-system message")
        scope = await self._scope.resolve(
            request.partitions, workspace=options.workspace, attachment_ids=list(options.attachment_ids)
        )
        run = await self._agentic.run(
            AgentRequest(
                profile=profile,
                messages=messages,
                custom_prompt=custom_prompt,
                scope=scope,
                llm=request.llm,
                payload=payload,
                partition_configs=request.partition_configs,
                max_prompt_tokens=request.max_prompt_tokens,
            )
        )
        sources = await request.prepare_sources([chunk.to_langchain() for chunk in run.sources], [])
        include_all_retrieved = options.include_all_retrieved_sources
        return PreparedAnswer(
            # What an empty answer is retried with: the conversation the model
            # last saw, and the sampling it was sent with.
            payload={**payload, **run.sampling, "messages": run.messages},
            sources=sources,
            # The agent keeps no hit it didn't show: every passage retrieved is one presented.
            all_sources=sources if include_all_retrieved else None,
            include_all_retrieved=include_all_retrieved,
            citation_protocol_active=True,
            extra_fields={"attachments": scope.attachment_ids} if options.attachments_sent else {},
            response=run.response,
        )


def _message(response: dict) -> dict:
    choices = response.get("choices") or [{}]
    return choices[0].get("message") or {}


def _message_size(message: dict) -> int:
    """Tokens *message* takes, counted as ``AgentSteps.fits`` counts the conversation."""
    return messages_tokens([message])


def _refused(call: ToolCall, reason: str) -> ToolResult:
    return ToolResult(call.id, call.name, f"Error: {reason}", is_error=True)


#: What a reply calls tools with; also the finish reasons of such a reply.
_CALL_KEYS = ("tool_calls", "function_call")


def _without_tool_calls(response: dict) -> dict:
    """*response* without tool calls: a model may still emit some when none were offered, and they are ours.

    Its finish reason becomes ``stop``: the reply is the answer, and
    ``AnswerService`` retries an empty one only when it has no tool calls and
    its finish reason is ``stop`` or missing.
    """
    choices = response.get("choices") or [{}]
    choice = choices[0]
    original = choice.get("message") or {}
    message = {k: v for k, v in original.items() if k not in _CALL_KEYS}
    finish_reason = choice.get("finish_reason")
    if finish_reason in _CALL_KEYS or any(original.get(key) for key in _CALL_KEYS):
        finish_reason = "stop"
    return {**response, "choices": [{**choice, "message": message, "finish_reason": finish_reason}, *choices[1:]]}


__all__ = [
    "AgentContext",
    "AgentGraph",
    "AgentRequest",
    "AgentRun",
    "AgentSteps",
    "AgenticChat",
    "AgenticWorkflow",
]
